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
                answered INTEGER NOT NULL DEFAULT 0
            )
        """)
        yield db


def record_requests(questions):
    with _database() as db:
        db.executemany("""
            INSERT INTO requests (url, title, snippet, source) VALUES (?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET title = excluded.title, snippet = excluded.snippet
        """, ((q.url, q.title, q.snippet, q.source) for q in questions))


def list_requests():
    with _database() as db:
        return db.execute("SELECT * FROM requests ORDER BY answered, rowid DESC").fetchall()


def record_candidate(url, provider, candidate):
    with _database() as db:
        db.execute("""
            UPDATE requests SET provider = ?, candidate = ?
            WHERE url = ? AND share_url = '' AND answered = 0
        """, (provider, candidate, url))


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
