"""
Playwright 自动答题器

使用方式：
    ans = Answerer(cookie="xxx", browser_path="playwright-browsers", headless=False)
    ans.start()
    ans.answer("https://zhidao.baidu.com/question/xxx.html", "这是答案文本")
    ans.stop()
"""

import json
import logging
import re
import time
import threading
from pathlib import Path
from dataclasses import dataclass, field
from html import unescape
from typing import Callable, Optional
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright, Page, BrowserContext, TimeoutError as PlaywrightTimeout


ANSWERED_LOG_PATH = Path("data/answered.json")
logger = logging.getLogger(__name__)


@dataclass
class AnswerLog:
    qid: str
    url: str
    answer_text: str
    success: bool
    timestamp: float = field(default_factory=time.time)
    failure_reason: str = ""
    failure_detail: str = ""

    def to_row(self) -> dict:
        return {
            "qid": self.qid,
            "url": self.url,
            "success": self.success,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.timestamp)),
            "preview": self.answer_text[:60].replace("\n", " "),
        }


class Answerer:
    def __init__(
        self,
        cookie: str = "",
        browser_path: str = "playwright-browsers",
        headless: bool = True,
        max_per_question: int = 3,
        storage_state_path: str = "data/login_state.json",
        log_callback: Optional[Callable[[str], None]] = None,
    ):
        self.cookie = cookie
        self.browser_path = browser_path
        self.headless = headless
        self.max_per_question = max_per_question
        self.storage_state_path = Path(storage_state_path)
        self.log_cb = log_callback or (lambda m: print(f"[answerer] {m}"))

        self._answered: dict[str, int] = self._load_answered()
        self._lock = threading.Lock()

        self._pw = None
        self._browser = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    # ------------------------------------------------------------------
    @staticmethod
    def _load_answered() -> dict:
        if ANSWERED_LOG_PATH.exists():
            try:
                return json.loads(ANSWERED_LOG_PATH.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_answered(self):
        ANSWERED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        ANSWERED_LOG_PATH.write_text(
            json.dumps(self._answered, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    def start(self):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=self.headless,
            # 指定本地浏览器路径，避免系统权限问题
            executable_path=self._find_chromium(),
        )

        # 优先用已保存的登录会话（Cookie + localStorage + sessionStorage 全套）
        context_kwargs = {
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "viewport": {"width": 1280, "height": 800},
        }
        if self.storage_state_path.exists():
            context_kwargs["storage_state"] = str(self.storage_state_path)
            self.log_cb(f"已加载登录会话: {self.storage_state_path.name}")

        self._context = self._browser.new_context(**context_kwargs)

        # 没有会话文件但有 Cookie 字符串 → 用 Cookie 兜底
        if not self.storage_state_path.exists() and self.cookie:
            self._inject_cookie(self.cookie)

        self._page = self._context.new_page()
        self.log_cb("浏览器已启动")

    def _find_chromium(self) -> str | None:
        """在项目内 playwright-browsers 里找 chromium 可执行文件"""
        base = Path(self.browser_path)
        if not base.exists():
            return None
        for p in base.rglob("chrome.exe"):
            return str(p)
        return None

    def _inject_cookie(self, raw: str):
        cookies = []
        for pair in raw.split(";"):
            pair = pair.strip()
            if "=" not in pair:
                continue
            name, value = pair.split("=", 1)
            cookies.append({
                "name": name.strip(),
                "value": value.strip(),
                "domain": ".baidu.com",
                "path": "/",
            })
        if cookies:
            self._context.add_cookies(cookies)
            self.log_cb(f"已注入 {len(cookies)} 条 Cookie")

    def stop(self):
        if self._page:
            try: self._page.close()
            except Exception: pass
        if self._context:
            try: self._context.close()
            except Exception: pass
        if self._browser:
            try: self._browser.close()
            except Exception: pass
        if self._pw:
            try: self._pw.stop()
            except Exception: pass
        self.log_cb("浏览器已关闭")

    def _page_blocker(self) -> str:
        location = urlsplit(self._page.url)
        title = self._page.title()
        if "/verify" in location.path or "安全验证" in title or "验证码" in title:
            return "verification_required"
        if location.hostname in {"passport.baidu.com", "wappass.baidu.com"}:
            return "verification_required" if "verify" in location.path else "login_required"
        return ""

    def _find_answer_editor(self):
        page = self._page
        editor_iframe = "#answer-editor iframe[id^='ueditor_']"
        answer_bar = page.locator("#answer-bar")
        iframe_editor = page.frame_locator(editor_iframe).locator("body[contenteditable='true']")
        if answer_bar.is_visible() or page.locator(editor_iframe).is_visible():
            if not page.locator(editor_iframe).is_visible():
                answer_bar.click(timeout=5000)
            try:
                iframe_editor.wait_for(state="visible", timeout=8000)
            except PlaywrightTimeout:
                return None
            return iframe_editor

        entry = page.get_by_text("我要回答", exact=True).locator("visible=true").first
        if entry.is_visible():
            entry.click(timeout=5000)
            time.sleep(1)
        for selector in (
            "div.ask-edit-area textarea",
            "div.editor-content[contenteditable='true']",
            "div[contenteditable='true']",
            "textarea:not(.accusation-content)",
        ):
            editor = page.locator(f"{selector}:visible").first
            if editor.is_visible():
                return editor
        return None

    def _submit_with_receipt(self, button, receipt, qid: str) -> tuple[str, str]:
        requests = []
        finished = []

        def track(request):
            url = urlsplit(request.url)
            if (request.method != "POST" or url.scheme != "https" or url.netloc != "zhidao.baidu.com"
                    or url.path.rstrip("/") != "/submit/ajax"):
                return
            try:
                data = request.post_data_json
            except (ValueError, PlaywrightError):
                return
            if isinstance(data, dict) and str(data.get("cm")) == "100009" and str(data.get("qid")) == qid:
                requests.append(request)

        def track_finished(request):
            if request in requests:
                finished.append(request)

        page = self._page
        page.on("request", track)
        page.on("requestfinished", track_finished)
        try:
            try:
                button.click(timeout=5000)
                receipt.wait_for(state="visible", timeout=10000)
                return "", ""
            except PlaywrightTimeout:
                if not requests:
                    return self._page_blocker() or "submit_request_missing", ""
                if len(requests) != 1 or len(finished) != 1:
                    return "submit_response_missing", ""

                response = finished[0].response()
                if response is None:
                    return "submit_response_missing", ""
                logger.warning("Baidu answer response without page receipt qid=%s http=%s", qid, response.status)
                if not response.ok:
                    return "submit_http_error", ""
                try:
                    data = response.json()
                except (ValueError, PlaywrightError):
                    return "receipt", ""
                if not isinstance(data, dict):
                    return "receipt", ""
                code = str(data.get("errorNo", data.get("errno", "")))
                if not re.fullmatch(r"-?[0-9]{1,12}", code):
                    return "receipt", ""
                logger.warning("Baidu answer response code qid=%s error_no=%s", qid, code)
                if code == "0":
                    return "submit_acknowledged", ""
                detail = f"错误码 {code}"
                info = data.get("data", data)
                info = info.get("info") if isinstance(info, dict) else None
                if isinstance(info, str):
                    message = unescape(re.sub(r"<[^>]*>", "", info[:2000]))
                    message = "".join(char if char.isprintable() else " " for char in message)
                    if message := " ".join(message.split())[:240]:
                        detail += f" · {message}"
                return "submit_rejected", detail
        finally:
            page.remove_listener("request", track)
            page.remove_listener("requestfinished", track_finished)

    # ------------------------------------------------------------------
    def answer(self, question_url: str, question_qid: str, answer_text: str, *, before_submit=None) -> AnswerLog:
        def failed(reason: str, detail: str = "") -> AnswerLog:
            self.log_cb(f"[fail] qid={question_qid} reason={reason}")
            return AnswerLog(question_qid, question_url, answer_text, False,
                             failure_reason=reason, failure_detail=detail)

        with self._lock:
            count = self._answered.get(question_qid, 0)
            if count >= self.max_per_question:
                return failed("answer_limit")

        if not self._page:
            raise RuntimeError("未启动浏览器，请先调用 start()")

        self.log_cb(f"打开: {question_url}")
        stage = "open_question"
        try:
            response = self._page.goto(question_url, wait_until="domcontentloaded", timeout=30000)
            if blocker := self._page_blocker():
                return failed(blocker)
            if response is not None and response.status >= 400:
                return failed("open_question")

            stage = "answer_editor"
            # The answer bar can be visible before Baidu binds its click handler.
            try:
                self._page.wait_for_load_state("load", timeout=10000)
            except PlaywrightTimeout:
                self.log_cb(f"[warn] qid={question_qid} question load timed out")
            if blocker := self._page_blocker():
                return failed(blocker)
            textarea = self._find_answer_editor()
            if blocker := self._page_blocker():
                return failed(blocker)
            if textarea is None:
                return failed("editor_missing")

            textarea.fill(answer_text, timeout=5000)

            # 提交
            stage = "submit_button"
            submitted = False
            selectors = [
                "#answer-editor a.new-editor-deliver-btn",
                "button.answer-submit-btn",
                "button:has-text('提交回答')",
                "a:has-text('提交回答')",
            ]
            if before_submit is None:
                selectors.append("button:has-text('发布')")
            receipt = self._page.get_by_text(
                re.compile(r"^(?:回答成功|回答已提交|回答提交成功|回答发布成功)[。！!\s]*$")
            ) if before_submit is not None else None
            if receipt is not None:
                success_text = re.compile(r"^提交成功[。！!\s]*$")
                editor_receipt = self._page.locator("#answer-editor .success-tip:visible").filter(
                    has_text=success_text
                )
                dialog_receipt = self._page.locator(".visit-join-model-wrap .ui-dialog-titlebar").get_by_text(
                    success_text
                ).locator("visible=true")
                receipt = receipt.locator("visible=true").or_(editor_receipt).or_(dialog_receipt).first
                if receipt.is_visible():
                    return failed("existing_receipt")
            for btn_sel in selectors:
                try:
                    btn = self._page.query_selector(btn_sel)
                    if btn and btn.is_visible():
                        if before_submit is not None:
                            if not btn.is_enabled():
                                continue
                            if not before_submit():
                                return failed("question_changed")
                            stage = "receipt"
                            reason, detail = self._submit_with_receipt(btn, receipt, question_qid)
                            if reason:
                                return failed(reason, detail)
                            submitted = True
                            break
                        btn.click()
                        submitted = True
                        break
                except Exception:
                    if before_submit is not None:
                        raise
                    continue

            if not submitted:
                return failed(self._page_blocker() or "submit_unavailable")

            if receipt is None:
                time.sleep(3)

            # 保存计数
            stage = "save_answer_count"
            with self._lock:
                self._answered[question_qid] = count + 1
                self._save_answered()

            self.log_cb(f"[ok] 回答成功: {question_qid}")
            return AnswerLog(question_qid, question_url, answer_text, True)

        except Exception as e:
            self.log_cb(f"[error] qid={question_qid} stage={stage} type={type(e).__name__}")
            return failed(stage)
