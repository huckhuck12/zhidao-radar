"""Persist resource requests and their progress across browser sessions."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

QUEUE_PATH = Path("data/work_queue.sqlite3")


@contextmanager
def _database():
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(QUEUE_PATH)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                url TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                snippet TEXT NOT NULL,
                source TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'quark',
                candidate TEXT NOT NULL DEFAULT '',
                share_url TEXT NOT NULL DEFAULT '',
                answered INTEGER NOT NULL DEFAULT 0,
                asked_at TEXT NOT NULL DEFAULT '',
                answer_count INTEGER
            )
        """)
        columns = {column["name"] for column in db.execute("PRAGMA table_info(requests)")}
        for name, definition in (("asked_at", "TEXT NOT NULL DEFAULT ''"), ("answer_count", "INTEGER")):
            if name not in columns:
                try:
                    db.execute(f"ALTER TABLE requests ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    if name not in {column["name"] for column in db.execute("PRAGMA table_info(requests)")}:
                        raise
        db.execute("""
            CREATE TABLE IF NOT EXISTS candidate_codes (
                url TEXT PRIMARY KEY REFERENCES requests(url),
                password TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS drive_accounts (
                provider TEXT PRIMARY KEY,
                account TEXT NOT NULL
            )
        """)
        yield db


def record_requests(questions):
    with _database() as db:
        db.executemany("""
            INSERT INTO requests (url, title, snippet, source, asked_at, answer_count) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                title = excluded.title,
                snippet = excluded.snippet,
                asked_at = COALESCE(NULLIF(excluded.asked_at, ''), requests.asked_at),
                answer_count = COALESCE(excluded.answer_count, requests.answer_count)
        """, ((q.url, q.title, q.snippet, q.source, q.asked_at, q.answer_count) for q in questions))


def list_requests():
    with _database() as db:
        return db.execute("""
            SELECT requests.*, COALESCE(candidate_codes.password, '') AS candidate_password
            FROM requests LEFT JOIN candidate_codes USING (url)
            ORDER BY CASE WHEN answered = 1 THEN 3 WHEN requests.answer_count = 0 THEN 0
                          WHEN requests.answer_count IS NULL THEN 1 ELSE 2 END,
                     requests.asked_at DESC, requests.rowid DESC
        """).fetchall()


def answer_status(answer_count):
    if answer_count is None:
        return "原帖答复未知"
    return "原帖无人回答" if answer_count == 0 else f"原帖已有 {answer_count} 条答复"


def drive_accounts():
    with _database() as db:
        return dict(db.execute("SELECT provider, account FROM drive_accounts").fetchall())


def set_drive_account(provider, account):
    with _database() as db:
        db.execute("""
            INSERT INTO drive_accounts (provider, account) VALUES (?, ?)
            ON CONFLICT(provider) DO UPDATE SET account = excluded.account
        """, (provider, account))


def record_candidate(url, provider, candidate, password=""):
    with _database() as db:
        updated = db.execute("""
            UPDATE requests SET provider = ?, candidate = ?
            WHERE url = ? AND answered = 0
        """, (provider, candidate, url)).rowcount
        if updated:
            db.execute("""
                INSERT INTO candidate_codes (url, password) VALUES (?, ?)
                ON CONFLICT(url) DO UPDATE SET password = excluded.password
            """, (url, password))
        return bool(updated)


def attach_resource(url, provider, share_url):
    with _database() as db:
        db.execute("""
            UPDATE requests SET provider = ?, share_url = ? WHERE url = ? AND answered = 0
        """, (provider, share_url, url))


def record_answer(url, share_url):
    with _database() as db:
        return db.execute("""
            UPDATE requests SET answered = 1 WHERE url = ? AND share_url = ? AND answered = 0
        """, (url, share_url)).rowcount == 1
