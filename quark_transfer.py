"""Bind an operator-approved Quark session and save selected public shares."""

import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

STATE = Path("data/quark_session.json")
TRANSFERS = Path("data/quark_transfers.sqlite3")
ACCOUNT_URL = "https://pan.quark.cn/account/info"
API = "https://drive-pc.quark.cn/1/clouddrive/"


class QuarkError(RuntimeError):
    pass


class QuarkShareUnavailable(QuarkError):
    pass


class QuarkRejected(QuarkError):
    def __init__(self, message, provider_message=""):
        super().__init__(message)
        self.provider_message = provider_message


def read_session():
    try:
        session = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return session if isinstance(session, dict) else {}


def save_session(account, identity, storage):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, delete=False, encoding="utf-8") as file:
        path = Path(file.name)
        try:
            json.dump({"account": account, "identity": identity, "storage": storage}, file)
            file.close()
            os.replace(path, STATE)
        finally:
            path.unlink(missing_ok=True)


def identity_from_response(payload):
    data = payload.get("data") or {}
    if not data.get("nickname"):
        raise QuarkError("夸克会话无效，请扫码登录。")
    return {"nickname": data["nickname"], "uid": str(data.get("uid") or data.get("user_id") or "")}


def _call(request, method, action, *, params=None, data=None):
    response = request.fetch(API + action, method=method,
                             params={"pr": "ucpro", "fr": "pc", **(params or {})},
                             data=data, timeout=12000, max_redirects=0)
    if not response.ok:
        raise QuarkError(f"夸克请求失败（HTTP {response.status}）。")
    payload = response.json()
    if payload.get("code") != 0:
        raise QuarkRejected(f"夸克拒绝了操作（代码 {payload.get('code', '未知')}）。请核对会话、链接和提取码。",
                            str(payload.get("message") or ""))
    return payload


