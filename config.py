"""
持久化设置 —— Cookie / 搜索词 / 节流参数
全部读写 data/settings.json，这样面板上填的东西不会丢
"""

import json
from tempfile import NamedTemporaryFile
from pathlib import Path

SETTINGS_PATH = Path("data/settings.json")
COLLECTION_SETTINGS_PATH = Path("data/collection_settings.json")
COLLECTION_SETTINGS = ("sources", "search_queries", "max_questions_per_query", "request_interval")

DEFAULT_SETTINGS = {
    "baidu_cookie": "",
    "sources": ["zhidao"],                # zhidao / tieba
    "search_queries": [
        "求资源 百度云",
        "求分享 网盘",
        "谁有 下载",
        "跪求 链接",
        "求下载 资源",
    ],
    "max_questions_per_query": 15,       # int
    "request_interval": 8.0,             # float，低于 5s 很容易触发百度安全验证
    "answer_interval": 15.0,             # float
    "max_answers_per_question": 3,       # int
    "playwright_headless": True,
    "playwright_browser_path": "playwright-browsers",
}


def load() -> dict:
    if SETTINGS_PATH.exists():
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            # 补齐新增字段
            for k, v in DEFAULT_SETTINGS.items():
                data.setdefault(k, v)
            return data
        except Exception:
            pass
    save(DEFAULT_SETTINGS)
    return dict(DEFAULT_SETTINGS)


def save(s: dict):
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(
        json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_collection():
    settings = load()
    if COLLECTION_SETTINGS_PATH.exists():
        settings.update(json.loads(COLLECTION_SETTINGS_PATH.read_text(encoding="utf-8")))
    return {key: settings[key] for key in COLLECTION_SETTINGS}


def save_collection(settings):
    COLLECTION_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=COLLECTION_SETTINGS_PATH.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(settings, file, ensure_ascii=False, indent=2)
            file.close()
            temporary.replace(COLLECTION_SETTINGS_PATH)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


def reset():
    save(DEFAULT_SETTINGS)
