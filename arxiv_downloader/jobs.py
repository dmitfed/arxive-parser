"""Run one arXiv task at a time and persist its visible state."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from .arxiv_client import ArxivCancelled, ArxivClient, SearchConfig
from .download import DownloadAborted, DownloadCancelled, download_papers
from .storage import Store

logger = logging.getLogger(__name__)


class JobManager:
    def __init__(self, state_dir: Path, client: ArxivClient | None = None):
        self.store = Store(state_dir)
        self.client = client or ArxivClient()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arxiv")
        self._lock = threading.Lock()
        self._events: dict[str, threading.Event] = {}

    def close(self) -> None:
        with self._lock:
            for event in self._events.values():
                event.set()
        self._executor.shutdown(wait=True, cancel_futures=False)
        self.store.close()

    def _submit(self, kind: str, action: Callable[[str, threading.Event], None]) -> str:
        job_id = uuid4().hex
        event = threading.Event()
        self.store.create_job(job_id, kind)
        with self._lock:
            self._events[job_id] = event
        self._executor.submit(self._run, job_id, event, action)
        return job_id

    def _run(self, job_id: str, event: threading.Event, action: Callable[[str, threading.Event], None]) -> None:
        try:
            if event.is_set():
                self.store.update_job(job_id, status="cancelled", message="Работа остановлена.")
                return
            self.store.update_job(job_id, status="running", message="Выполняется.")
            action(job_id, event)
        except (ArxivCancelled, DownloadCancelled) as exc:
            result = exc.result if isinstance(exc, DownloadCancelled) else None
            self.store.update_job(job_id, status="cancelled", message="Работа остановлена.", result=result)
        except DownloadAborted as exc:
            self.store.update_job(job_id, status="failed", message="Загрузка остановлена.", error=str(exc), result=exc.result)
        except Exception as exc:
            logger.exception("Job %s failed", job_id)
            self.store.update_job(job_id, status="failed", message="Не удалось выполнить задание.", error=str(exc) or type(exc).__name__)
        finally:
            with self._lock:
                self._events.pop(job_id, None)

    def cancel(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        if not job or job["status"] not in ("pending", "running"):
            return False
        with self._lock:
            event = self._events.get(job_id)
            if event is None:
                return False
            event.set()
        self.store.update_job(job_id, message="Останавливаем задание…")
        return True

    def start_search(self, config: SearchConfig) -> str:
        def action(job_id: str, event: threading.Event) -> None:
            def progress(done: int, total: int | None) -> None:
                self.store.update_job(job_id, done=done, total=total, message="Ищем статьи…")

            found = self.client.search(config, progress=progress, cancelled=event.is_set)
            if event.is_set():
                raise ArxivCancelled()
            criteria = asdict(config)
            for key in ("date_from", "date_to"):
                value = criteria[key]
                criteria[key] = value.isoformat() if hasattr(value, "isoformat") else str(value)
            result: dict[str, Any] = {
                "search_id": job_id, "total": found.total, "truncated": found.truncated,
                "warning": found.warning, "papers": [asdict(paper) for paper in found.papers],
                "criteria": criteria,
            }
            self.store.save_search(job_id, result)
            self.store.update_job(
                job_id, status="completed", message="Поиск завершён.",
                done=len(found.papers), total=found.total, result=result,
            )

        return self._submit("search", action)

    def start_download(self, search_id: str, output_dir: str) -> str:
        search = self.store.get_search(search_id)
        if search is None:
            raise KeyError("Результаты поиска не найдены. Выполните поиск заново.")

        def action(job_id: str, event: threading.Event) -> None:
            def progress(done: int, total: int) -> None:
                self.store.update_job(job_id, done=done, total=total, message="Скачиваем статьи…")

            result = download_papers(self.client, self.store, search["papers"], output_dir, progress, event.is_set)
            message = "Загрузка завершена с ошибками." if result["failed"] else "Загрузка завершена."
            self.store.update_job(job_id, status="completed", message=message, result=result)

        return self._submit("download", action)
