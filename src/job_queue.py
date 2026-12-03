"""
Job Queue — SQLite-backed print job management.

Tracks uploaded files and job assignments to printers.
"""

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)


class JobStatus(Enum):
    QUEUED = "queued"
    UPLOADING = "uploading"
    PRINTING = "printing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobQueue:
    """SQLite-backed print job queue."""

    def __init__(self, db_path: str, upload_dir: str):
        self.db_path = db_path
        self.upload_dir = upload_dir
        self._lock = threading.Lock()

        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        os.makedirs(upload_dir, exist_ok=True)

        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self):
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                printer_name TEXT,
                priority INTEGER NOT NULL DEFAULT 0,
                copies_total INTEGER NOT NULL DEFAULT 1,
                copies_done INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                notes TEXT,
                submitted_by TEXT NOT NULL DEFAULT '',
                print_time_seconds INTEGER
            );

            CREATE TABLE IF NOT EXISTS printer_gate_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                printer_name TEXT NOT NULL,
                gate INTEGER NOT NULL,
                material TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '',
                spool_id INTEGER NOT NULL DEFAULT -1,
                updated_at TEXT NOT NULL,
                UNIQUE(printer_name, gate)
            );

            CREATE TABLE IF NOT EXISTS printer_ams_tray_configs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                printer_name TEXT NOT NULL,
                tray_id INTEGER NOT NULL,
                spool_id INTEGER NOT NULL DEFAULT -1,
                updated_at TEXT NOT NULL,
                UNIQUE(printer_name, tray_id)
            );

            CREATE TABLE IF NOT EXISTS printer_plate_state (
                printer_name TEXT PRIMARY KEY,
                needs_clear INTEGER NOT NULL DEFAULT 0,
                finished_status TEXT NOT NULL DEFAULT '',
                finished_at TEXT,
                cleared_by TEXT NOT NULL DEFAULT '',
                cleared_at TEXT
            );
        """)
        conn.commit()
        conn.close()

        # Migration: add submitted_by column if missing
        conn = self._get_conn()
        try:
            conn.execute("SELECT submitted_by FROM jobs LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE jobs ADD COLUMN submitted_by TEXT NOT NULL DEFAULT ''")
            conn.commit()
            logger.info("Migrated jobs table: added submitted_by column")
        try:
            conn.execute("SELECT print_time_seconds FROM jobs LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE jobs ADD COLUMN print_time_seconds INTEGER")
            conn.commit()
            logger.info("Migrated jobs table: added print_time_seconds column")
        conn.close()
        self._backfill_print_time_estimates()

    def _backfill_print_time_estimates(self):
        """Populate missing estimates for existing jobs from slicer metadata."""
        try:
            from .file_library import parse_gcode_metadata
        except Exception:
            return

        conn = self._get_conn()
        rows = conn.execute(
            """SELECT id, file_path FROM jobs
               WHERE print_time_seconds IS NULL OR print_time_seconds = 0"""
        ).fetchall()
        updated = 0
        try:
            for row in rows:
                file_path = row["file_path"]
                if not file_path or not os.path.exists(file_path):
                    continue
                meta = parse_gcode_metadata(file_path)
                estimate = meta.get("print_time_seconds")
                if estimate:
                    conn.execute(
                        "UPDATE jobs SET print_time_seconds = ? WHERE id = ?",
                        (estimate, row["id"]),
                    )
                    updated += 1
            if updated:
                conn.commit()
                logger.info(f"Backfilled print time estimates for {updated} job(s)")
        finally:
            conn.close()

    def add_job(self, filename: str, original_name: str, file_path: str,
                copies: int = 1, priority: int = 0, notes: str = "",
                submitted_by: str = "", printer_name: str = "",
                print_time_seconds: Optional[int] = None) -> int:
        """Add a new job to the queue. Returns the job ID."""
        with self._lock:
            conn = self._get_conn()
            cursor = conn.execute(
                """INSERT INTO jobs (filename, original_name, file_path, copies_total,
                   priority, notes, created_at, submitted_by, printer_name, print_time_seconds)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (filename, original_name, file_path, copies, priority, notes,
                 datetime.now(timezone.utc).isoformat(), submitted_by,
                 printer_name or None, print_time_seconds),
            )
            job_id = cursor.lastrowid
            conn.commit()
            conn.close()
            logger.info(f"Job #{job_id} added: {original_name} x{copies}")
            return job_id

    def get_job(self, job_id: int) -> Optional[dict]:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.close()
        return dict(row) if row else None

    def get_queued_jobs(self) -> list:
        """Get all queued jobs ordered by priority (desc) then created_at (asc)."""
        conn = self._get_conn()
        rows = conn.execute(
            """SELECT * FROM jobs WHERE status = 'queued'
               ORDER BY priority DESC, created_at ASC"""
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_active_jobs(self) -> list:
        """Get all jobs currently printing or uploading."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('printing', 'uploading')"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def fail_orphaned_jobs(self, printer_names) -> list:
        """Close active records whose printer was removed from configuration.

        Use configured names, including offline printers. Losing a connection
        must never be treated as removing a printer or finishing a print.
        """
        names = tuple(printer_names)
        missing = (
            "COALESCE(printer_name, '') NOT IN ("
            + ",".join("?" for _ in names) + ")"
            if names else "1"
        )
        reason = "Tracking ended: assigned printer is no longer configured."
        with self._lock:
            conn = self._get_conn()
            try:
                rows = conn.execute(
                    "SELECT id, printer_name FROM jobs "
                    "WHERE status IN ('uploading', 'printing') AND " + missing,
                    names,
                ).fetchall()
                conn.execute(
                    "UPDATE jobs SET status = 'failed', completed_at = ?, "
                    "notes = CASE WHEN COALESCE(notes, '') = '' THEN ? "
                    "ELSE notes || char(10) || ? END "
                    "WHERE status IN ('uploading', 'printing') AND " + missing,
                    (datetime.now(timezone.utc).isoformat(), reason, reason, *names),
                )
                conn.commit()
            finally:
                conn.close()
        for row in rows:
            logger.warning(
                "Job #%s tracking failed: printer %r is no longer configured",
                row["id"], row["printer_name"],
            )
        return [row["id"] for row in rows]

    def get_all_jobs(self, limit: int = 100) -> list:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def assign_job(self, job_id: int, printer_name: str) -> bool:
        """Assign a queued job to a printer."""
        with self._lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            result = conn.execute(
                """UPDATE jobs SET status = 'uploading', printer_name = ?, started_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (printer_name, now, job_id),
            )
            conn.commit()
            updated = result.rowcount > 0
            conn.close()
            if updated:
                logger.info(f"Job #{job_id} assigned to {printer_name}")
            return updated

    def mark_printing(self, job_id: int) -> bool:
        with self._lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            result = conn.execute(
                "UPDATE jobs SET status = 'printing', started_at = ? WHERE id = ? AND status = 'uploading'",
                (now, job_id),
            )
            conn.commit()
            conn.close()
            return result.rowcount > 0

    def mark_completed(self, job_id: int) -> bool:
        with self._lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            job = self.get_job(job_id)
            if not job:
                conn.close()
                return False

            new_copies_done = job["copies_done"] + 1

            if new_copies_done >= job["copies_total"]:
                # All copies done
                conn.execute(
                    """UPDATE jobs SET status = 'completed', copies_done = ?,
                       completed_at = ? WHERE id = ?""",
                    (new_copies_done, now, job_id),
                )
            else:
                # More copies needed — re-queue
                conn.execute(
                    """UPDATE jobs SET status = 'queued', copies_done = ?,
                       printer_name = NULL WHERE id = ?""",
                    (new_copies_done, job_id),
                )
            conn.commit()
            conn.close()
            logger.info(f"Job #{job_id} copy {new_copies_done}/{job['copies_total']} completed")
            return True

    def mark_failed(self, job_id: int) -> bool:
        with self._lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE jobs SET status = 'failed', completed_at = ? WHERE id = ?",
                (now, job_id),
            )
            conn.commit()
            conn.close()
            logger.info(f"Job #{job_id} failed")
            return True

    def cancel_job(self, job_id: int) -> bool:
        with self._lock:
            conn = self._get_conn()
            now = datetime.now(timezone.utc).isoformat()
            result = conn.execute(
                """UPDATE jobs SET status = 'cancelled', completed_at = ?
                   WHERE id = ? AND status IN ('queued', 'uploading', 'printing')""",
                (now, job_id),
            )
            conn.commit()
            conn.close()
            return result.rowcount > 0

    def cancel_stopped_job(self, job_id: int, copies_done=None) -> bool:
        """Finalize an operator cancellation after a verified hardware stop.

        The telemetry callback may already have classified the stop as FINISH
        or FAILED. Only explicit stop callers use this method.
        """
        with self._lock:
            conn = self._get_conn()
            result = conn.execute(
                "UPDATE jobs SET status = 'cancelled', completed_at = ?, copies_done = COALESCE(?, copies_done) WHERE id = ? AND status IN ('printing', 'completed', 'failed', 'cancelled', 'queued')",
                (datetime.now(timezone.utc).isoformat(), copies_done, job_id),
            )
            conn.commit()
            conn.close()
            return result.rowcount > 0

    def requeue_job(self, job_id: int) -> bool:
        """Re-queue a failed or cancelled job."""
        with self._lock:
            conn = self._get_conn()
            result = conn.execute(
                """UPDATE jobs SET status = 'queued', printer_name = NULL,
                   started_at = NULL, completed_at = NULL
                   WHERE id = ? AND status IN ('failed', 'cancelled', 'completed')""",
                (job_id,),
            )
            conn.commit()
            conn.close()
            return result.rowcount > 0

    def reprint_job(self, job_id: int) -> Optional[int]:
        """Create a new queued job from an existing one (any status). Returns new job ID."""
        job = self.get_job(job_id)
        if not job:
            return None
        return self.add_job(
            filename=job["filename"],
            original_name=job["original_name"],
            file_path=job["file_path"],
            copies=1,
            priority=job["priority"],
            notes=f"Reprint of job #{job_id}",
            submitted_by=job.get("submitted_by", ""),
            printer_name=job.get("printer_name", ""),
            print_time_seconds=job.get("print_time_seconds"),
        )

    def clone_job_for_printer(self, job_id: int) -> Optional[int]:
        """Clone a queued job so it can be assigned to another printer. Returns new job ID."""
        job = self.get_job(job_id)
        if not job:
            return None
        return self.add_job(
            filename=job["filename"],
            original_name=job["original_name"],
            file_path=job["file_path"],
            copies=1,
            priority=job["priority"],
            notes=job.get("notes", ""),
            submitted_by=job.get("submitted_by", ""),
            printer_name=job.get("printer_name", ""),
            print_time_seconds=job.get("print_time_seconds"),
        )

    def delete_job(self, job_id: int) -> bool:
        """Delete a job and its file."""
        with self._lock:
            conn = self._get_conn()
            job = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone() or {})
            if not job:
                conn.close()
                return False

            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            conn.commit()

            # Keep the file while the library or another live job still uses it.
            # Reprints, per-printer copies and repeat OrcaSlicer uploads of the
            # same model all share one file on disk.
            file_path = job.get("file_path", "")
            still_used = False
            if file_path:
                still_used = conn.execute(
                    """SELECT 1 FROM jobs
                       WHERE file_path = ? AND status IN ('queued', 'uploading', 'printing')
                       LIMIT 1""",
                    (file_path,),
                ).fetchone() is not None
                if not still_used:
                    try:
                        still_used = conn.execute(
                            "SELECT 1 FROM files WHERE file_path = ? LIMIT 1", (file_path,)
                        ).fetchone() is not None
                    except Exception:
                        pass  # files table may not exist yet

            conn.close()

            if file_path and not still_used and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass
            return True

    def clear_expired_jobs(self, days: int, now: Optional[datetime] = None) -> int:
        """Remove old waiting/history records, preserving active jobs and files."""
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 3650:
            raise ValueError("Auto-clear must be a whole number between 0 and 3650 days.")
        if days == 0:
            return 0
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                expired = """SELECT id FROM jobs
                    WHERE status IN ('queued', 'completed', 'failed', 'cancelled')
                      AND julianday(CASE WHEN status = 'queued' THEN created_at
                          ELSE COALESCE(NULLIF(completed_at, ''), created_at) END)
                          < julianday(?)"""
                # Older installations retain a child history table with a
                # restrictive foreign key. Remove only expired jobs' history
                # in the same transaction before removing their queue records.
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_history'"
                ).fetchone():
                    conn.execute(
                        "DELETE FROM job_history WHERE job_id IN (" + expired + ")", (cutoff,)
                    )
                result = conn.execute(
                    "DELETE FROM jobs WHERE id IN (" + expired + ")",
                    (cutoff,),
                )
                conn.commit()
                removed = result.rowcount
            finally:
                conn.close()
        if removed:
            logger.info("Auto-cleared %s jobs older than %s days", removed, days)
        return removed

    def get_stats(self) -> dict:
        conn = self._get_conn()
        row = conn.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) as queued,
                SUM(CASE WHEN status='printing' THEN 1 ELSE 0 END) as printing,
                SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) as completed,
                SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed,
                SUM(CASE WHEN status='cancelled' THEN 1 ELSE 0 END) as cancelled
            FROM jobs
        """).fetchone()
        conn.close()
        return dict(row)

    # ── Printer Gate Configs (MMU / Happy Hare) ───────────

    def save_gate_config(self, printer_name: str, gate: int,
                         material: str = '', color: str = '',
                         spool_id: int = -1) -> None:
        """Persist an MMU gate's filament assignment (material, color, spool_id)."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """INSERT INTO printer_gate_configs
                       (printer_name, gate, material, color, spool_id, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(printer_name, gate)
                   DO UPDATE SET material=excluded.material,
                                 color=excluded.color,
                                 spool_id=excluded.spool_id,
                                 updated_at=excluded.updated_at""",
                (printer_name, gate, material or '', color or '', spool_id, now),
            )
            conn.commit()
            conn.close()

    def get_gate_configs(self, printer_name: str) -> list:
        """Return all persisted gate configs for a printer as a list of dicts."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT gate, material, color, spool_id FROM printer_gate_configs "
            "WHERE printer_name = ? ORDER BY gate",
            (printer_name,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    # ── AMS Tray Configs (BambuLab AMS) ──────────────────

    def save_ams_tray_config(self, printer_name: str, tray_id: int,
                             spool_id: int) -> None:
        """Persist a Spoolman spool assignment for a specific AMS tray."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """INSERT INTO printer_ams_tray_configs
                       (printer_name, tray_id, spool_id, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(printer_name, tray_id)
                   DO UPDATE SET spool_id=excluded.spool_id,
                                 updated_at=excluded.updated_at""",
                (printer_name, tray_id, spool_id, now),
            )
            conn.commit()
            conn.close()

    def delete_ams_tray_config(self, printer_name: str, tray_id: int) -> None:
        """Remove the spool assignment for a specific AMS tray."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "DELETE FROM printer_ams_tray_configs WHERE printer_name=? AND tray_id=?",
                (printer_name, tray_id),
            )
            conn.commit()
            conn.close()

    def get_ams_tray_configs(self, printer_name: str) -> dict:
        """Return {tray_id: spool_id} for all assigned trays on a printer."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT tray_id, spool_id FROM printer_ams_tray_configs "
            "WHERE printer_name = ?",
            (printer_name,),
        ).fetchall()
        conn.close()
        return {r["tray_id"]: r["spool_id"] for r in rows}

    # ── Build plate state ─────────────────────────────────

    def save_plate_state(self, printer_name: str, state: dict) -> None:
        """Persist whether a printer's build plate still needs clearing."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """INSERT INTO printer_plate_state
                       (printer_name, needs_clear, finished_status, finished_at,
                        cleared_by, cleared_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(printer_name)
                   DO UPDATE SET needs_clear=excluded.needs_clear,
                                 finished_status=excluded.finished_status,
                                 finished_at=excluded.finished_at,
                                 cleared_by=excluded.cleared_by,
                                 cleared_at=excluded.cleared_at""",
                (
                    printer_name,
                    1 if state.get("needs_clear") else 0,
                    state.get("finished_status") or "",
                    state.get("finished_at"),
                    state.get("cleared_by") or "",
                    state.get("cleared_at"),
                ),
            )
            conn.commit()
            conn.close()

    def get_plate_states(self) -> dict:
        """Return {printer_name: plate state dict} for every recorded printer."""
        conn = self._get_conn()
        rows = conn.execute("SELECT * FROM printer_plate_state").fetchall()
        conn.close()
        return {
            r["printer_name"]: {
                "needs_clear": bool(r["needs_clear"]),
                "finished_status": r["finished_status"],
                "finished_at": r["finished_at"],
                "cleared_by": r["cleared_by"],
                "cleared_at": r["cleared_at"],
            }
            for r in rows
        }
