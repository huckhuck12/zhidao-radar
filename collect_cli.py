"""
独立采集进程

Streamlit 在 Windows 上会把事件循环策略切成 Selector，导致 Playwright 无法
创建子进程（NotImplementedError / 直接卡死）。所以采集放到独立进程里跑，
面板只负责启动进程、转发日志、读取结果。

用法（由 app.py 调用）：
    python collect_cli.py <payload.json> <result.json> [stop-file]

payload.json 字段：queries / max_per_query / interval / headless / browser_dir / profile_dir
stdout 每行格式：<level>\\t<message>，level ∈ debug/info/success/warn/error
"""

import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

from crawler import collect_questions
from browser_handoff import BrowserHandoff
from login_helper import BAIDU_LOGIN_URL, save_baidu_session
from login_qr import enlarge_login_qr
from quark_transfer import ACCOUNT_URL, QuarkError, identity_from_response, save_session


async def capture_login_qr(page, domain, directory, log):
    url = urlsplit(page.url)
    if url.scheme != "https" or not url.hostname or not (
        url.hostname == domain or url.hostname.endswith("." + domain)
    ):
        log("请先打开官方页面的登录二维码。", "warn")
        return
    try:
        image = enlarge_login_qr(await page.screenshot(timeout=3000))
    except (PlaywrightError, OSError):
        image = None
    if image is None:
        log("未找到唯一可识别的二维码。请让登录二维码完整显示，再重新获取。", "warn")
        return
    temporary = directory / "login-qr.tmp"
    temporary.write_bytes(image)
    temporary.replace(directory / "login-qr.png")


async def run_browser_login(payload, stop_path):
    def log(message, level):
        print(f"{level}\t{message}", flush=True)

    handoff = BrowserHandoff(stop_path.parent, log, timeout=600)
    baidu = payload.get("baidu_login", False)
    account = payload.get("quark_account")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False, args=["--window-size=1024,768", "--window-position=0,0"])
        context = await browser.new_context(no_viewport=True)
        page = await context.new_page()
        url = BAIDU_LOGIN_URL if baidu else "https://pan.quark.cn/"
        navigation = asyncio.create_task(page.goto(url, wait_until="domcontentloaded"))

        async def confirm_login():
            if baidu:
                return save_baidu_session(await context.storage_state())

            try:
                response = await context.request.get(ACCOUNT_URL, params={"fr": "pc", "platform": "pc"},
                                                     timeout=6000, max_redirects=0)
                identity = identity_from_response(await response.json() if response.ok else {})
            except (QuarkError, ValueError):
                log("夸克还未确认登录，请在官方页面完成后再绑定。", "warn")
                return False
            state = await context.storage_state()
            state = {"cookies": [cookie for cookie in state["cookies"]
                                 if cookie["domain"].lstrip(".").endswith((".quark.cn",))
                                 or cookie["domain"].lstrip(".") == "quark.cn"],
                     "origins": []}
            save_session(account, identity, state)
            return True

        task = asyncio.create_task(handoff.wait(
            confirm_login,
            notice=("请在百度官方页面登录，再回面板保存会话。" if baidu
                    else "请在夸克官方页面扫码，再回面板绑定登录。"),
            success="已保存百度登录会话。" if baidu else "已绑定夸克登录会话。",
            retry=("尚未检测到百度登录，请完成登录后再点保存。" if baidu else "夸克登录尚未确认。"),
        ))
        qr_request = stop_path.with_name("capture-login-qr")
        try:
            while not task.done() and not stop_path.exists() and browser.is_connected():
                if qr_request.exists():
                    qr_request.unlink()
                    await capture_login_qr(page, "baidu.com" if baidu else "quark.cn", stop_path.parent, log)
                await asyncio.wait({task}, timeout=0.2)
            if task.done() and await task:
                return {"status": "linked"}
            return {"status": "closed"}
        finally:
            for pending in (task, navigation):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, navigation, return_exceptions=True)
            await browser.close()


async def run_collection(payload, stop_path):
    def log(msg, level="info"):
        print(f"{level}\t{msg}", flush=True)

    status = "completed"
    reason = ""
    batch_number = 0

    def publish_batch(questions):
        nonlocal batch_number
        batch_number += 1
        pending = stop_path.with_name("batch.tmp")
        pending.write_text(json.dumps([q.to_dict() for q in questions], ensure_ascii=False), encoding="utf-8")
        pending.replace(stop_path.with_name(f"batch-{batch_number:06}.json"))

    def mark_blocked(detail):
        nonlocal status, reason
        status = "blocked"
        reason = detail

    if stop_path and stop_path.exists():
        return {"status": "stopped", "rows": []}

    handoff = BrowserHandoff(stop_path.parent, log) if stop_path and payload.get("browser_handoff") else None
    task = asyncio.create_task(collect_questions(
        queries=payload["queries"],
        max_per_query=payload.get("max_per_query", 20),
        interval=payload.get("interval", 3.0),
        log_cb=log,
        headless=False if handoff else payload.get("headless", True),
        browser_dir=payload.get("browser_dir", "playwright-browsers"),
        profile_dir=payload.get("profile_dir", "data/browser_profile"),
        sources=payload.get("sources"),
        on_blocked=mark_blocked,
        handoff=handoff,
        first_post_only=payload.get("first_post_only", False),
        on_batch=publish_batch if stop_path and payload.get("stream_batches") else None,
    ))

    while stop_path and not task.done():
        if stop_path.exists():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            return {"status": "stopped", "rows": []}
        await asyncio.wait({task}, timeout=0.2)
    rows = [q.to_dict() for q in await task]
    return {"status": status, "reason": reason, "rows": rows}


def main():
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    stop_path = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    if "quark_account" in payload or payload.get("baidu_login"):
        outcome = asyncio.run(run_browser_login(payload, stop_path))
    else:
        outcome = asyncio.run(run_collection(payload, stop_path))
    Path(sys.argv[2]).write_text(
        json.dumps(outcome if stop_path else outcome["rows"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
