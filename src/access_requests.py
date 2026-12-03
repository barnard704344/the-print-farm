"""Persistent student print-access requests, separate from disposable print jobs."""

import sqlite3
from datetime import datetime, timezone


class AccessRequests:
    def __init__(self, db_path):
        self.db_path = db_path
        conn = self._connect()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS student_access_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                requested_at TEXT NOT NULL,
                reviewed_at TEXT,
                reviewed_by TEXT NOT NULL DEFAULT ''
            )""")
            conn.commit()
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def submit(self, username, display_name):
        conn = self._connect()
        try:
            with conn:
                conn.execute("""INSERT INTO student_access_requests
                    (username, display_name, requested_at) VALUES (?, ?, ?)
                    ON CONFLICT(username) DO UPDATE SET
                        display_name=excluded.display_name, status='pending',
                        requested_at=excluded.requested_at, reviewed_at=NULL, reviewed_by=''
                    WHERE student_access_requests.status != 'pending'""",
                    (username, display_name, datetime.now(timezone.utc).isoformat()))
                return dict(conn.execute(
                    'SELECT * FROM student_access_requests WHERE username=? COLLATE NOCASE',
                    (username,),
                ).fetchone())
        finally:
            conn.close()

    def get(self, request_id=None, username=None):
        conn = self._connect()
        try:
            if username is not None:
                row = conn.execute(
                    'SELECT * FROM student_access_requests WHERE username=? COLLATE NOCASE',
                    (username,),
                ).fetchone()
            else:
                row = conn.execute('SELECT * FROM student_access_requests WHERE id=?', (request_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def pending(self):
        conn = self._connect()
        try:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM student_access_requests WHERE status='pending' ORDER BY requested_at, id"
            )]
        finally:
            conn.close()

    def review(self, request_id, status, reviewer):
        if status not in ('approved', 'declined'):
            raise ValueError('Invalid access request decision')
        conn = self._connect()
        try:
            with conn:
                return conn.execute("""UPDATE student_access_requests
                    SET status=?, reviewed_by=?, reviewed_at=? WHERE id=? AND status='pending'""",
                    (status, reviewer, datetime.now(timezone.utc).isoformat(), request_id),
                ).rowcount == 1
        finally:
            conn.close()
