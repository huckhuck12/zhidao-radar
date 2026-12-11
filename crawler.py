"""
问题检索 + 详情爬取（Playwright 版）

背景：百度对无头/无 Cookie 的普通 HTTP 请求基本返回空内容或安全验证页，
站内搜索页也不再生效，因此检索层必须用真实浏览器内核执行。

检索策略：
  1. 打开 https://www.baidu.com/s?wd=site:zhidao.baidu.com+关键词
  2. 从结果卡片抓标题 + 摘要
  3. 结果链接是 baidu.com/link?url=... 跳转，用 APIRequestContext 读 Location 解析成真实问题页
  4. 摘要为空的问题，再开页面补正文

用法：
    async with Crawler(log_cb=print) as c:
        qs = await c.search(["求资源"], max_per_query=20)
        await c.enrich(qs)
"""

import asyncio
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import parse_qs, quote, urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# 支持的来源：检索用 site: 限定，URL 用正则识别（顺便提取 id）
SOURCES = {
    "zhidao": {
        "name": "百度知道",
        "site": "zhidao.baidu.com",
        "url_re": r"zhidao\.baidu\.com/question/(\d+)",
    },
    "tieba": {
        "name": "百度贴吧",
        "site": "tieba.baidu.com",
        "url_re": r"tieba\.baidu\.com/p/(\d+)",
    },
}

# 百度搜索结果页里每一条结果的容器选择器
RESULT_SELECTOR = "#content_left div.result, #content_left div.c-container"

EXTRACT_JS = r"""
(sel) => Array.from(document.querySelectorAll(sel)).map(el => {
  const a = el.querySelector('h3 a') || el.querySelector('a[href]');
  if (!a) return null;
  const title = (a.innerText || '').replace(/\s+/g, ' ').trim();
  const absEl = el.querySelector('.c-abstract, [class*="abstract"], [class*="content-right"]');
  let abstract = absEl ? (absEl.innerText || '') : '';
  if (!abstract.trim()) {
    // 摘要节点缺失时退回整块文本，去掉开头的标题
    abstract = el.innerText || '';
    if (title && abstract.trim().startsWith(title)) {
      abstract = abstract.trim().slice(title.length);
    }
  }
  return {
    href: a.href || '',
    title: title,
    abstract: abstract.replace(/\s+/g, ' ').replace(/\s*-?\s*百度知道\s*$/, '').trim()
  };
}).filter(Boolean)
"""

# 详情页：标题 + 正文（知道 / 贴吧都覆盖）
DETAIL_JS = r"""
(source) => {
  const h1 = document.querySelector('h1[class*="title"], h1, .core_title_txt');
  const body = document.querySelector(
    '.question-content, [class*="question-desc"], .ask-f-desc, .q-content, .rich-content-container, '
    + '.d_post_content, .post_content, .p_content'
  );
  const meta = document.querySelector('meta[name="description"]');
  const value = (node) => node?.getAttribute('datetime') || node?.getAttribute('content') || node?.textContent?.trim() || '';
  let askedAt = '';
  let answerCount = '';
  if (source === 'tieba') {
    const firstPost = document.querySelector('#j_p_postlist .l_post');
    if (firstPost) {
      try {
        const data = JSON.parse(firstPost.getAttribute('data-field') || '{}');
        if (Number(data.content?.post_no) === 1) {
          const tail = Array.from(firstPost.querySelectorAll('.post-tail-wrap .tail-info'));
          askedAt = data.content?.date || tail.map(value).find(text => /^\d{4}-/.test(text)) || '';
        }
      } catch {}
    }
  } else {
    const question = document.querySelector('[itemtype$="/Question"]');
    askedAt = value(question?.querySelector('[itemprop="datePublished"]'))
      || value(document.querySelector('.ask-time, #ask-time, .question-time'));
    answerCount = value(question?.querySelector('[itemprop="answerCount"]'))
      || value(document.querySelector('meta[itemprop="answerCount"]'));
    for (const node of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const data = JSON.parse(node.textContent);
        const entries = Array.isArray(data) ? data : (data['@graph'] || [data]);
        const entry = entries.find(item => item?.['@type'] === 'QAPage')?.mainEntity;
        const entity = Array.isArray(entry) ? entry[0] : entry;
        if (entity?.['@type'] === 'Question') {
          askedAt ||= entity.datePublished || '';
          answerCount ||= String(entity.answerCount ?? '');
        }
      } catch {}
    }
  }
  return {
    title: h1 ? (h1.innerText || '').trim() : '',
    body: body ? (body.innerText || '').trim() : '',
    firstPost: source === 'tieba'
      ? document.querySelector('#j_p_postlist .l_post')?.querySelector('.d_post_content')?.innerText?.trim() || ''
      : '',
    meta: meta ? (meta.content || '').trim() : '',
    asked_at: askedAt,
    answer_count: answerCount
  };
}
"""


