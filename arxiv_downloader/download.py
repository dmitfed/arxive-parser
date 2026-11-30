"""Download PDFs safely and keep a CSV report of each run."""

from __future__ import annotations

import csv
import errno
import hashlib
import logging
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from .arxiv_client import ArxivClient, ArxivError
from .storage import Store

logger = logging.getLogger(__name__)


class DownloadCancelled(Exception):
    def __init__(self, result: dict[str, Any]):
        self.result = result


class DownloadAborted(Exception):
    def __init__(self, message: str, result: dict[str, Any]):
        super().__init__(message)
        self.result = result


def _clean(value: str, fallback: str) -> str:
    chars = []
    for char in unicodedata.normalize("NFC", value or ""):
        if char in "/\\" or unicodedata.category(char).startswith("C"):
            chars.append(" ")
        else:
            chars.append(char)
    result = re.sub(r"\s+", " ", "".join(chars)).strip(" .")
    return result or fallback


def _truncate_bytes(value: str, budget: int) -> str:
    return value.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore").rstrip(" .")


def paper_filename(paper: dict[str, Any], max_bytes: int = 240) -> str:
    """Construct a bounded filename, preserving the arXiv ID and extension."""
    published = str(paper.get("published") or "")
    try:
        published_date = datetime.fromisoformat(published.replace("Z", "+00:00"))
        year = str(published_date.astimezone(timezone.utc).year) if published_date.tzinfo else "unknown"
    except ValueError:
        year = "unknown"
    authors = paper.get("authors") or []
    author = _clean(str(authors[0]) if authors else "", "Unknown")
    title = _clean(str(paper.get("title") or ""), "Untitled")
    paper_id = _clean(str(paper.get("arxiv_id") or ""), "unknown").replace(" ", "_")
    # Leave space for a collision suffix if another unrelated file exists.
    suffix = f" — {paper_id}.pdf"
    prefix = f"{year} — {_truncate_bytes(author, 70)} — "
    remaining = max_bytes - len((prefix + suffix).encode("utf-8")) - 12
    if remaining < 1:
        raise ValueError("Идентификатор статьи слишком длинный для имени файла.")
    return prefix + (_truncate_bytes(title, remaining) or "_") + suffix


def _valid_existing_pdf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 10:
            return False
        with path.open("rb") as file:
            return file.read(5) == b"%PDF-"
    except OSError:
        return False


def _matches_record(directory: Path, record: dict[str, Any]) -> bool:
    """Trust only our own directory, a regular file and its recorded content."""
    path = Path(record["path"])
    digest = record.get("sha256")
    if not digest or path.parent != directory or path.is_symlink() or not _valid_existing_pdf(path):
        return False
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(128 * 1024), b""):
                hasher.update(chunk)
    except OSError:
        return False
    return hasher.hexdigest() == digest


def _safe_csv_row(row: dict[str, str]) -> dict[str, str]:
    """Keep untrusted metadata from becoming formulas in spreadsheet apps."""
    safe = {}
    for key, value in row.items():
        stripped = value.lstrip(" \t\r\n")
        safe[key] = "'" + value if stripped.startswith(("=", "+", "-", "@")) else value
    return safe


def _publish_without_overwrite(source: Path, destination: Path) -> None:
    """Publish atomically, including on Linux filesystems without hard links."""
    try:
        os.link(source, destination)
        return
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES, errno.EMLINK, errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        link_error = exc

    # Linux renameat2 with RENAME_NOREPLACE is an atomic fallback on
    # filesystems such as removable media which cannot create hard links.
    import ctypes

    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise link_error
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _save_one(
    client: ArxivClient, paper: dict[str, Any], directory: Path,
    cancelled: Callable[[], bool], store: Store,
) -> Path:
    filename = paper_filename(paper)
    fd, temporary_name = tempfile.mkstemp(prefix=".arxiv-", suffix=".part", dir=directory)
    temporary = Path(temporary_name)
    try:
        info = os.fstat(fd)
        store.track_temporary(temporary, info.st_dev, info.st_ino)
    except Exception:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    try:
        with os.fdopen(fd, "wb") as output:
            # The client's context manager validates redirects and keeps the
            # shared connection/rate lock held until the response is closed.
            with client.open_url(paper["pdf_url"], timeout=60) as response:
                length_header = response.headers.get("Content-Length")
                expected = int(length_header) if length_header and length_header.isdigit() else None
                total = 0
                first = b""
                tail = b""
                hasher = hashlib.sha256()
                while True:
                    if cancelled():
                        raise InterruptedError("Загрузка остановлена пользователем.")
                    chunk = response.read(128 * 1024)
                    if not chunk:
                        break
                    if len(first) < 5:
                        first = (first + chunk)[:5]
                    tail = (tail + chunk)[-4096:]
                    output.write(chunk)
                    hasher.update(chunk)
                    total += len(chunk)
                if expected is not None and total != expected:
                    raise ValueError("Файл загружен не полностью.")
                if first != b"%PDF-" or b"%%EOF" not in tail:
                    raise ValueError("Сервер вернул неполный файл или файл в формате, отличном от PDF.")
                output.flush()
                os.fsync(output.fileno())
        if cancelled():
            raise InterruptedError("Загрузка остановлена пользователем.")

        # Publish the complete file in a single operation without replacing a
        # pre-existing file or symlink.
        candidate = directory / filename
        stem, extension = os.path.splitext(filename)
        for attempt in range(1, 10001):
            if attempt > 1:
                candidate = directory / f"{stem} ({attempt}){extension}"
            # Persist the expected content before publishing. If the process
            # dies immediately after linking, the next run can verify and
            # recover the file without mistaking an unrelated file for ours.
            store.save_pending(directory, paper["arxiv_id"], paper.get("version"), candidate, hasher.hexdigest())
            try:
                _publish_without_overwrite(temporary, candidate)
            except FileExistsError:
                store.clear_pending(directory, paper["arxiv_id"])
                continue
            store.complete_pending(directory, paper["arxiv_id"])
            return candidate
        raise OSError("Не удалось подобрать свободное имя файла.")
    finally:
        try:
            try:
                current = temporary.lstat()
            except FileNotFoundError:
                current = None
            if current and stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                temporary.unlink()
            store.untrack_temporary(temporary)
        except (OSError, sqlite3.Error):
            logger.warning("Не удалось удалить временный файл %s", temporary, exc_info=True)


