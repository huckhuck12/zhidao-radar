"""Mobile review workbench served alongside the existing panel."""

import json
import logging
import os
import secrets
import sqlite3
from threading import Lock, Thread
from urllib.parse import urlsplit

import httpx
from flask import Flask, abort, jsonify, request, send_from_directory
from itsdangerous import BadSignature, URLSafeTimedSerializer
from playwright.sync_api import Error as PlaywrightError
from waitress import serve

import work_queue
import config
from answerer import Answerer
from classifier import QuestionClassifier
from collection_job import CollectionJob
from crawler import Question
from login_helper import STATE_PATH as BAIDU_STATE_PATH
from quark_transfer import (
    QuarkError, QuarkShareUnavailable, preview_candidate, read_session, read_transfer_status, save_candidate,
)
from resource_workflow import (
    PanSouError, _resource_keyword, _save_quark_share, _search_pansou, _search_variants, _share_provider,
    share_from_account,
)
from resources import ResourceDB

app = Flask(__name__, static_folder="review_static", static_url_path="/review/assets")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
tokens = URLSafeTimedSerializer(secrets.token_hex(32), salt="quark-review")
write_lock = Lock()
logger = logging.getLogger(__name__)
collection_lock = Lock()
collection_job = None
collection_thread = None
preparation_thread = None
collection_result = {}
classifier = QuestionClassifier()


def question_state(row):
    if row["answered"]:
        return "answered"
    if row["skipped"]:
        return "skipped"
    return "pending"


def quark_account():
    account = work_queue.drive_accounts().get("quark", "")
    session = read_session()
    if account and session.get("account") == account and session.get("identity"):
        return account
    return ""


def get_question(url, *, pending=False):
    row = next((row for row in work_queue.list_requests() if row["url"] == url), None)
    if row is None:
        abort(404, "找不到该问题。")
    if pending and question_state(row) != "pending":
        abort(409, "问题状态已变更，请返回列表。")
    return row


def candidate_snapshot(row):
    return [row["candidate"], row["share_url"], row["candidate_password"]]


def answer_draft(row):
    if not row["share_url"]:
        return None
    resource = next((item for item in ResourceDB().resources if row["share_url"] == item.url), None)
    if resource and share_from_account(resource, work_queue.drive_accounts()):
        return resource.build_answer_text(row["title"])
    return None


def present_question(row):
    parsed = urlsplit(row["url"])
    original = row["url"] if parsed.scheme in {"http", "https"} and parsed.netloc in {
        "zhidao.baidu.com", "tieba.baidu.com",
    } else ""
    return {
        "id": row["url"], "original": original, "title": row["title"],
        "asked_at": row["asked_at"], "answers": work_queue.answer_status(row["answer_count"]),
        "state": question_state(row), "draft_ready": bool(row["share_url"]),
        "preparation": row["preparation"], "preparation_message": row["preparation_message"] or "",
    }


