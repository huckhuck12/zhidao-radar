"""Streamlit workflow for matching, saving and sharing one resource request."""

import logging
import os
import re
import sqlite3
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import streamlit as st
from streamlit.components.v1 import iframe

import work_queue
import config
from collection_job import CollectionJob, browser_jobs
from crawler import _find_chromium
from quark_transfer import (
    QuarkError, QuarkShareUnavailable, create_candidate_share, preview_candidate, read_session, read_transfer_status,
    save_candidate,
)
from playwright.sync_api import Error as PlaywrightError, sync_playwright
from resources import Resource, ResourceDB

PROVIDERS = {
    "quark": ("夸克网盘", "pan.quark.cn"),
    "baidu": ("百度网盘", "pan.baidu.com"),
}
PANSOU_API = "https://so.252035.xyz/api/search"
logger = logging.getLogger(__name__)


class PanSouError(ValueError):
    """A search failure that can be shown to the operator."""


def _parse_https(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.port is None:
            return parsed
    except ValueError:
        pass
    return None


def _share_provider(url):
    parsed = _parse_https(url)
    if not parsed:
        return None
    for provider, (_, host) in PROVIDERS.items():
        if parsed.netloc.lower() != host:
            continue
        if re.fullmatch(r"/s/[\w-]+/?", parsed.path, re.ASCII):
            return provider
        if provider == "baidu" and parsed.path == "/share/init":
            share_id = parse_qs(parsed.query).get("surl", [""])[0]
            if re.fullmatch(r"[\w-]+", share_id, re.ASCII):
                return provider
    return None


def share_from_account(resource, accounts):
    provider = _share_provider(resource.url)
    return bool(provider and resource.account and resource.account == accounts.get(provider))


def _share_identity(url):
    provider = _share_provider(url)
    if provider:
        parsed = urlsplit(url)
        share_id = parse_qs(parsed.query).get("surl", [""])[0] if parsed.path == "/share/init" else (
            parsed.path.rstrip("/").rsplit("/", 1)[-1]
        )
        if provider == "baidu" and parsed.path != "/share/init":
            share_id = share_id.removeprefix("1")
        return provider, share_id
    return None


def _search_pansou(keyword, provider):
    for attempt in (1, 2):
        try:
            response = httpx.get(os.getenv("PANSOU_SEARCH_URL") or PANSOU_API,
                                 params={"kw": keyword, "cloud_types": provider, "res": "merge"},
                                 headers={"Accept": "application/json"},
                                 timeout=httpx.Timeout(18.0, connect=6.0))
            response.raise_for_status()
            break
        except httpx.TransportError as error:
            logger.warning("PanSou transport error (attempt %s, %s)", attempt, type(error).__name__)
            message = ("PanSou 搜索超时，请重试。" if isinstance(error, httpx.TimeoutException)
                       else "服务器连接 PanSou 失败，请重试。")
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            logger.warning("PanSou HTTP %s (attempt %s)", status, attempt)
            if status == 429:
                raise PanSouError("PanSou 请求过多，请稍后再搜。") from error
            message = f"PanSou 返回 HTTP {status}，请稍后重试。"
            if status not in (500, 502, 503, 504):
                raise PanSouError(message) from error
        if attempt == 2:
            raise PanSouError(message)
        time.sleep(0.5)

    try:
        payload = response.json()
    except ValueError as error:
        logger.warning("PanSou returned invalid JSON")
        raise PanSouError("PanSou 返回的数据暂时无法读取。") from error
    if not isinstance(payload, dict) or payload.get("code") != 0:
        logger.warning("PanSou returned an unsuccessful response")
        raise PanSouError("PanSou 未能完成搜索，请稍后重试。")
    data = payload.get("data")
    groups = data.get("merged_by_type") if isinstance(data, dict) else None
    if groups is None and isinstance(data, dict) and data.get("total") == 0:
        return []
    if not isinstance(groups, dict):
        raise PanSouError("PanSou 返回的数据暂时无法读取。")
    entries = groups.get(provider, [])
    if not isinstance(entries, list):
        raise PanSouError("PanSou 返回的数据暂时无法读取。")

    results = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            continue
        url = entry["url"].strip()
        if _share_provider(url) != provider:
            continue
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        identity = (parsed.path.rstrip("/"), query.get("surl", [""])[0])
        if identity in seen:
            continue
        seen.add(identity)
        results.append({"url": url, "title": str(entry.get("note") or url)[:200],
                        "password": str(entry.get("password") or query.get("pwd", [""])[0])[:64]})
        if len(results) == 20:
            break
    return results


def _search_haisou(keyword):
    candidates = []
    try:
        with sync_playwright() as playwright:
            executable = _find_chromium(config.load()["playwright_browser_path"]) if os.name == "nt" else None
            browser = playwright.chromium.launch(timeout=15000, executable_path=os.path.abspath(executable) if executable else None)
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.goto("https://haisou.cc/", wait_until="domcontentloaded", timeout=8000)
                page.get_by_role("textbox").first.fill(keyword)
                page.get_by_role("textbox").first.press("Enter")
                quark = page.get_by_text("夸克", exact=True).first
                quark.hover()
                page.get_by_role("button", name="仅选此云盘", exact=True).click()
                page.get_by_role("button", name="搜索", exact=True).click()
                results = page.locator('tr:has(img[src$="/quark.png"]) a[href*="/s/"]')
                results.first.wait_for()
                details = results.evaluate_all("""links => links.slice(0, 3).map(link => ({
                    url: link.href, title: link.textContent.trim()
                }))""")
                for detail in details:
                    try:
                        if not re.fullmatch(r"https://haisou\.cc/s/[A-Za-z0-9_-]+", detail["url"]):
                            continue
                        page.goto(detail["url"], wait_until="domcontentloaded", timeout=8000)
                        page.get_by_role("button", name="获取该分享资源", exact=True).click()
                        share = page.get_by_role("link", name="打开分享", exact=True)
                        share.wait_for()
                        url = share.get_attribute("href") or ""
                        if _share_provider(url) != "quark":
                            continue
                        text = page.locator("body").inner_text()
                        code = re.search(r"提取密码[：:]\s*([a-zA-Z0-9]{4})\b", text)
                        candidates.append({"url": url, "title": detail["title"][:200],
                                           "password": code[1] if code else ""})
                    except PlaywrightError as error:
                        logger.info("Haisou share unavailable (%s)", type(error).__name__)
            finally:
                browser.close()
    except PlaywrightError as error:
        logger.info("Haisou web search unavailable (%s)", type(error).__name__)
    return candidates


def _resource_keyword(title):
    names = [name.strip() for name in re.findall(r"《([^《》]+)》", title) if name.strip()]
    if names:
        return " ".join(names)
    original = title.strip()
    keyword = re.sub(r"^(?:求助|求问|请问|求分享|跪求|有没有|谁有|哪位有)[\s：:，,]*|^求[\s：:，,]+",
                     "", original)
    keyword = keyword.strip(" ，,：:？?！!。")
    keyword = re.sub(r"(?:的|[\s，,]+)(?:夸克|百度)?(?:网盘)?(?:资源|链接|下载地址)(?:在哪里|在哪|吗)?$",
                     "", keyword)
    return keyword.strip() or original


def _search_variants(keyword):
    yield keyword
    simpler = re.sub(r"[\s(（]*(?:[vV]\d+(?:\.\d+)*|20\d{2}年?版)[)）]?\s*$", "", keyword).strip()
    if simpler and simpler != keyword:
        yield simpler


def _render_candidate_preview(url, password, account, key):
    preview_key = (key, url, password, account)
    if st.button("验证链接并预览文件", key=f"{key}:preview"):
        st.session_state.pop("quark_preview", None)
        try:
            with st.spinner("正在读取夸克分享…"):
                names, more = preview_candidate(url, password, account)
            st.session_state["quark_preview"] = (preview_key, names, more)
        except QuarkError as exc:
            st.warning(str(exc))
        except (PlaywrightError, OSError, ValueError, KeyError, TypeError):
            st.warning("暂时无法验证夸克分享，请稍后重试。")
    preview = st.session_state.get("quark_preview")
    if preview and preview[0] == preview_key:
        _, names, more = preview
        st.success("链接可读取，以下是分享根目录。")
        st.text("\n".join(names))
        if more:
            st.caption("仅显示前 10 项。")


def _save_pansou_candidate(url, provider, selected, feedback_key):
    st.session_state[feedback_key] = work_queue.record_candidate(
        url, provider, selected["url"], selected["password"],
    )


def _render_pansou(task, provider, label, account):
    url = task["url"]
    key = f"pansou:{url}:{provider}"
    keyword = st.text_input("资源搜索关键词", value=_resource_keyword(task["title"])[:200],
                            max_chars=200, key=f"{key}:keyword").strip()
    search = st.button(f"用 PanSou 搜索{label}资源", key=f"{key}:search", disabled=not keyword)
    if keyword:
        host = PROVIDERS[provider][1]
        site = f"{host}/s/" if provider == "quark" else host
        site_query = f"site:{site} {keyword}"
        baidu_query = urlencode({"wd": site_query})
        bing_query = urlencode({"q": site_query})
        with st.popover("备用搜索"):
            st.markdown(f"[百度搜索](https://www.baidu.com/s?{baidu_query})\n\n"
                        f"[Bing 搜索](https://www.bing.com/search?{bing_query})\n\n"
                        "[打开盘搜搜](https://www.pansoso.com/)")
            st.caption("外部搜到的分享可粘贴到候选栏。")
    if search:
        st.session_state.pop("pansou_results", None)
        try:
            with st.spinner("正在搜索 PanSou…"):
                for query in _search_variants(keyword):
                    results = _search_pansou(query, provider)
                    if results:
                        break
            st.session_state["pansou_results"] = (key, keyword, query, results)
            st.session_state.pop(f"{key}:result", None)
        except PanSouError as error:
            st.warning(str(error))
            return
        except (httpx.HTTPError, ValueError):
            st.warning("PanSou 暂时无法返回结果。可以重试，或打开「备用搜索」。")
            return

    saved = st.session_state.get("pansou_results")
    if not saved or saved[:2] != (key, keyword):
        return
    _, _, query, results = saved
    if not results:
        st.info("没有搜到该网盘的候选链接，可以换个关键词。")
        return

    index = st.selectbox("PanSou 候选链接", range(len(results)), key=f"{key}:result",
                         format_func=lambda i: results[i]["title"])
    selected = results[index]
    st.caption(f"实际搜索词：{query}")
    st.link_button("打开搜索结果", selected["url"])
    if provider == "quark" and account:
        _render_candidate_preview(selected["url"], selected["password"], account, key)
    feedback_key = f"{key}:saved"
    st.button("保存为候选", key=f"{key}:save", on_click=_save_pansou_candidate,
              args=(url, provider, selected, feedback_key))
    saved_candidate = st.session_state.pop(feedback_key, None)
    if saved_candidate is True:
        st.success("已保存为候选。")
    elif saved_candidate is False:
        st.warning("当前问题状态已变更，候选未保存。")


def _save_quark_share(task, resources, account, candidate, title):
    link, code = create_candidate_share(candidate, title, account)
    resources.save_share(Resource(title, [title], link, code, "", account=account))
    work_queue.attach_resource(task["url"], "quark", link)


def _render_quark_transfer_status(candidate, account):
    try:
        status, count = read_transfer_status(candidate, account)
    except (OSError, sqlite3.Error, ValueError):
        st.warning("暂时无法读取转存记录。")
        return
    if status == "confirmed":
        st.success(f"夸克已确认转存 {count} 项到绑定账号的根目录。")
    elif status == "pending":
        st.info("转存任务已提交，夸克尚未确认成功。可再次点击转存查询结果。")
    elif status == "unknown":
        st.warning("上次转存结果未知，请在夸克根目录核对。")
    else:
        st.caption("当前候选暂无转存记录。")


def _prepare_quark_review(task, account):
    if _share_provider(task["candidate"]) == "quark":
        candidates = [{"url": task["candidate"], "password": task["candidate_password"],
                       "title": task["title"]}]
    else:
        candidates = []
        for query in _search_variants(_resource_keyword(task["title"])[:200]):
            candidates = _search_pansou(query, "quark")
            if candidates:
                break
    if not candidates:
        raise QuarkError("没有找到夸克资源，可以在手动处理里换关键词。")

    for candidate in candidates[:3]:
        try:
            names, more = preview_candidate(candidate["url"], candidate["password"], account)
        except QuarkShareUnavailable:
            continue
        return candidate, names, more
    raise QuarkError("前 3 个候选无法读取，请在手动处理中查看其他结果或更换关键词。")


def _render_quark_review(task, resources, account):
    st.subheader("审核夸克资源")
    session = read_session()
    if session.get("account") != account or not session.get("identity"):
        st.caption("在上方绑定夸克账号后，即可准备待审核资源。")
        return

    review_key = (task["url"], task["title"], task["candidate"], task["candidate_password"], account)
    if st.button("查找并准备审核", key="prepare_quark_review"):
        st.session_state.pop("quark_review", None)
        try:
            with st.spinner("正在查找资源并验证夸克链接…"):
                review = _prepare_quark_review(task, account)
            st.session_state["quark_review"] = (review_key, review)
        except (QuarkError, PanSouError) as exc:
            st.warning(str(exc))
        except (httpx.HTTPError, PlaywrightError, OSError, ValueError, KeyError, TypeError):
            st.warning("暂时无法准备审核，可以重试或打开手动处理。")

    saved = st.session_state.get("quark_review")
    if not saved or saved[0] != review_key:
        return
    candidate, names, more = saved[1]
    st.text(candidate["title"])
    st.link_button("打开候选分享", candidate["url"])
    st.text("\n".join(names))
    if more:
        st.caption("仅显示分享根目录前 10 项。")
    if st.button("审核通过，转存并生成草稿", type="primary"):
        saved_count = None
        try:
            with st.spinner("正在转存并生成分享链接…"):
                expected = (task["candidate"], task["share_url"], task["candidate_password"])
                if not work_queue.record_candidate(
                    task["url"], "quark", candidate["url"], candidate["password"], expected=expected,
                ):
                    raise QuarkError("此问题的状态已变更，请刷新后重试。")
                retry_key = (task["url"], task["title"], candidate["url"], candidate["password"], account)
                st.session_state["quark_review"] = (retry_key, saved[1])
                saved_count = len(save_candidate(candidate["url"], candidate["password"], account))
                title = _resource_keyword(task["title"]) or "夸克网盘资源"
                _save_quark_share(task, resources, account, candidate["url"], title)
            st.session_state.pop("quark_review", None)
            st.rerun(scope="fragment")
        except QuarkError as exc:
            st.warning(str(exc))
        except (PlaywrightError, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            st.warning("夸克操作未确认，可以重新审核并继续。")
        if saved_count is not None:
            st.success(f"夸克已确认转存 {saved_count} 项。可以重试生成回答草稿。")
    if st.button("改为手动挑选"):
        st.session_state.pop("quark_review", None)
        st.session_state[f"manual_resource:{task['url']}"] = True
        st.rerun(scope="fragment")


def _choose_resource(task, provider, resources, account):
    url = task["url"]
    label, host = PROVIDERS[provider]
    matches = [resource for resource, _ in resources.match(f"{task['title']} {task['snippet']}",
                                                            top_k=len(resources.resources))
               if _share_provider(resource.url) == provider]
    if matches:
        index = st.selectbox("资源库匹配", range(len(matches)),
                             format_func=lambda i: matches[i].category, key=f"match:{url}:{provider}")
        matched = matches[index]
        if share_from_account(matched, {provider: account}):
            if st.button("使用已转存的分享"):
                work_queue.attach_resource(url, provider, matched.url)
                st.rerun(scope="fragment")
        elif st.button("选为转存候选"):
            if work_queue.record_candidate(url, provider, matched.url, matched.password):
                st.rerun(scope="fragment")

    _render_pansou(task, provider, label, account)

    with st.form(f"candidate:{url}:{provider}"):
        candidate = st.text_input("候选资源链接", value=task["candidate"])
        candidate_password = st.text_input("候选提取码（选填）", value=task["candidate_password"])
        if st.form_submit_button("保存候选"):
            candidate = candidate.strip()
            if _parse_https(candidate):
                if work_queue.record_candidate(url, provider, candidate, candidate_password.strip()):
                    st.rerun(scope="fragment")
                st.warning("这道题已有分享链接或已完成，请刷新后再查看。")
            else:
                st.error("请输入完整的 HTTPS 资源链接。")

    if task["candidate"] and _parse_https(task["candidate"]):
        st.link_button("打开已保存的候选资源", task["candidate"])
        if task["candidate_password"]:
            st.code(task["candidate_password"], language="text")
    st.link_button(f"打开{label}", f"https://{host}/")
    if not account:
        st.info(f"请先在上方指定{label}账号。")
        return
    if provider == "quark" and _share_provider(task["candidate"]) == "quark":
        session = read_session()
        linked = session.get("account") == account and bool(session.get("identity"))
        if linked:
            _render_candidate_preview(task["candidate"], task["candidate_password"], account, f"saved:{url}")
        with st.form(f"quark-save:{url}"):
            if linked:
                st.text(f"转存位置：{account}（夸克昵称 {session['identity']['nickname']}）的根目录")
            else:
                st.caption("请先在上方的「指定网盘账号」里绑定夸克登录。")
            if st.form_submit_button("一键保存到夸克", disabled=not linked):
                try:
                    save_candidate(task["candidate"], task["candidate_password"], account)
                    st.rerun(scope="fragment")
                except QuarkError as exc:
                    st.error(str(exc))
                except (PlaywrightError, OSError, ValueError, KeyError, TypeError):
                    st.error("未能确认转存结果，请稍后核对夸克根目录或重新绑定登录。")
            if st.form_submit_button("一键生成分享链接", disabled=not linked):
                try:
                    title = task["title"].strip() or "夸克网盘资源"
                    _save_quark_share(task, resources, account, task["candidate"], title)
                    st.rerun(scope="fragment")
                except QuarkError as exc:
                    st.error(str(exc))
                except (PlaywrightError, OSError, ValueError, KeyError, TypeError):
                    st.error("未能读取新分享，请稍后重试或在夸克的「我的分享」核对。")
    st.caption(f"在{label}登录「{account}」，先转存或上传，再从该账号创建分享。")
    with st.form(f"saved-resource:{url}:{provider}"):
        share_url = st.text_input(f"我的{label}分享链接")
        password = st.text_input("提取码（选填）")
        name = st.text_input("资源名称", value=task["title"])
        keywords = st.text_input("资源库关键词（用逗号分隔）", value=task["title"])
        saved_to_account = st.checkbox(f"文件已保存到「{account}」，并由该账号创建分享")
        if st.form_submit_button("保存分享并生成回答", type="primary"):
            share_url = share_url.strip()
            if _share_provider(share_url) != provider or not name.strip():
                st.error(f"请输入有效的{label}分享链接和资源名称。")
                return
            if not saved_to_account:
                st.error("请先完成转存和分享，再确认保存。")
                return
            if _share_identity(share_url) in {_share_identity(task["candidate"]), _share_identity(task["share_url"])}:
                st.error("请填写从指定账号新建的分享链接。")
                return
            tags = [tag.strip() for tag in re.split(r"[,，]", keywords) if tag.strip()]
            embedded_password = parse_qs(urlsplit(share_url).query).get("pwd", [""])[0]
            resources.save_share(Resource(name.strip(), tags, share_url, password.strip() or embedded_password, "",
                                          account=account))
            work_queue.attach_resource(url, provider, share_url)
            st.rerun(scope="fragment")


def render_login_qr(job, provider, app_name):
    if st.button("获取放大的登录二维码", key=f"{provider}_get_qr"):
        job.qr_requested.set()
    qr = job.login_qr
    if qr and not job.qr_requested.is_set() and time.monotonic() - qr[0] < 45:
        st.image(qr[1], width=240)
        st.download_button("下载二维码", qr[1], f"{provider}-login.png", "image/png",
                           key=f"{provider}_download_qr", on_click="ignore")
        st.caption(f"保存到照片后，可在{app_name}的扫一扫中尝试从相册选图。"
                   "二维码过期时，请在登录窗口刷新，再重新获取。")


@st.fragment(run_every=1.0)
def _render_quark_login(account):
    session = read_session()
    if session.get("account") == account:
        st.text(f"已绑定夸克昵称：{session['identity']['nickname']}")
    with browser_jobs.lock:
        job = browser_jobs.quark
        active = job is not None and job.thread.is_alive()
        if st.button("打开夸克扫码登录", disabled=browser_jobs.busy()):
            if job and job.error:
                browser_jobs.quark = None
            job = CollectionJob({"quark_account": account})
            browser_jobs.quark = job
            job.thread.start()
            st.rerun(scope="fragment")
    if active:
        if job.awaiting_verification and not job.stop_requested.is_set():
            viewer = "/browser-verification/vnc.html?autoconnect=true&resize=scale&quality=4&show_dot=true&path=browser-verification%2Fwebsockify"
            st.markdown(f"[在新标签页打开夸克登录窗口]({viewer})")
            render_login_qr(job, "quark", "夸克 App")
            iframe(viewer, height=520)
            st.caption("在夸克官方页面登录指定账号，再点下方按钮保存会话。")
            bind = st.button("确认并绑定当前夸克登录")
            if bind:
                job.resume_requested.set()
        if st.button("关闭夸克登录窗口", disabled=job.stop_requested.is_set()):
            job.stop_requested.set()
        if job.messages:
            st.text(job.messages[-1]["msg"])
    elif job and job.outcome and job.outcome.get("status") == "linked" and st.session_state.get("quark_seen") is not job:
        st.session_state["quark_seen"] = job
        st.rerun(scope="app")
    elif job and job.error:
        st.warning("无法打开夸克登录窗口，请重试。")


def render_workflow():
    accounts = work_queue.drive_accounts()
    with st.expander("指定网盘账号（夸克扫码登录）", expanded=not accounts.get("quark")):
        with st.form("drive_accounts"):
            account_fields = {
                key: st.text_input(f"{label}账号标识", value=accounts.get(key, ""),
                                   help="填写你能在网盘页面辨认的昵称或账号备注。", max_chars=100)
                for key, (label, _) in PROVIDERS.items()
            }
            if st.form_submit_button("保存网盘账号"):
                for provider, account in account_fields.items():
                    work_queue.set_drive_account(provider, account.strip())
                st.rerun()
        if accounts.get("quark") and os.environ.get("BROWSER_HANDOFF") == "1":
            _render_quark_login(accounts["quark"])
        elif not accounts.get("quark"):
            st.caption("填写夸克昵称或账号备注并保存，扫码登录按钮就会显示在这里。")
    _render_question_queue()


def _set_question_skipped(url, skipped, selection_key):
    work_queue.set_question_skipped(url, skipped)
    st.session_state.pop(selection_key, None)


@st.fragment
def _render_question_queue():
    rows = work_queue.list_requests()
    queues = {"待回答": {}, "已跳过": {}, "已回答": {}}
    for row in rows:
        status = "已回答" if row["answered"] else "已跳过" if row["skipped"] else "待回答"
        queues[status][row["url"]] = row
    view = st.radio("问题状态", list(queues), horizontal=True, key="workflow_status",
                    format_func=lambda status: f"{status} {len(queues[status])}")

    tasks = queues[view]
    if not tasks:
        st.info("先在「采集」里搜集求资源的问题。" if not rows else f"暂无{view}的问题。")
        return

    selection_key = f"workflow_question:{view}"
    url = st.selectbox("采集到的问题", list(tasks), key=selection_key, format_func=lambda key:
                       f"{work_queue.answer_status(tasks[key]['answer_count'])}"
                       f" · {tasks[key]['asked_at'] or '提问时间未知'} · {tasks[key]['title']}")
    task = tasks[url]
    if task["snippet"]:
        st.caption(task["snippet"])

    links, actions = st.columns(2)
    links.link_button("打开原问题", url, use_container_width=True)
    if task["answered"]:
        return

    skipped = view == "已跳过"
    actions.button("恢复为待回答" if skipped else "跳过此问题", use_container_width=True,
                   on_click=_set_question_skipped, args=(url, not skipped, selection_key))
    if skipped:
        return

    accounts = work_queue.drive_accounts()
    resources = ResourceDB()
    quark_account = accounts.get("quark")
    with st.container():
        if quark_account and _share_provider(task["candidate"]) == "quark":
            _render_quark_transfer_status(task["candidate"], quark_account)
    share_url = task["share_url"]
    resource = next((item for item in resources.resources if item.url == share_url), None) if share_url else None
    if resource and share_from_account(resource, accounts):
        st.code(resource.build_answer_text(task["title"]), language="text")
        st.caption("复制上面的回答，到原问题页面提交。确认发布后再标记完成。")
        if st.button("标记为已回答"):
            work_queue.record_answer(url, share_url)
            st.rerun(scope="fragment")
        return

    provider = st.selectbox("保存到网盘", list(PROVIDERS),
                            index=list(PROVIDERS).index(task["provider"]),
                            format_func=lambda key: PROVIDERS[key][0], key=f"provider:{url}")
    if share_url:
        st.warning("请核对原关联资源，并保存指定账号创建的分享。")
    account = accounts.get(provider, "")
    if provider == "quark":
        _render_quark_review(task, resources, account)
        with st.expander("手动处理", expanded=st.session_state.get(f"manual_resource:{url}", False)):
            _choose_resource(task, provider, resources, account)
    else:
        _choose_resource(task, provider, resources, account)
