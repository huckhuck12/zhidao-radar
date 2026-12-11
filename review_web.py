"""Mobile review workbench served alongside the existing panel."""

import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import ExitStack
from threading import Lock, Thread
from urllib.parse import urlsplit

import httpx
from flask import Flask, Response, abort, jsonify, request, send_from_directory
from itsdangerous import BadSignature, URLSafeTimedSerializer
from playwright.sync_api import Error as PlaywrightError
from waitress import serve

import work_queue
import config
from answerer import Answerer
from classifier import EMAIL_ADDRESS, EMAIL_INVITATION, QuestionClassifier
from collection_job import CollectionJob
from crawler import Question
from login_helper import STATE_PATH as BAIDU_STATE_PATH
from quark_transfer import (
    QuarkError, QuarkShareUnavailable, candidate_previewer, read_session, read_transfer_status, save_candidate,
)
from resource_workflow import (
    PanSouError, _resource_keyword, _save_quark_share, _search_haisou, _search_pansou, _search_variants, _share_provider,
    share_from_account,
)
from resources import ResourceDB

TIEBA_INVITATION_QUERIES = ["留邮箱发资料", "需要的留邮箱", "楼下留邮箱"]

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
login_jobs = {}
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
        "source": row["source"], "resource_type": classifier.resource_type(row["title"], row["snippet"]),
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


@app.get("/review/accounts/")
def accounts_page():
    return send_from_directory(app.static_folder, "accounts.html")


def active_login_job(job):
    return bool(job and job.thread.is_alive())


def fresh_login_qr(job):
    qr = job.login_qr
    if qr and not job.qr_requested.is_set() and time.monotonic() - qr[0] < 45:
        return qr
    return None


@app.get("/review/api/accounts")
def accounts_status():
    with collection_lock:
        alias = work_queue.drive_accounts().get("quark", "")
        session = read_session()
        identity = session.get("identity") or {}
        nickname = identity.get("nickname") if alias and session.get("account") == alias else None
        statuses = {
            "quark": {"alias": alias, "saved": bool(nickname), "nickname": nickname},
            "baidu": {"saved": BAIDU_STATE_PATH.exists(), "cookie_configured": bool(config.load().get("baidu_cookie"))},
        }
        for provider, status in statuses.items():
            job = login_jobs.get(provider)
            running = active_login_job(job)
            status["running"] = running
            if running:
                status["stopping"] = job.stop_requested.is_set()
                status["ready"] = job.awaiting_verification and not status["stopping"]
                messages = job.messages.copy()
                status["message"] = messages[-1]["msg"] if messages else "正在启动登录窗口…"
                qr = fresh_login_qr(job) if status["ready"] else None
                status["qr"] = str(qr[0]) if qr else None
            elif job and job.error:
                status["message"] = job.error
            elif job and (job.outcome or {}).get("status") == "linked":
                status["message"] = "登录已保存。"
        return jsonify(providers=statuses, available=os.getenv("BROWSER_HANDOFF") == "1",
                       busy=any(active_login_job(job) for job in login_jobs.values()) or active_login_job(collection_job))


@app.get("/review/api/accounts/<provider>/qr")
def account_qr(provider):
    with collection_lock:
        job = login_jobs.get(provider)
        if not active_login_job(job) or not job.awaiting_verification or job.stop_requested.is_set():
            abort(404, "登录二维码已失效。")
        qr = fresh_login_qr(job)
        if not qr:
            abort(404, "登录二维码尚未生成或已失效。")
        return Response(qr[1], mimetype="image/png")


@app.post("/review/api/accounts/<provider>")
def account_control(provider):
    if provider not in {"baidu", "quark"}:
        abort(404, "账号服务不存在。")
    if not request.is_json or request.headers.get("X-Review-Request") != "1":
        abort(403, "此操作须从审核工作台发起。")
    body = request.get_json()
    operation = body.get("action") if isinstance(body, dict) else None
    with collection_lock:
        job = login_jobs.get(provider)
        running = active_login_job(job)
        if operation == "save_alias" and provider == "quark":
            alias = body.get("alias")
            if not isinstance(alias, str) or not alias.strip() or len(alias.strip()) > 100:
                abort(400, "请输入 1 到 100 个字符的夸克账号标识。")
            if running:
                abort(409, "请先关闭夸克登录窗口。")
            work_queue.set_drive_account("quark", alias.strip())
            login_jobs.pop("quark", None)
        elif operation == "start":
            if os.getenv("BROWSER_HANDOFF") != "1":
                abort(409, "此环境未启用远程登录。")
            if active_login_job(collection_job) or any(active_login_job(item) for item in login_jobs.values()):
                abort(409, "采集或登录正在使用远程浏览器。")
            if provider == "quark":
                alias = work_queue.drive_accounts().get("quark")
                if not alias:
                    abort(409, "请先保存夸克账号标识。")
                payload = {"quark_account": alias}
            else:
                payload = {"baidu_login": True}
            job = CollectionJob(payload)
            login_jobs[provider] = job
            job.thread.start()
        elif operation == "stop" and running:
            job.stop_requested.set()
        elif operation in ("confirm", "qr") and running and job.awaiting_verification and not job.stop_requested.is_set():
            (job.resume_requested if operation == "confirm" else job.qr_requested).set()
        else:
            abort(409, "登录窗口状态已变化，请刷新。")
    return jsonify(ok=True)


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
                   resource_specs=classifier.resource_specs(row["title"], row["snippet"]),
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
        if _share_provider(row["share_url"]) == "quark":
            summary["share_attribution"] = "夸克拉新活动归属待核对"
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
        candidates = None
    excluded = body.get("exclude", [])
    if not isinstance(excluded, list) or len(excluded) > 20 or not all(isinstance(url, str) for url in excluded):
        abort(400, "候选列表无效。")
    if candidates is None:
        candidates = search_candidates(keyword.strip(), excluded)
    candidate, names, more = preview_first(candidates, excluded, account, report_failure=bool(manual_url or body.get("existing")))
    return jsonify(present_candidate(row, account, candidate, names, more))