def _normalize_question_time(value: str) -> str:
    match = re.search(
        r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
        r"(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?)?",
        value,
    )
    if not match:
        return ""
    year, month, day, hour, minute, second, offset = match.groups()
    try:
        date = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
        if offset:
            source_tz = timezone.utc
            if offset != "Z":
                digits = offset[1:].replace(":", "")
                delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
                source_tz = timezone(delta if offset[0] == "+" else -delta)
            date = date.replace(tzinfo=source_tz).astimezone(timezone(timedelta(hours=8)))
        return date.strftime("%Y-%m-%d %H:%M" if hour else "%Y-%m-%d")
    except ValueError:
        return ""


@dataclass
class Question:
    url: str
    qid: str = ""
    title: str = ""
    snippet: str = ""
    source_query: str = ""
    source: str = "zhidao"        # zhidao / tieba
    # 分类/匹配后填充
    is_resource: bool = False
    matched_keywords: List[str] = field(default_factory=list)
    asked_at: str = ""
    answer_count: int | None = None

    def __post_init__(self):
        if not self.qid:
            for key, cfg in SOURCES.items():
                m = re.search(cfg["url_re"], self.url)
                if m:
                    self.qid = m.group(1)
                    if not self.source:
                        self.source = key
                    break

    def to_dict(self) -> dict:
        return {
            "qid": self.qid,
            "url": self.url,
            "title": self.title,
            "snippet": self.snippet,
            "source_query": self.source_query,
            "source": self.source,
            "source_name": SOURCES.get(self.source, {}).get("name", self.source),
            "is_resource": self.is_resource,
            "matched_keywords": ",".join(self.matched_keywords),
            "asked_at": self.asked_at,
            "answer_count": self.answer_count,
        }


def _find_chromium(browser_dir: str = "playwright-browsers") -> Optional[str]:
    base = Path(browser_dir)
    if not base.exists():
        return None
    for p in base.rglob("chrome.exe"):
        return str(p)
    return None