def download_papers(
    client: ArxivClient, store: Store, papers: list[dict[str, Any]], output_dir: str,
    progress: Callable[[int, int], None], cancelled: Callable[[], bool],
) -> dict[str, Any]:
    directory = Path(output_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if not directory.is_dir():
        raise NotADirectoryError(f"Это не папка: {directory}")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    report_path = directory / f"arxiv-report-{timestamp}-{uuid4().hex[:8]}.csv"
    result: dict[str, Any] = {
        "downloaded": 0, "skipped": 0, "failed": 0, "failures": [],
        "new_versions": [], "report_path": str(report_path),
    }
    fields = ["arxiv_id", "version", "title", "authors", "published", "updated", "url", "status", "file", "error"]
    with report_path.open("x", encoding="utf-8-sig", newline="") as report:
        writer = csv.DictWriter(report, fieldnames=fields)
        writer.writeheader()
        report.flush()
        progress(0, len(papers))
        for index, paper in enumerate(papers):
            if cancelled():
                raise DownloadCancelled(result)
            paper_id = str(paper["arxiv_id"])
            row = {
                "arxiv_id": paper_id, "version": paper.get("version") or "",
                "title": paper.get("title") or "", "authors": "; ".join(paper.get("authors") or []),
                "published": paper.get("published") or "", "updated": paper.get("updated") or "",
                "url": paper.get("abs_url") or "", "status": "", "file": "", "error": "",
            }
            stop_message = None
            try:
                pending = store.get_pending(directory, paper_id)
                if pending:
                    if _matches_record(directory, pending):
                        store.complete_pending(directory, paper_id)
                    else:
                        # Leave any unrelated file untouched; only the record
                        # is discarded if publication never completed.
                        store.clear_pending(directory, paper_id)
                existing = store.get_download(directory, paper_id)
                existing_path = Path(existing["path"]) if existing else None
                if existing_path and _matches_record(directory, existing):
                    result["skipped"] += 1
                    row.update(status="skipped", file=str(existing_path))
                    if existing.get("version") != paper.get("version"):
                        result["new_versions"].append({
                            "arxiv_id": paper_id, "saved": existing.get("version"),
                            "available": paper.get("version"),
                        })
                        row["error"] = "В arXiv доступна другая версия статьи."
                else:
                    # An untracked PDF with the same name may be unrelated.
                    # _save_one allocates a free name and never overwrites it.
                    path = _save_one(client, paper, directory, cancelled, store)
                    result["downloaded"] += 1
                    row.update(status="downloaded", file=str(path))
            except InterruptedError:
                raise DownloadCancelled(result) from None
            except Exception as exc:
                result["failed"] += 1
                description = str(exc) or "Неизвестная ошибка"
                result["failures"].append({"arxiv_id": paper_id, "error": description})
                row.update(status="failed", error=description)
                if isinstance(exc, ArxivError) and getattr(exc, "status_code", None) in (403, 429):
                    stop_message = "arXiv ограничил доступ. Загрузка остановлена; повторите её позже."
                elif isinstance(exc, sqlite3.Error):
                    stop_message = "Не удалось сохранить историю загрузок."
                elif isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EROFS, errno.EACCES):
                    stop_message = "Невозможно сохранить файлы в выбранную папку."
            writer.writerow(_safe_csv_row(row))
            report.flush()
            progress(index + 1, len(papers))
            if stop_message:
                raise DownloadAborted(stop_message, result)
    return result