def present_candidate(row, account, candidate, names, more):
    token = tokens.dumps([row["url"], candidate_snapshot(row), account, candidate["url"], candidate["password"]])
    return dict(url=candidate["url"], title=candidate["title"], names=names, more=more, token=token)


def search_candidates(keyword, excluded=()):
    seen = set(excluded)
    pansou_error = None
    for query in _search_variants(keyword):
        started = time.monotonic()
        try:
            candidates = _search_pansou(query, "quark")
        except PanSouError as error:
            pansou_error = error
            break
        logger.info("PanSou search took %.2fs (%d results)", time.monotonic() - started, len(candidates))
        distinct = [candidate for candidate in candidates if candidate["url"] not in seen][:3]
        seen.update(candidate["url"] for candidate in distinct)
        yield from distinct
    started = time.monotonic()
    candidates = _search_haisou(keyword)
    logger.info("Haisou search took %.2fs (%d results)", time.monotonic() - started, len(candidates))
    distinct = {}
    for candidate in candidates:
        if candidate["url"] not in seen:
            distinct.setdefault(candidate["url"], candidate)
    if not distinct and pansou_error:
        raise pansou_error
    yield from list(distinct.values())[:3]


def preview_first(candidates, excluded, account, *, report_failure=False):
    last_error = None
    with ExitStack() as stack:
        preview = None
        for candidate in (item for item in candidates if item["url"] not in excluded):
            if preview is None:
                preview = stack.enter_context(candidate_previewer(account))
            started = time.monotonic()
            try:
                names, more = preview(candidate["url"], candidate["password"])
            except QuarkShareUnavailable as error:
                last_error = error
                continue
            finally:
                logger.info("Quark candidate preview took %.2fs", time.monotonic() - started)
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


def save_collected_rows(rows, tieba_invitations=False):
    questions = []
    for row in rows:
        title, snippet = row["title"], row["snippet"]
        if tieba_invitations:
            if row["source"] != "tieba" or not (EMAIL_INVITATION.search(title) or EMAIL_INVITATION.search(snippet)):
                continue
            title = EMAIL_ADDRESS.sub("[邮箱已隐藏]", title)
            snippet = EMAIL_ADDRESS.sub("[邮箱已隐藏]", snippet)
        elif not classifier.is_resource_request(title, snippet):
            continue
        questions.append(Question(url=row["url"], title=title, snippet=snippet, source=row["source"],
                                  asked_at=row["asked_at"], answer_count=row["answer_count"]))
    if questions:
        work_queue.record_requests(questions, prepare=not tieba_invitations)
        if not tieba_invitations:
            start_preparation()
    return len(questions)


def collect_for_review(job, tieba_invitations=False):
    job.thread.join()
    try:
        if job.error:
            collection_result.update(state="failed", message=job.error, count=0)
            return
        outcome = job.outcome or {}
        count = save_collected_rows(outcome.get("rows", []), tieba_invitations)
        message = outcome.get("reason") or ""
        if tieba_invitations and outcome.get("status") == "completed":
            message = f"采集完成，找到 {count} 篇邀请留邮箱领取资料的贴吧帖子。"
        collection_result.update(state=outcome.get("status", "failed"),
                                 message=message, count=count)
    except (OSError, sqlite3.Error, KeyError, ValueError):
        logger.exception("Unable to save collected questions")
        collection_result.update(state="failed", message="采集结果保存失败，请重试。", count=0)