class Crawler:
    """基于 Playwright 的检索器，使用持久化浏览器配置复用百度 Cookie"""

    def __init__(
        self,
        headless: bool = True,
        browser_dir: str = "playwright-browsers",
        profile_dir: str = "data/browser_profile",
        log_cb=None,
        handoff=None,
    ):
        self.headless = headless
        self.browser_dir = browser_dir
        self.profile_dir = profile_dir
        self._log = log_cb or (lambda msg, level="info": None)
        self._pw = None
        self._context = None
        self.blocked_reason = ""
        self.handoff = handoff

    async def __aenter__(self):
        self._pw = await async_playwright().start()
        exe = _find_chromium(self.browser_dir)
        Path(self.profile_dir).mkdir(parents=True, exist_ok=True)
        self._log(f"启动 Chromium（headless={self.headless}，持久化配置）", "debug")
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(Path(self.profile_dir).resolve()),
            headless=self.headless,
            executable_path=exe,
            user_agent=UA,
            viewport=None if self.handoff else {"width": 1366, "height": 900},
            no_viewport=bool(self.handoff),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=["--kiosk", "--force-device-scale-factor=1", "--window-size=1024,768", "--window-position=0,0"] if self.handoff
            else ["--disable-blink-features=AutomationControlled"],
        )
        self._context.set_default_timeout(25000)
        if not self.handoff:
            await self._context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
        return self

    async def __aexit__(self, *exc):
        try:
            if self._context:
                await self._context.close()
        finally:
            if self._pw:
                await self._pw.stop()

    # ------------------------------------------------------------------
    async def _resolve(self, href: str) -> Optional[str]:
        """把 baidu.com/link?url=... 跳转链接解析成真实 URL"""
        if "baidu.com/link?" not in href:
            return href
        try:
            resp = await self._context.request.get(href, max_redirects=0)
            loc = resp.headers.get("location") or resp.headers.get("Location")
            if loc:
                return loc
            # 没拿到 Location 就跟随一次
            resp2 = await self._context.request.get(href)
            return resp2.url
        except Exception as e:
            self._log(f"跳转解析失败 {href[:60]} — {type(e).__name__}", "debug")
            return None

    async def _is_blocked(self, page) -> bool:
        """判断是否被百度风控（安全验证页）"""
        try:
            if "wappass" in page.url or "/verify" in page.url:
                return True
            title = await page.title()
            return "安全验证" in title or "验证码" in title
        except Exception:
            return False

    async def _check_restriction(self, page, response, stage: str, original_url=None) -> bool:
        status = response.status if response is not None else None
        verification = await self._is_blocked(page)
        if verification:
            reason = "出现安全验证页"
            if status is not None:
                reason += f"（导航响应 HTTP {status}）"
        elif status == 403:
            reason = "请求被拒绝（HTTP 403）"
        elif status == 429:
            reason = "请求被限流（HTTP 429）"
        else:
            return False
        if verification and self.handoff and original_url:
            expected = urlsplit(original_url)

            async def original_page_ready():
                actual = urlsplit(page.url)
                if (actual.scheme, actual.netloc, actual.path) != (expected.scheme, expected.netloc, expected.path):
                    return False
                if await self._is_blocked(page):
                    return False
                if expected.hostname != "www.baidu.com":
                    return bool(await page.query_selector("main, #main, .question-content, .d_post_content, .ask-title"))
                if parse_qs(actual.query).get("wd") != parse_qs(expected.query).get("wd"):
                    return False
                return bool(await page.query_selector(RESULT_SELECTOR) or await page.get_by_text("没有找到", exact=False).count())

            if await self.handoff.wait(original_page_ready, clip=await self._verification_clip(page)):
                return False
        if not self.blocked_reason:
            self.blocked_reason = f"{stage} · {reason}"
            self._log(f"{self.blocked_reason}，本轮已停止采集。", "warn")
        return True

    async def _verification_clip(self, page):
        try:
            await page.bring_to_front()
            return await page.evaluate("""() => {
                if (screenX !== 0 || screenY !== 0 || innerWidth !== screen.width ||
                    innerHeight !== screen.height || devicePixelRatio !== 1) return null;
                const candidates = document.querySelectorAll(
                    '#verify-wrap, #verifyWrap, #captcha, #vcode, [role="dialog"], ' +
                    'iframe[src*="captcha"], iframe[src*="verify"]'
                );
                const visible = [...candidates].filter(element => {
                    const style = getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.visibility === 'visible' && rect.width >= 180 &&
                        rect.height >= 100 && rect.left >= 0 && rect.top >= 0 &&
                        rect.right <= innerWidth && rect.bottom <= innerHeight;
                });
                const containers = visible.filter(element =>
                    !visible.some(other => other !== element && other.contains(element))
                );
                if (containers.length !== 1) return null;
                const rect = containers[0].getBoundingClientRect();
                const left = Math.max(0, Math.floor(rect.left) - 24);
                const top = Math.max(0, Math.floor(rect.top) - 24);
                const right = Math.min(innerWidth, Math.ceil(rect.right) + 24);
                const bottom = Math.min(innerHeight, Math.ceil(rect.bottom) + 24);
                return `${right - left}x${bottom - top}+${left}+${top}`;
            }""")
        except PlaywrightError:
            return None

    async def _search_once(self, query: str, max_per_query: int, source: str = "zhidao"):
        """单次搜索指定来源，返回 (status, questions)；status ∈ ok/empty/blocked/error"""
        cfg = SOURCES[source]
        page = await self._context.new_page()
        try:
            rn = min(max_per_query * 2, 50)
            wd = quote("site:%s %s" % (cfg["site"], query))
            url = "https://www.baidu.com/s?wd=%s&rn=%d" % (wd, rn)
            resp = await page.goto(url, wait_until="domcontentloaded")
            if resp is None:
                return "error", []
            await page.wait_for_timeout(600)

            stage = f"百度搜索（{cfg['name']}）"
            if await self._check_restriction(page, resp, stage, url):
                return "blocked", []

            try:
                await page.wait_for_selector(RESULT_SELECTOR, timeout=8000)
            except Exception:
                if await self._check_restriction(page, resp, stage, url):
                    return "blocked", []
                content = await page.content()
                if "没有找到" in content or "未找到" in content:
                    self._log("  百度返回 0 条结果", "debug")
                    return "empty", []
                self._log("  未识别到搜索结果区域，请查看采集日志", "warn")
                return "error", []

            raw = await page.evaluate(EXTRACT_JS, RESULT_SELECTOR)
            self._log(f"  解析到 {len(raw)} 条原始结果", "debug")

            # 并发解析跳转链接
            sem = asyncio.Semaphore(5)

            async def one(item):
                async with sem:
                    real = await self._resolve(item["href"])
                    if not real or not re.search(cfg["url_re"], real):
                        return None
                    title = re.sub(
                        r"[-_]\s*(百度知道|百度贴吧|贴吧)\s*$", "", item["title"]
                    ).strip()
                    return Question(
                        url=real,
                        title=title,
                        snippet=item["abstract"][:400],
                        source=source,
                    )

            results = await asyncio.gather(*[one(i) for i in raw])
            out = [q for q in results if q]
            dropped = len(raw) - len(out)
            if dropped:
                self._log(f"  过滤非问题页/解析失败 {dropped} 条", "debug")
            return ("ok", out[:max_per_query]) if out else ("empty", [])
        finally:
            await page.close()

    # ------------------------------------------------------------------
    async def search(
        self,
        queries: List[str],
        max_per_query: int = 20,
        interval: float = 3.0,
        progress_cb=None,
        sources: Optional[List[str]] = None,
        on_batch=None,
    ) -> List[Question]:
        """按关键词和来源检索，冷却后补搜一次临时失败的组合。"""
        sources = list(dict.fromkeys(s for s in (sources or ["zhidao"]) if s in SOURCES))
        if not sources:
            sources = ["zhidao"]
        self._log(
            "检索来源：" + "、".join(SOURCES[s]["name"] for s in sources),
            "info",
        )

        all_qs: list[Question] = []
        unique_queries = dict.fromkeys(query.strip() for query in queries if query.strip())
        pending: list[tuple[str, str]] = [(q, s) for q in unique_queries for s in sources]
        for pass_no in (1, 2):
            if not pending:
                break
            if pass_no == 2:
                self._log(
                    f"补搜轮：{len(pending)} 个检索请求失败，冷却 30 秒后重试",
                    "info",
                )
                await asyncio.sleep(30)
            retry: list[tuple[str, str]] = []
            for i, (q, src) in enumerate(pending, 1):
                site_name = SOURCES[src]["name"]
                if progress_cb:
                    progress_cb(f"搜索中: {q} @{site_name}")
                tag = "补搜" if pass_no == 2 else ""
                self._log(f"{tag}[{i}/{len(pending)}] 搜索「{q}」@{site_name}", "info")
                t0 = time.time()
                try:
                    status, res = await self._search_once(q, max_per_query, src)
                except Exception as e:
                    self._log(f"  搜索异常：{type(e).__name__}: {e}", "error")
                    status, res = "error", []
                for item in res:
                    item.source_query = q
                all_qs.extend(res)
                if res and on_batch:
                    on_batch(res)
                self._log(
                    f"  本词命中 {len(res)} 条，累计 {len(all_qs)} 条"
                    f"（耗时 {time.time() - t0:.1f}s）",
                    "info" if res else "warn",
                )
                if status == "blocked":
                    break
                if status == "error":
                    retry.append((q, src))
                if i < len(pending):
                    await asyncio.sleep(interval + random.uniform(0, 1.5))
            if self.blocked_reason:
                pending = []
                break
            pending = retry

        if pending:
            names = "、".join(f"{q}@{SOURCES[s]['name']}" for q, s in pending[:5])
            self._log(
                f"{len(pending)} 个检索请求重试后仍失败：{names}",
                "warn",
            )

        seen: dict[tuple[str, str], Question] = {}
        for q in all_qs:
            seen.setdefault((q.source, q.qid or q.url), q)
        unique = list(seen.values())
        self._log(
            f"去重完成：原始 {len(all_qs)} 条 → 唯一 {len(unique)} 条"
            f"（剔除 {len(all_qs) - len(unique)} 条）",
            "success",
        )
        return unique

    # ------------------------------------------------------------------
    async def enrich(self, qs: List[Question], concurrency: int = 3, *, first_post_only: bool = False,
                     on_batch=None) -> List[Question]:
        """摘要为空的问题补抓详情页正文"""
        targets = [q for q in qs if not q.asked_at or not q.snippet or len(q.title) < 4
                   or (q.source == "zhidao" and q.answer_count is None)]
        if not targets:
            self._log("已有原帖信息，无需补详情", "debug")
            return qs

        self._log(f"需要补详情 {len(targets)}/{len(qs)} 条", "info")
        sem = asyncio.Semaphore(1 if self.handoff else concurrency)
        done = {"n": 0, "fail": 0}

        async def one(q: Question):
            async with sem:
                if self.blocked_reason:
                    return
                page = await self._context.new_page()
                try:
                    response = await page.goto(q.url, wait_until="domcontentloaded")
                    stage = f"{SOURCES[q.source]['name']}详情页"
                    if await self._check_restriction(page, response, stage, q.url):
                        return
                    data = await page.evaluate(DETAIL_JS, q.source)
                    if asked_at := _normalize_question_time(str(data.get("asked_at") or "")):
                        q.asked_at = asked_at
                    if str(data.get("answer_count", "")).isdecimal():
                        q.answer_count = int(data["answer_count"])
                    t = (data.get("title") or "").strip()
                    if len(t) >= 4:
                        q.title = t
                    body = (data.get("body") or "").strip() or (data.get("meta") or "").strip()
                    if first_post_only:
                        q.snippet = " ".join((data.get("firstPost") or "").split())[:1000]
                    elif body and not q.snippet:
                        q.snippet = " ".join(body.split())[:400]
                except Exception as e:
                    done["fail"] += 1
                    self._log(f"  详情失败 {q.qid or q.url[:40]} — {type(e).__name__}", "warn")
                finally:
                    await page.close()
                    done["n"] += 1
                    if done["n"] % 10 == 0 or done["n"] == len(targets):
                        self._log(f"  详情进度 {done['n']}/{len(targets)}", "debug")

                if on_batch:
                    on_batch([q])

        await asyncio.gather(*[one(q) for q in targets])
        dated = sum(1 for q in targets if q.asked_at)
        self._log(f"详情完成：{dated}/{len(targets)} 条取得提问时间，失败 {done['fail']} 条", "info")
        return qs


