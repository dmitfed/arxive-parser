"""Persistent state for search jobs and successfully saved papers."""

from __future__ import annotations

import json
import fcntl
import logging
import sqlite3
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._instance_lock = (directory / "application.lock").open("a")
        try:
            fcntl.flock(self._instance_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._instance_lock.close()
            raise RuntimeError("Приложение уже запущено с этой папкой данных.") from None
        try:
            self._db = sqlite3.connect(directory / "history.sqlite3", check_same_thread=False)
        except Exception:
            self._instance_lock.close()
            raise
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                    message TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
                    total INTEGER, error TEXT, result TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS searches (
                    id TEXT PRIMARY KEY, result TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS downloads (
                    directory TEXT NOT NULL, arxiv_id TEXT NOT NULL,
                    version TEXT, path TEXT NOT NULL, sha256 TEXT, downloaded_at TEXT NOT NULL,
                    PRIMARY KEY(directory, arxiv_id)
                );
                CREATE TABLE IF NOT EXISTS pending_downloads (
                    directory TEXT NOT NULL, arxiv_id TEXT NOT NULL,
                    version TEXT, path TEXT NOT NULL, sha256 TEXT NOT NULL,
                    PRIMARY KEY(directory, arxiv_id)
                );
                CREATE TABLE IF NOT EXISTS temporary_files (
                    path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL
                );
                """
            )
            # Preserve history from early versions that did not record a hash.
            columns = {row["name"] for row in self._db.execute("PRAGMA table_info(downloads)")}
            if "sha256" not in columns:
                self._db.execute("ALTER TABLE downloads ADD COLUMN sha256 TEXT")
            # Jobs cannot survive a process restart. Saved PDFs and completed
            # search results are retained and can be used again.
            self._db.execute(
                "UPDATE jobs SET status='failed', message=?, error=?, updated_at=? "
                "WHERE status IN ('pending', 'running')",
                ("Работа прервана при остановке приложения.",
                 "Повторите поиск или загрузку.", _now()),
            )
        self.cleanup_temporaries()

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            finally:
                self._instance_lock.close()

    def create_job(self, job_id: str, kind: str) -> None:
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO jobs(id,kind,status,message,created_at,updated_at) "
                "VALUES(?,?,'pending',?,?,?)",
                (job_id, kind, "Ожидает запуска.", now, now),
            )

    def update_job(self, job_id: str, **values: Any) -> None:
        allowed = {"status", "message", "done", "total", "error", "result"}
        if not values or not set(values).issubset(allowed):
            raise ValueError("Invalid job update")
        if "result" in values and values["result"] is not None:
            values["result"] = json.dumps(values["result"], ensure_ascii=False)
        values["updated_at"] = _now()
        columns = ", ".join(f"{key}=?" for key in values)
        with self._lock, self._db:
            self._db.execute(f"UPDATE jobs SET {columns} WHERE id=?", (*values.values(), job_id))

    @staticmethod
    def _job(row: sqlite3.Row, include_result: bool = True) -> dict[str, Any]:
        return {
            "id": row["id"], "kind": row["kind"], "status": row["status"],
            "message": row["message"], "progress": {"done": row["done"], "total": row["total"]},
            "error": row["error"],
            "result": json.loads(row["result"]) if include_result and row["result"] else None,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return self._job(row) if row else None

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._job(row, include_result=False) for row in rows]

    def save_search(self, search_id: str, result: dict[str, Any]) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO searches(id,result) VALUES(?,?)", (
                search_id, json.dumps(result, ensure_ascii=False),
            ))

    def get_search(self, search_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT result FROM searches WHERE id=?", (search_id,)).fetchone()
            return json.loads(row["result"]) if row else None

    def get_download(self, directory: Path, arxiv_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT version,path,sha256 FROM downloads WHERE directory=? AND arxiv_id=?",
                (str(directory), arxiv_id),
            ).fetchone()
            return dict(row) if row else None

    def track_temporary(self, path: Path, device: int, inode: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO temporary_files(path,device,inode) VALUES(?,?,?)", (str(path), device, inode)
            )

    def untrack_temporary(self, path: Path) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM temporary_files WHERE path=?", (str(path),))

    def cleanup_temporaries(self) -> None:
        """Remove only still-identical temporary files left by this app."""
        with self._lock:
            rows = self._db.execute("SELECT path,device,inode FROM temporary_files").fetchall()
            for row in rows:
                path = Path(row["path"])
                try:
                    info = path.lstat()
                    if (
                        path.name.startswith(".arxiv-") and path.name.endswith(".part")
                        and stat.S_ISREG(info.st_mode)
                        and info.st_dev == row["device"] and info.st_ino == row["inode"]
                    ):
                        path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("Не удалось удалить временный файл %s", path)
                    continue
                self.untrack_temporary(path)

    def get_pending(self, directory: Path, arxiv_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT version,path,sha256 FROM pending_downloads WHERE directory=? AND arxiv_id=?",
                (str(directory), arxiv_id),
            ).fetchone()
            return dict(row) if row else None

    def save_pending(self, directory: Path, arxiv_id: str, version: str | None, path: Path, digest: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO pending_downloads(directory,arxiv_id,version,path,sha256) VALUES(?,?,?,?,?) "
                "ON CONFLICT(directory,arxiv_id) DO UPDATE SET version=excluded.version, "
                "path=excluded.path,sha256=excluded.sha256",
                (str(directory), arxiv_id, version, str(path), digest),
            )

    def clear_pending(self, directory: Path, arxiv_id: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "DELETE FROM pending_downloads WHERE directory=? AND arxiv_id=?", (str(directory), arxiv_id)
            )

    def complete_pending(self, directory: Path, arxiv_id: str) -> None:
        """Atomically record a published file and clear its recovery record."""
        with self._lock, self._db:
            pending = self._db.execute(
                "SELECT version,path,sha256 FROM pending_downloads WHERE directory=? AND arxiv_id=?",
                (str(directory), arxiv_id),
            ).fetchone()
            if pending is None:
                raise RuntimeError("Не найдена запись для завершения загрузки.")
            self._db.execute(
                "INSERT INTO downloads(directory,arxiv_id,version,path,sha256,downloaded_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(directory,arxiv_id) DO UPDATE SET version=excluded.version, "
                "path=excluded.path,sha256=excluded.sha256,downloaded_at=excluded.downloaded_at",
                (str(directory), arxiv_id, pending["version"], pending["path"], pending["sha256"], _now()),
            )
            self._db.execute(
                "DELETE FROM pending_downloads WHERE directory=? AND arxiv_id=?", (str(directory), arxiv_id)
            )
