from datetime import date
import time

from arxiv_downloader.arxiv_client import SearchConfig, SearchResult
from arxiv_downloader.jobs import JobManager


class EmptySearchClient:
    def search(self, config, progress=None, cancelled=None):
        if progress:
            progress(0, 0)
        return SearchResult(papers=[], total=0, truncated=False, warning=None)


def test_selected_subjects_are_preserved_in_history_across_restart(tmp_path):
    config = SearchConfig(
        keywords=["machine learning"], fields=["title", "abstract"], match="any",
        date_from=date(2024, 1, 1), date_to=date(2024, 12, 31),
        date_type="updated", categories=["cs.LG", "stat.ML"],
    )
    manager = JobManager(tmp_path / "state", client=EmptySearchClient())
    try:
        job_id = manager.start_search(config)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = manager.store.get_job(job_id)
            if job["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.01)
        assert job["status"] == "completed"
        assert job["result"]["criteria"]["categories"] == ["cs.LG", "stat.ML"]
        assert job["result"]["criteria"]["date_from"] == "2024-01-01"
    finally:
        manager.close()

    reopened = JobManager(tmp_path / "state", client=EmptySearchClient())
    try:
        saved = reopened.store.get_job(job_id)
        assert saved["result"]["criteria"]["categories"] == ["cs.LG", "stat.ML"]
        assert saved["result"]["criteria"]["date_to"] == "2024-12-31"
    finally:
        reopened.close()