async def collect_questions(
    queries: List[str],
    max_per_query: int = 20,
    interval: float = 3.0,
    progress_cb=None,
    log_cb=None,
    headless: bool = True,
    browser_dir: str = "playwright-browsers",
    profile_dir: str = "data/browser_profile",
    sources: Optional[List[str]] = None,
    on_blocked=None,
    handoff=None,
    first_post_only: bool = False,
    on_batch=None,
) -> List[Question]:
    """一次性采集入口：开浏览器 → 检索 → 补详情 → 关浏览器"""
    async with Crawler(
        headless=headless,
        browser_dir=browser_dir,
        profile_dir=profile_dir,
        log_cb=log_cb,
        handoff=handoff,
    ) as c:
        def publish_ready(batch):
            ready = [q for q in batch if q.snippet and len(q.title) >= 4]
            if ready:
                on_batch(ready)

        qs = await c.search(queries, max_per_query, interval, progress_cb, sources,
                            publish_ready if on_batch and not first_post_only else None)
        if first_post_only:
            qs = [question for question in qs if question.source == "tieba" and question.qid.isascii()
                  and question.qid.isdecimal()]
            for question in qs:
                question.url = f"https://tieba.baidu.com/p/{question.qid}"
                question.snippet = ""
        if qs and not c.blocked_reason:
            await c.enrich(qs, first_post_only=first_post_only, on_batch=on_batch)
        if c.blocked_reason and on_blocked:
            on_blocked(c.blocked_reason)
        return qs