@app.after_request
def protect_response(response):
    if request.path.startswith("/review/api/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
@app.errorhandler(413)
def request_error(error):
    return jsonify(error=error.description), error.code


@app.route("/review/")
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/review/health")
def health():
    return "ok"


@app.get("/review/api/questions")
def questions():
    return jsonify(questions=[present_question(row) for row in work_queue.list_requests()],
                   quark_linked=bool(quark_account()))


@app.get("/review/api/question")
def detail():
    row = get_question(request.args.get("id"))
    account = quark_account()
    summary = present_question(row)
    summary.update(snippet=row["snippet"], keyword=_resource_keyword(row["title"])[:200],
                   quark_linked=bool(account), transfer="unrecorded", count=0)
    if account and row["preparation"] == "ready" and question_state(row) == "pending" and not row["share_url"]:
        prepared = json.loads(row["prepared_result"])
        if prepared["snapshot"] == candidate_snapshot(row) and prepared["account"] == account:
            summary["prepared"] = present_candidate(row, account, prepared["candidate"], prepared["names"], prepared["more"])
    if _share_provider(row["candidate"]) == "quark":
        summary["candidate"] = row["candidate"]
        if account:
            summary["transfer"], summary["count"] = read_transfer_status(row["candidate"], account)
    draft = answer_draft(row)
    if draft:
        summary.update(draft=draft, share_url=row["share_url"])
        if row["source"] == "zhidao" and work_queue.ZHIDAO_QUESTION.fullmatch(row["url"]):
            summary["baidu_login"] = bool(BAIDU_STATE_PATH.exists() or config.load().get("baidu_cookie"))
            summary["answer_unconfirmed"] = question_state(row) == "pending" and work_queue.answer_submission_started(row["url"])
    return jsonify(summary)


@app.post("/review/api/action")
def action():
    # Cross-origin HTML forms cannot send JSON with this header.
    if not request.is_json or request.headers.get("X-Review-Request") != "1":
        abort(403, "此操作须从审核工作台发起。")
    body = request.get_json()
    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
        abort(400, "缺少问题标识。")
    try:
        if body.get("action") == "preview":
            return prepare_review(body, get_question(body["id"], pending=True))
        with write_lock:
            return update_review(body, get_question(body["id"]))
    except QuarkError as error:
        return jsonify(error=str(error)), 422
    except PanSouError as error:
        return jsonify(error=str(error)), 502
    except httpx.HTTPError as error:
        logger.warning("Review HTTP request failed (%s)", type(error).__name__)
        return jsonify(error="搜索请求未完成，请稍后重试。"), 502
    except (OSError, sqlite3.Error, PlaywrightError, KeyError, TypeError, ValueError) as error:
        logger.warning("Review operation failed (%s)", type(error).__name__)
        return jsonify(error="暂时无法确认操作结果，请重试或到夸克根目录核对。"), 502


def prepare_review(body, row):
    account = quark_account()
    if not account:
        abort(409, "请先在账号设置中绑定夸克。")
    manual_url = body.get("link")
    if manual_url:
        password = body.get("password", "")
        if (not isinstance(manual_url, str) or len(manual_url) > 2048 or _share_provider(manual_url) != "quark"
                or not isinstance(password, str) or len(password) > 64):
            abort(400, "请输入有效的夸克分享链接和提取码。")
        candidates = [{"url": manual_url, "password": password, "title": row["title"]}]
    elif body.get("existing") and _share_provider(row["candidate"]) == "quark":
        candidates = [{"url": row["candidate"], "password": row["candidate_password"], "title": row["title"]}]
    else:
        keyword = body.get("keyword", "")
        if not isinstance(keyword, str) or len(keyword) > 200 or not keyword.strip():
            abort(400, "请输入资源关键词。")
        candidates = search_candidates(keyword.strip())
    excluded = body.get("exclude", [])
    if not isinstance(excluded, list) or len(excluded) > 20 or not all(isinstance(url, str) for url in excluded):
        abort(400, "候选列表无效。")
    candidate, names, more = preview_first(candidates, excluded, account, report_failure=bool(manual_url or body.get("existing")))
    return jsonify(present_candidate(row, account, candidate, names, more))


def present_candidate(row, account, candidate, names, more):
    token = tokens.dumps([row["url"], candidate_snapshot(row), account, candidate["url"], candidate["password"]])
    return dict(url=candidate["url"], title=candidate["title"], names=names, more=more, token=token)


def search_candidates(keyword):
    for query in _search_variants(keyword):
        candidates = _search_pansou(query, "quark")
        if candidates:
            return candidates
    return []


def preview_first(candidates, excluded, account, *, report_failure=False):
    last_error = None
    for candidate in [item for item in candidates if item["url"] not in excluded][:3]:
        try:
            names, more = preview_candidate(candidate["url"], candidate["password"], account)
        except QuarkShareUnavailable as error:
            last_error = error
            continue
        return candidate, names, more
    if last_error and report_failure:
        raise last_error
    raise QuarkError("没有找到可读取的候选。可以换关键词或粘贴夸克分享。")


def prepare_queued_questions():
    global preparation_thread
    while True:
        with collection_lock:
            row = next((row for row in work_queue.list_requests() if row["preparation"] == "queued"
                        and question_state(row) == "pending" and not row["share_url"]), None)
            if row is None:
                preparation_thread = None
                return
        try:
            account = quark_account()
            if not account:
                raise QuarkError("请先绑定夸克账号，再重试准备。")
            existing = _share_provider(row["candidate"]) == "quark"
            if existing:
                candidates = [{"url": row["candidate"], "password": row["candidate_password"], "title": row["title"]}]
            else:
                candidates = search_candidates(_resource_keyword(row["title"])[:200])
            candidate, names, more = preview_first(candidates, [], account, report_failure=existing)
            work_queue.finish_preparation(row["url"], result={
                "snapshot": candidate_snapshot(row), "account": account, "candidate": candidate,
                "names": names, "more": more,
            })
        except (PanSouError, QuarkError) as error:
            work_queue.finish_preparation(row["url"], message=str(error))
        except (httpx.HTTPError, OSError, sqlite3.Error, PlaywrightError, ValueError, TypeError, KeyError) as error:
            logger.warning("Background preparation failed (%s)", type(error).__name__)
            work_queue.finish_preparation(row["url"], message="暂时无法读取网盘结果，请重试。")


def start_preparation():
    global preparation_thread
    with collection_lock:
        if preparation_thread and preparation_thread.is_alive():
            return
        preparation_thread = Thread(target=prepare_queued_questions, daemon=True)
        preparation_thread.start()


def collect_for_review(job):
    job.thread.join()
    try:
        if job.error:
            collection_result.update(state="failed", message=job.error, count=0)
            return
        outcome = job.outcome or {}
        questions = [
            Question(url=row["url"], title=row["title"], snippet=row["snippet"], source=row["source"],
                     asked_at=row["asked_at"], answer_count=row["answer_count"])
            for row in outcome.get("rows", []) if classifier.is_resource_request(row["title"], row["snippet"])
        ]
        work_queue.record_requests(questions, prepare=True)
        collection_result.update(state=outcome.get("status", "failed"),
                                 message=outcome.get("reason") or "", count=len(questions))
        if questions:
            start_preparation()
    except (OSError, sqlite3.Error, KeyError, ValueError):
        logger.exception("Unable to save collected questions")
        collection_result.update(state="failed", message="采集结果保存失败，请重试。", count=0)


@app.get("/review/api/collection")
def collection_status():
    with collection_lock:
        job = collection_job
        if collection_thread and collection_thread.is_alive():
            recent = job.messages.copy()
            return jsonify(state="running", paused=job.awaiting_verification,
                           stopping=job.stop_requested.is_set(),
                           message=recent[-1]["msg"] if recent else "正在启动采集…")
        return jsonify(collection_result)


@app.post("/review/api/collection")
def collection_control():
    global collection_job, collection_thread
    if not request.is_json or request.headers.get("X-Review-Request") != "1":
        abort(403, "此操作须从审核工作台发起。")
    body = request.get_json()
    operation = body.get("action") if isinstance(body, dict) else None
    with collection_lock:
        active = collection_thread and collection_thread.is_alive()
        if operation == "start":
            if active:
                abort(409, "采集正在运行。")
            settings = config.load()
            if not settings.get("search_queries"):
                abort(409, "请先在采集设置中填写搜索词。")
            job = CollectionJob({
                "queries": settings["search_queries"], "sources": settings.get("sources", ["zhidao"]),
                "max_per_query": settings["max_questions_per_query"], "interval": settings["request_interval"],
                "browser_dir": settings["playwright_browser_path"], "browser_handoff": os.getenv("BROWSER_HANDOFF") == "1",
            })
            collection_job = job
            job.thread.start()
            collection_thread = Thread(target=collect_for_review, args=(job,), daemon=True)
            collection_thread.start()
        elif operation == "stop" and active:
            collection_job.stop_requested.set()
        elif operation == "resume" and active and collection_job.awaiting_verification and not collection_job.stop_requested.is_set():
            collection_job.resume_requested.set()
        else:
            abort(409, "采集状态已变化，请刷新。")
    return jsonify(ok=True)


def update_review(body, row):
    operation = body.get("action")
    url = row["url"]
    state = question_state(row)
    if operation in {"skip", "restore"}:
        if state != ("pending" if operation == "skip" else "skipped"):
            abort(409, "问题状态已变更，请返回列表。")
        work_queue.set_question_skipped(url, operation == "skip")
        return jsonify(ok=True)
    if state != "pending":
        abort(409, "问题已处理，请返回列表。")
    if operation == "prepare":
        if row["share_url"]:
            abort(409, "问题已有回答草稿。")
        work_queue.queue_preparation(url)
        start_preparation()
        return jsonify(ok=True)
    if operation == "publish_answer":
        return publish_answer(body, row)
    if operation == "clear_unconfirmed_answer":
        if not work_queue.clear_unconfirmed_submission(url):
            abort(409, "没有可重试的提交，请重新打开问题。")
        return jsonify(ok=True)
    if operation == "answered":
        if not row["share_url"] or not work_queue.record_answer(url, row["share_url"]):
            abort(409, "没有可标记为已回答的草稿。")
        return jsonify(ok=True)
    account = quark_account()
    if not account:
        abort(409, "请先在账号设置中绑定夸克。")
    if row["share_url"]:
        abort(409, "该问题已关联分享，请重新打开。")
    if operation == "transfer":
        supplied = body.get("token")
        if not isinstance(supplied, str):
            abort(400, "请先预览候选文件。")
        try:
            reviewed_url, snapshot, reviewed_account, candidate, password = tokens.loads(supplied, max_age=1800)
        except BadSignature:
            abort(409, "候选预览已过期，请重新预览。")
        current = candidate_snapshot(row)
        if reviewed_url != url or reviewed_account != account or (
            current != snapshot and current != [candidate, "", password]
        ):
            abort(409, "候选或账号已改变，请重新预览。")
        if not work_queue.record_candidate(url, "quark", candidate, password, expected=current):
            abort(409, "问题状态已改变，请重新打开。")
        return jsonify(count=len(save_candidate(candidate, password, account)))
    if operation == "share":
        candidate = row["candidate"]
        if _share_provider(candidate) != "quark" or read_transfer_status(candidate, account)[0] != "confirmed":
            abort(409, "夸克尚未确认转存。")
        if body.get("link") != candidate:
            abort(409, "候选已改变，请重新打开问题。")
        title = _resource_keyword(row["title"]) or "夸克网盘资源"
        _save_quark_share(row, ResourceDB(), account, candidate, title)
        return jsonify(ok=True)
    abort(400, "未知操作。")


def publish_answer(body, row):
    url = row["url"]
    match = work_queue.ZHIDAO_QUESTION.fullmatch(url)
    if row["source"] != "zhidao" or not match:
        abort(400, "工作台仅支持提交百度知道回答。")
    draft = answer_draft(row)
    if not draft or body.get("draft") != draft:
        abort(409, "回答草稿已变化，请重新打开并审核。")
    if work_queue.answer_submission_started(url):
        abort(409, "已有提交等待核对，请打开原问题确认。")
    settings = config.load()
    cookie = settings.get("baidu_cookie", "")
    if not BAIDU_STATE_PATH.exists() and not cookie:
        abort(409, "请先登录百度。")
    answerer = Answerer(cookie=cookie, headless=True, max_per_question=1,
                        storage_state_path=str(BAIDU_STATE_PATH), log_callback=lambda _: None)
    try:
        answerer.start()
        result = answerer.answer(
            f"https://zhidao.baidu.com/question/{match[1]}.html", match[1], draft,
            before_submit=lambda: work_queue.reserve_answer_submission(url, row["share_url"]),
        )
    finally:
        answerer.stop()
    if result.success and work_queue.record_answer(url, row["share_url"]):
        return jsonify(ok=True)
    if work_queue.answer_submission_started(url):
        return jsonify(error="百度没有返回可确认的回执。请打开原问题核对，确认发布后标记为已回答。",
                       unconfirmed=True), 409
    return jsonify(error="未能提交回答。请检查百度登录状态，或打开原问题发布。"), 422


if __name__ == "__main__":
    start_preparation()
    serve(app, host="127.0.0.1", port=int(os.getenv("REVIEW_PORT", "8503")), threads=6)