@app.route("/review/api/collection/settings", methods=["GET", "POST"])
def collection_settings():
    with collection_lock:
        if request.method == "GET":
            return jsonify(config.load_collection())
        if not request.is_json or request.headers.get("X-Review-Request") != "1":
            abort(403, "此操作须从审核工作台发起。")
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "采集设置格式无效。")
        sources = body.get("sources")
        queries = body.get("search_queries")
        maximum = body.get("max_questions_per_query")
        interval = body.get("request_interval")
        if not isinstance(sources, list) or not sources or any(source not in ("zhidao", "tieba") for source in sources):
            abort(400, "请选择至少一个有效的检索来源。")
        if not isinstance(queries, list) or any(not isinstance(query, str) for query in queries):
            abort(400, "搜索词格式无效。")
        if type(maximum) is not int or not 5 <= maximum <= 100:
            abort(400, "每个搜索词的采集数量须为 5 到 100 的整数。")
        if type(interval) not in (int, float) or not 1 <= interval <= 30:
            abort(400, "检索间隔须为 1 到 30 秒。")
        config.save_collection(dict(
            sources=list(dict.fromkeys(sources)),
            search_queries=[query.strip() for query in queries if query.strip()],
            max_questions_per_query=maximum,
            request_interval=float(interval),
        ))
        return jsonify(ok=True)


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
        if operation in {"start", "start_tieba_invitations"}:
            if active:
                abort(409, "采集正在运行。")
            if any(active_login_job(job) for job in login_jobs.values()):
                abort(409, "请先完成或关闭远程账号登录。")
            settings = config.load()
            settings.update(config.load_collection())
            tieba_invitations = operation == "start_tieba_invitations"
            queries = TIEBA_INVITATION_QUERIES if tieba_invitations else settings.get("search_queries")
            if not queries:
                abort(409, "请先在采集设置中填写搜索词。")
            job = CollectionJob({
                "queries": queries, "sources": ["tieba"] if tieba_invitations else settings.get("sources", ["zhidao"]),
                "first_post_only": tieba_invitations,
                "max_per_query": settings["max_questions_per_query"], "interval": settings["request_interval"],
                "browser_dir": settings["playwright_browser_path"], "browser_handoff": os.getenv("BROWSER_HANDOFF") == "1",
            }, on_batch=None if tieba_invitations else save_collected_rows)
            collection_job = job
            job.thread.start()
            collection_thread = Thread(target=collect_for_review, args=(job, tieba_invitations), daemon=True)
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
                        storage_state_path=str(BAIDU_STATE_PATH), log_callback=logger.info)
    try:
        try:
            answerer.start()
        except (PlaywrightError, OSError, ValueError) as exc:
            logger.warning("Baidu answer browser startup failed qid=%s type=%s", match[1], type(exc).__name__)
            return jsonify(error="服务器无法启动百度答题浏览器，请稍后重试。"), 503
        result = answerer.answer(
            f"https://zhidao.baidu.com/question/{match[1]}.html", match[1], draft,
            before_submit=lambda: work_queue.reserve_answer_submission(url, row["share_url"]),
        )
    finally:
        answerer.stop()
    if result.success and work_queue.record_answer(url, row["share_url"]):
        return jsonify(ok=True)
    if work_queue.answer_submission_started(url):
        logger.warning("Baidu answer unconfirmed qid=%s reason=%s",
                       match[1], result.failure_reason or "record_answer")
        messages = {
            "submit_request_missing": "工作台没有检测到百度发出这条回答的提交请求。",
            "submit_response_missing": "检测到百度的提交请求，但未取得一份完整且唯一的响应。",
            "submit_http_error": "百度提交接口返回了 HTTP 错误。",
            "submit_rejected": "百度提交接口返回了错误码。",
            "submit_acknowledged": "百度提交接口返回成功码，页面尚无可确认的发布回执。",
            "login_required": "提交时百度要求重新登录。",
            "verification_required": "提交时百度要求安全验证。",
        }
        message = messages.get(result.failure_reason, "百度没有返回可确认的发布回执。")
        if result.failure_detail:
            message += f"（{result.failure_detail}）"
        return jsonify(error=message + "请到原问题或「我的回答」核对。", unconfirmed=True), 409
    reason = result.failure_reason
    logger.warning("Baidu answer failed before submission qid=%s reason=%s", match[1], reason)
    if reason == "question_changed":
        return jsonify(error="问题状态已变更，请重新打开并核对。"), 409
    messages = {
        "answer_limit": "系统已有这条问题的答题记录。请打开原问题核对。",
        "verification_required": "百度要求安全验证。请打开原问题，按百度的提示验证后继续。",
        "login_required": "百度要求重新登录。请在工作台的账号设置中登录百度后重试。",
        "open_question": "服务器未能打开百度原问题。请打开原问题检查页面是否可访问。",
        "editor_missing": "百度页面没有显示答题输入框。请打开原问题，查看是否还能回答。",
        "answer_editor": "工作台未能填写百度的答题输入框。请打开原问题发布。",
        "submit_unavailable": "百度页面没有可用的提交按钮。请打开原问题查看。",
        "submit_button": "工作台未能操作百度的提交按钮。请打开原问题查看。",
        "existing_receipt": "百度页面已显示提交成功的提示。请打开原问题核对。",
    }
    return jsonify(error=messages.get(reason, "未能提交回答。请打开原问题核对。")), 422


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    start_preparation()
    serve(app, host="127.0.0.1", port=int(os.getenv("REVIEW_PORT", "8503")), threads=6)