def _share_id(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/s/([A-Za-z0-9_-]+)/?", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "pan.quark.cn" or not match:
        raise QuarkError("请输入有效的夸克网盘分享链接。")
    return match.group(1)


@contextmanager
def _account_request(account):
    session = read_session()
    if session.get("account") != account or not session.get("storage"):
        raise QuarkError("请先绑定指定的夸克网盘账号。")
    with sync_playwright() as pw:
        request = pw.request.new_context(storage_state=session["storage"], extra_http_headers={
            "Origin": "https://pan.quark.cn", "Referer": "https://pan.quark.cn/",
        })
        try:
            account_response = request.get(ACCOUNT_URL, params={"fr": "pc", "platform": "pc"},
                                           timeout=12000, max_redirects=0)
            identity = identity_from_response(account_response.json() if account_response.ok else {})
            if identity != session["identity"]:
                raise QuarkError("当前夸克登录身份有变化，请重新绑定。")
            yield request, identity
        finally:
            request.dispose()


def save_candidate(url, password, account):
    share_id = _share_id(url)
    password = password or parse_qs(urlsplit(url).query).get("pwd", [""])[0]
    with _account_request(account) as (request, identity):
        return _save_to_root(request, share_id, password, identity)


def read_transfer_status(url, account):
    share_id = _share_id(url)
    session = read_session()
    identity = session.get("identity") or {}
    owner = identity.get("uid") or identity.get("nickname")
    if not owner or session.get("account") != account or not TRANSFERS.exists():
        return "unrecorded", 0
    with closing(sqlite3.connect(f"{TRANSFERS.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transfers'").fetchone():
            return "unrecorded", 0
        row = db.execute("SELECT task, fids FROM transfers WHERE account=? AND share=?", (owner, share_id)).fetchone()
    if row is None:
        return "unrecorded", 0
    task, fids = row
    saved = json.loads(fids) if fids else []
    if not isinstance(saved, list):
        raise ValueError("Invalid saved Quark file IDs")
    if saved:
        return "confirmed", len(saved)
    return ("pending" if task else "unknown"), 0


def _share_token(request, share_id, password):
    return _call(request, "POST", "share/sharepage/token",
                 data={"pwd_id": share_id, "passcode": password})["data"]["stoken"]


def _share_page(request, share_id, token, page):
    return _call(request, "GET", "share/sharepage/detail", params={
        "pwd_id": share_id, "stoken": token, "pdir_fid": "0", "_page": page,
        "_size": 50, "_fetch_total": 1, "ver": "2",
    })


def preview_candidate(url, password, account):
    with candidate_previewer(account) as preview:
        return preview(url, password)


@contextmanager
def candidate_previewer(account):
    with _account_request(account) as (request, _):
        yield partial(_preview_candidate, request)


def _preview_candidate(request, url, password):
    share_id = _share_id(url)
    password = password or parse_qs(urlsplit(url).query).get("pwd", [""])[0]
    try:
        token = _share_token(request, share_id, password)
        detail = _share_page(request, share_id, token, 1)
    except QuarkRejected as exc:
        message = exc.provider_message
        if re.search(r"(提取码|访问码).*(错误|不正确|无效|不能为空)|(?:invalid|incorrect|wrong) passcode", message, re.I):
            raise QuarkShareUnavailable("提取码不正确或缺失，请核对后再试。") from exc
        if re.search(r"分享.*(失效|过期|取消|不存在)|share (?:expired|not found)", message, re.I):
            raise QuarkShareUnavailable("夸克提示该分享已失效或不存在。") from exc
        raise
    files = detail["data"]["list"]
    if not files:
        raise QuarkShareUnavailable("分享根目录没有可预览的文件。")
    names = [str(item.get("file_name") or "未命名项目") for item in files[:10]]
    return names, len(files) > len(names) or int(detail.get("metadata", {}).get("_total") or 0) > len(names)


def create_candidate_share(url, title, account):
    share_id = _share_id(url)
    with _account_request(account) as (request, identity):
        return _create_saved_share(request, share_id, title, identity)


def _create_saved_share(request, source_id, title, identity):
    key = (identity["uid"] or identity["nickname"], source_id)
    if not TRANSFERS.exists():
        raise QuarkError("请先一键保存到夸克。")
    with closing(sqlite3.connect(TRANSFERS)) as db:
        saved = db.execute("SELECT fids FROM transfers WHERE account=? AND share=?", key).fetchone()
        if not saved or not saved[0]:
            raise QuarkError("请先确认夸克转存成功。")
        db.execute("""CREATE TABLE IF NOT EXISTS created_shares (
                   account TEXT, source TEXT, task TEXT, share_id TEXT,
                   PRIMARY KEY(account, source))""")
        previous = db.execute(
            "SELECT task, share_id FROM created_shares WHERE account=? AND source=?", key
        ).fetchone()
        task, share_id = previous or ("", "")
        if previous and not task and not share_id:
            raise QuarkError("上一次创建分享的结果未知，请在夸克的「我的分享」核对。")
        if not task and not share_id:
            with db:
                reserved = db.execute("INSERT OR IGNORE INTO created_shares VALUES (?, ?, '', '')", key).rowcount
                if not reserved:
                    raise QuarkError("该资源已在创建分享，请稍后重试。")
            try:
                result = _call(request, "POST", "share", data={
                    "fid_list": json.loads(saved[0]), "title": title[:100],
                    "url_type": 1, "expired_type": 1,
                })["data"]
            except QuarkRejected:
                with db:
                    db.execute("DELETE FROM created_shares WHERE account=? AND source=?", key)
                raise
            task = result.get("task_id") or ""
            share_id = result.get("share_id") or ""
            with db:
                db.execute("UPDATE created_shares SET task=?, share_id=? WHERE account=? AND source=?",
                           (task, share_id, *key))
        for attempt in range(8):
            if share_id or not task:
                break
            result = _call(request, "GET", "task", params={"task_id": task, "retry_index": attempt})["data"]
            if result.get("status") == 2 and result.get("share_id"):
                share_id = result["share_id"]
                with db:
                    db.execute("UPDATE created_shares SET share_id=? WHERE account=? AND source=?",
                               (share_id, *key))
                break
            time.sleep(1)
        if not share_id:
            raise QuarkError("夸克暂未确认新分享。再次点击会查询已有任务。")
        share = _call(request, "POST", "share/password", data={"share_id": share_id})["data"]
        url = share.get("share_url") or ""
        if _share_id(url) == source_id:
            raise QuarkError("夸克返回的链接与原分享相同。")
        code = share.get("passcode") or parse_qs(urlsplit(url).query).get("pwd", [""])[0]
        return url, code


def _save_to_root(request, share_id, password, identity):
    key = (identity["uid"] or identity["nickname"], share_id)
    with closing(sqlite3.connect(TRANSFERS)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS transfers (account TEXT, share TEXT, task TEXT, fids TEXT, "
                   "PRIMARY KEY(account, share))")
        previous = db.execute("SELECT task, fids FROM transfers WHERE account=? AND share=?", key).fetchone()
        if previous and previous[1]:
            return json.loads(previous[1])
        task = previous[0] if previous else ""
        if previous and not task:
            raise QuarkError("上一笔请求的结果未知，请到夸克根目录核对。")
        if not task:
            token = _share_token(request, share_id, password)
            files = []
            for page in range(1, 3):
                detail = _share_page(request, share_id, token, page)
                files.extend(detail["data"]["list"])
                total = detail.get("metadata", {}).get("_total")
                if total is not None and int(total) > 100:
                    raise QuarkError("该分享根目录超过 100 项，请在夸克页面选择要保存的内容。")
                if len(detail["data"]["list"]) < 50 or (total is not None and len(files) >= int(total)):
                    break
            else:
                raise QuarkError("无法确认分享文件是否已全部列出，请在夸克页面选择。")
            if not files:
                raise QuarkError("分享没有可转存的文件。")
            ids = [item["fid"] for item in files]
            tokens = [item["share_fid_token"] for item in files]
            with db:
                reserved = db.execute("INSERT OR IGNORE INTO transfers VALUES (?, ?, '', '')", key).rowcount
                if not reserved:
                    raise QuarkError("该分享已有转存请求，请稍后刷新。")
            try:
                saved = _call(request, "POST", "share/sharepage/save", data={
                    "fid_list": ids, "fid_token_list": tokens, "to_pdir_fid": "0", "pwd_id": share_id,
                    "stoken": token, "pdir_fid": "0", "scene": "link",
                })
            except QuarkRejected:
                with db:
                    db.execute("DELETE FROM transfers WHERE account=? AND share=?", key)
                raise
            task = saved["data"]["task_id"]
            with db:
                db.execute("UPDATE transfers SET task=? WHERE account=? AND share=?", (task, *key))
        for attempt in range(8):
            result = _call(request, "GET", "task", params={"task_id": task, "retry_index": attempt})["data"]
            fids = result.get("save_as", {}).get("save_as_top_fids")
            if result.get("status") == 2 and fids:
                with db:
                    db.execute("UPDATE transfers SET fids=? WHERE account=? AND share=?", (json.dumps(fids), *key))
                return fids
            time.sleep(1)
        raise QuarkError("转存暂未确认。再次点击会查询同一任务。")
