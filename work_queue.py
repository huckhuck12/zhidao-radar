"""Persist resource requests and their progress across browser sessions."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

QUEUE_PATH = Path("data/work_queue.sqlite3")
ZHIDAO_QUESTION = re.compile(
    r"https?://zhidao\.baidu\.com/question/(\d+)(?:\.html|/)?(?:[?#].*)?$",
    re.IGNORECASE,
)


def question_key(url):
    match = ZHIDAO_QUESTION.fullmatch(url)
    return f"zhidao:{match[1]}" if match else url


@contextmanager
def _database():
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(QUEUE_PATH)) as db, db:
        db.row_factory = sqlite3.Row
        db.create_function("question_key", 1, question_key, deterministic=True)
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
        db.execute("""
            CREATE TABLE IF NOT EXISTS skipped_questions (question_key TEXT PRIMARY KEY)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS answer_submissions (question_key TEXT PRIMARY KEY)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS review_preparations (
                url TEXT PRIMARY KEY REFERENCES requests(url),
                state TEXT NOT NULL DEFAULT 'queued',
                message TEXT NOT NULL DEFAULT '',
                result TEXT NOT NULL DEFAULT ''
            )
        """)
        yield db


def record_requests(questions, *, prepare=False):
    if prepare:
        questions = list(questions)
    with _database() as db:
        db.executemany("""
            INSERT INTO requests (url, title, snippet, source, asked_at, answer_count) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                title = excluded.title,
                snippet = excluded.snippet,
                asked_at = COALESCE(NULLIF(excluded.asked_at, ''), requests.asked_at),
                answer_count = COALESCE(excluded.answer_count, requests.answer_count)
        """, ((q.url, q.title, q.snippet, q.source, q.asked_at, q.answer_count) for q in questions))
        if prepare:
            db.executemany("""
                INSERT OR IGNORE INTO review_preparations (url)
                SELECT url FROM requests WHERE url = ? AND answered = 0 AND share_url = ''
                AND NOT EXISTS (
                    SELECT 1 FROM skipped_questions WHERE question_key = question_key(requests.url)
                )
            """, ((q.url,) for q in questions))


def list_requests():
    with _database() as db:
        return db.execute("""
            SELECT requests.*, COALESCE(candidate_codes.password, '') AS candidate_password,
                   EXISTS (
                       SELECT 1 FROM skipped_questions
                       WHERE skipped_questions.question_key = question_key(requests.url)
                   ) AS skipped,
                   review_preparations.state AS preparation, review_preparations.message AS preparation_message,
                   review_preparations.result AS prepared_result
            FROM requests LEFT JOIN candidate_codes USING (url)
            LEFT JOIN review_preparations USING (url)
            ORDER BY CASE WHEN answered = 1 THEN 3 WHEN requests.answer_count = 0 THEN 0
                          WHEN requests.answer_count IS NULL THEN 1 ELSE 2 END,
                     requests.asked_at DESC, requests.rowid DESC
        """).fetchall()


def queue_preparation(url):
    with _database() as db:
        db.execute("""
            INSERT INTO review_preparations (url) VALUES (?)
            ON CONFLICT(url) DO UPDATE SET state = 'queued', message = '', result = ''
            WHERE review_preparations.state != 'queued'
        """, (url,))


def finish_preparation(url, message="", result=None):
    with _database() as db:
        db.execute("""
            UPDATE review_preparations SET state = ?, message = ?, result = ?
            WHERE url = ? AND state = 'queued'
        """, ("ready" if result else "failed", message, json.dumps(result) if result else "", url))


def skipped_question_keys():
    with _database() as db:
        return {row["question_key"] for row in db.execute("SELECT question_key FROM skipped_questions")}


def set_question_skipped(url, skipped):
    key = question_key(url)
    with _database() as db:
        if skipped:
            db.execute("INSERT OR IGNORE INTO skipped_questions VALUES (?)", (key,))
        else:
            db.execute("DELETE FROM skipped_questions WHERE question_key = ?", (key,))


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


def record_candidate(url, provider, candidate, password="", *, expected=None):
    current_candidate, current_share, current_password = expected if expected is not None else (None, None, None)
    with _database() as db:
        updated = db.execute("""
            UPDATE requests SET provider = ?, candidate = ?
            WHERE url = ? AND answered = 0
            AND NOT EXISTS (
                SELECT 1 FROM skipped_questions WHERE question_key = question_key(requests.url)
            )
            AND (? IS NULL OR (
                candidate = ? AND share_url = ? AND
                COALESCE((SELECT password FROM candidate_codes WHERE candidate_codes.url = requests.url), '') = ?
            ))
        """, (provider, candidate, url, current_candidate, current_candidate, current_share, current_password)).rowcount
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
            AND NOT EXISTS (
                SELECT 1 FROM skipped_questions WHERE question_key = question_key(requests.url)
            )
        """, (url, share_url)).rowcount == 1


def answer_submission_started(url):
    with _database() as db:
        return db.execute("SELECT 1 FROM answer_submissions WHERE question_key = ?", (question_key(url),)).fetchone() is not None


def reserve_answer_submission(url, share_url):
    with _database() as db:
        return db.execute("""
            INSERT OR IGNORE INTO answer_submissions
            SELECT question_key(url) FROM requests
            WHERE url = ? AND share_url = ? AND answered = 0
            AND NOT EXISTS (
                SELECT 1 FROM skipped_questions WHERE question_key = question_key(requests.url)
            )
        """, (url, share_url)).rowcount == 1


def clear_unconfirmed_submission(url):
    with _database() as db:
        return db.execute("""
            DELETE FROM answer_submissions WHERE question_key = ?
            AND NOT EXISTS (
                SELECT 1 FROM requests WHERE question_key(requests.url) = answer_submissions.question_key
                AND answered = 1
            )
        """, (question_key(url),)).rowcount == 1
