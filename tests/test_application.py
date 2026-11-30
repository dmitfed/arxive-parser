import csv
from contextlib import asynccontextmanager, contextmanager
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import anyio
import httpx
import pytest

from arxiv_downloader.arxiv_client import ArxivError, Paper, SearchResult
from arxiv_downloader.download import DownloadCancelled, download_papers, paper_filename
from arxiv_downloader.storage import Store
from arxiv_downloader.web import create_app


PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def sample_paper(identifier="2401.00001", title="A useful paper"):
    return Paper(
        arxiv_id=identifier, version="v2", title=title, authors=["Alice Smith"],
        summary="An abstract", published="2024-01-01T12:00:00Z",
        updated="2024-03-01T12:00:00Z", pdf_url=f"https://export.arxiv.org/pdf/{identifier}v2",
        abs_url=f"https://arxiv.org/abs/{identifier}v2",
    )


class Response(BytesIO):
    def __init__(self, body=PDF, length=None):
        super().__init__(body)
        self.headers = {"Content-Length": str(len(body) if length is None else length)}


class FakeClient:
    def __init__(self, papers=None, body=PDF, length=None, error=None):
        self.papers = papers if papers is not None else [sample_paper()]
        self.body, self.length, self.error = body, length, error
        self.download_urls = []
        self.search_configs = []

    def search(self, config, progress=None, cancelled=None):
        self.search_configs.append(config)
        if progress:
            progress(len(self.papers), len(self.papers))
        return SearchResult(self.papers, len(self.papers), False, None)

    @contextmanager
    def open_url(self, url, **kwargs):
        self.download_urls.append(url)
        if self.error:
            raise self.error
        response = Response(self.body, self.length)
        try:
            yield response
        finally:
            response.close()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def browser(app):
    # ASGITransport deliberately does not run lifespan events. Start and stop
    # the application explicitly, as a real ASGI server does.
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            yield client


def search_data(**changes):
    values = {
        "keywords": ["graph neural networks", "quantum"], "fields": ["title", "abstract"],
        "match": "any", "date_from": "2024-01-01", "date_to": "2024-12-31",
        "date_type": "updated", "max_results": None,
    }
    values.update(changes)
    return values


async def wait_for_job(client, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = await client.get(f"/api/jobs/{job_id}")
        assert response.status_code == 200
        job = response.json()
        if job["status"] in {"completed", "failed", "cancelled"}:
            return job
        await anyio.sleep(0.01)
    raise AssertionError("Job did not finish")


@pytest.mark.anyio
async def test_subjects_endpoint_exposes_official_categories_offline(tmp_path):
    async with browser(create_app(tmp_path / "state", FakeClient())) as client:
        response = await client.get("/api/subjects")
        assert response.status_code == 200
        groups = response.json()["groups"]
        assert len(groups) == 8
        subjects = {subject["code"]: subject["name"] for group in groups for subject in group["subjects"]}
        assert len(subjects) == 155
        assert subjects["cs.LG"] == "Machine Learning"
        assert subjects["math.AG"] == "Algebraic Geometry"
        assert subjects["astro-ph.CO"] == "Cosmology and Nongalactic Astrophysics"
        assert subjects["hep-th"] == "High Energy Physics - Theory"
        assert subjects["quant-ph"] == "Quantum Physics"


@pytest.mark.anyio
async def test_search_categories_are_validated_deduplicated_and_saved(tmp_path):
    fake = FakeClient()
    async with browser(create_app(tmp_path / "state", fake)) as client:
        response = await client.post("/api/search", json=search_data(categories=["cs.LG", "hep-th", "cs.LG"]))
        assert response.status_code == 202
        job = await wait_for_job(client, response.json()["job_id"])
        assert fake.search_configs[0].categories == ["cs.LG", "hep-th"]
        assert job["result"]["criteria"]["categories"] == ["cs.LG", "hep-th"]

        for invalid in (["cs.LG OR all:*"], ["hep-th)"], ["astro-ph"], [None]):
            response = await client.post("/api/search", json=search_data(categories=invalid))
            assert response.status_code == 422

        # Existing clients may omit categories entirely and still search.
        response = await client.post("/api/search", json=search_data())
        assert response.status_code == 202
        job = await wait_for_job(client, response.json()["job_id"])
        assert job["result"]["criteria"]["categories"] == []
        assert fake.search_configs[-1].categories == []


@pytest.mark.anyio
async def test_search_can_select_all_official_categories(tmp_path):
    fake = FakeClient()
    async with browser(create_app(tmp_path / "state", fake)) as client:
        response = await client.get("/api/subjects")
        categories = [s["code"] for g in response.json()["groups"] for s in g["subjects"]]
        response = await client.post("/api/search", json=search_data(categories=categories + ["cs.LG"]))
        assert response.status_code == 202
        job = await wait_for_job(client, response.json()["job_id"])
        assert job["status"] == "completed"
        assert fake.search_configs[0].categories == categories


def test_wheel_contains_offline_subject_catalog(tmp_path):
    # Build from a temporary copy so the test never modifies the checkout or
    # the user's virtual environment. Pip must not contact the package index.
    source = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    project.mkdir()
    shutil.copytree(source / "arxiv_downloader", project / "arxiv_downloader", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(source / name, project / name)
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-index", "--no-build-isolation", "--wheel-dir", str(wheel_dir), str(project)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    wheel = next(wheel_dir.glob("*.whl"))
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from arxiv_downloader.arxiv_client import subject_catalog, build_keyword_query, SearchConfig; "
        "from datetime import date; "
        "catalog=subject_catalog(); "
        "assert catalog['source'] == 'https://arxiv.org/category_taxonomy'; "
        "assert sum(len(group['subjects']) for group in catalog['groups']) == 155; "
        "config=SearchConfig(['test'], ['title'], 'any', date(2024,1,1), date(2024,1,1), 'submitted', categories=['hep-th']); "
        "assert 'cat:hep-th' in build_keyword_query(config)"
    )
    subprocess.run([sys.executable, "-I", "-c", probe, str(wheel)], check=True, capture_output=True, text=True, timeout=10)


@pytest.mark.anyio
async def test_search_download_and_repeat_after_restart(tmp_path):
    state, output = tmp_path / "state", tmp_path / "papers"
    fake = FakeClient()
    async with browser(create_app(state, fake)) as client:
        response = await client.post("/api/search", json=search_data())
        assert response.status_code == 202
        search_job = await wait_for_job(client, response.json()["job_id"])
        assert search_job["status"] == "completed"
        result = search_job["result"]
        assert result["total"] == 1 and result["papers"][0]["arxiv_id"] == "2401.00001"
        assert fake.search_configs[0].date_type == "updated"
        search_id = result["search_id"]

        response = await client.post("/api/download", json={"search_id": search_id, "output_dir": str(output)})
        first = await wait_for_job(client, response.json()["job_id"])
        assert first["status"] == "completed"
        assert first["result"]["downloaded"] == 1
        saved = list(output.glob("*.pdf"))
        assert len(saved) == 1 and saved[0].read_bytes() == PDF
        assert "Alice Smith" in saved[0].name and "2401.00001" in saved[0].name
        with open(first["result"]["report_path"], encoding="utf-8-sig", newline="") as report:
            assert next(csv.DictReader(report))["status"] == "downloaded"

    # Completed searches and the download index survive a server restart.
    async with browser(create_app(state, fake)) as client:
        response = await client.post("/api/download", json={"search_id": search_id, "output_dir": str(output)})
        second = await wait_for_job(client, response.json()["job_id"])
        assert second["result"]["skipped"] == 1
        assert second["result"]["downloaded"] == 0
        assert len(fake.download_urls) == 1
        assert (await client.get("/api/jobs")).json()["jobs"]


@pytest.mark.parametrize("contents", [b"a personal file", b"%PDF-1.7\nUnrelated\n%%EOF\n"])
def test_existing_unrelated_file_is_never_overwritten(tmp_path, contents):
    store = Store(tmp_path / "state")
    output = tmp_path / "papers"
    output.mkdir()
    from dataclasses import asdict
    paper = asdict(sample_paper())
    existing = output / paper_filename(paper)
    existing.write_bytes(contents)
    fake = FakeClient()
    result = download_papers(fake, store, [paper], str(output), lambda *_: None, lambda: False)
    store.close()
    assert existing.read_bytes() == contents
    assert result["downloaded"] == 1
    assert len(fake.download_urls) == 1
    assert len(list(output.glob("*.pdf"))) == 2


def test_filesystem_without_hardlinks_uses_atomic_rename_without_overwrite(tmp_path, monkeypatch):
    from dataclasses import asdict
    import errno
    import os

    store = Store(tmp_path / "state")
    output = tmp_path / "papers"
    output.mkdir()
    paper = asdict(sample_paper())
    existing = output / paper_filename(paper)
    existing.write_bytes(b"existing")

    def no_hardlinks(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr(os, "link", no_hardlinks)
    result = download_papers(FakeClient(), store, [paper], str(output), lambda *_: None, lambda: False)
    assert result["downloaded"] == 1
    assert existing.read_bytes() == b"existing"
    assert sorted(path.read_bytes() for path in output.glob("*.pdf")) == sorted([b"existing", PDF])
    assert not list(output.glob("*.part"))
    store.close()


@pytest.mark.anyio
async def test_truncated_pdf_does_not_leave_final_or_temporary_file(tmp_path):
    fake = FakeClient(body=PDF, length=len(PDF) + 20)
    state, output = tmp_path / "state", tmp_path / "papers"
    async with browser(create_app(state, fake)) as client:
        response = await client.post("/api/search", json=search_data())
        search_job = await wait_for_job(client, response.json()["job_id"])
        response = await client.post("/api/download", json={"search_id": search_job["result"]["search_id"], "output_dir": str(output)})
        job = await wait_for_job(client, response.json()["job_id"])
    assert job["result"]["failed"] == 1
    assert "не полностью" in job["result"]["failures"][0]["error"]
    assert not list(output.glob("*.pdf"))
    assert not list(output.glob("*.part"))


@pytest.mark.anyio
async def test_forbidden_pdf_stops_whole_job(tmp_path):
    fake = FakeClient(
        papers=[sample_paper(), sample_paper("2401.00002")],
        error=ArxivError("Запрещено", status_code=403),
    )
    async with browser(create_app(tmp_path / "state", fake)) as client:
        response = await client.post("/api/search", json=search_data())
        search_job = await wait_for_job(client, response.json()["job_id"])
        response = await client.post("/api/download", json={"search_id": search_job["result"]["search_id"], "output_dir": str(tmp_path / "out")})
        job = await wait_for_job(client, response.json()["job_id"])
    assert job["status"] == "failed"
    assert job["result"]["failed"] == 1
    assert len(fake.download_urls) == 1


def test_cancelled_stream_removes_partial_file(tmp_path):
    from dataclasses import asdict
    event = threading.Event()

    class InterruptingResponse(Response):
        def read(self, size=-1):
            data = super().read(size)
            event.set()
            return data

    class InterruptingClient(FakeClient):
        @contextmanager
        def open_url(self, url, **kwargs):
            with InterruptingResponse() as response:
                yield response

    store = Store(tmp_path / "state")
    output = tmp_path / "out"
    with pytest.raises(DownloadCancelled):
        download_papers(InterruptingClient(), store, [asdict(sample_paper())], str(output), lambda *_: None, event.is_set)
    store.close()
    assert not list(output.glob("*.pdf"))
    assert not list(output.glob("*.part"))


@pytest.mark.anyio
async def test_rejects_cross_origin_dns_rebinding_and_non_json(tmp_path):
    async with browser(create_app(tmp_path / "state", FakeClient())) as client:
        assert (await client.get("/api/jobs", headers={"Host": "attacker.example"})).status_code == 403
        assert (await client.post("/api/search", json=search_data(), headers={"Origin": "https://attacker.example"})).status_code == 403
        assert (await client.post("/api/search", content="{}", headers={"Content-Type": "text/plain"})).status_code == 415
        valid = await client.post("/api/search", json=search_data(), headers={"Origin": "http://127.0.0.1:8000"})
        assert valid.status_code == 202


@pytest.mark.anyio
async def test_rejects_invalid_period_and_search_id(tmp_path):
    async with browser(create_app(tmp_path / "state", FakeClient())) as client:
        response = await client.post("/api/search", json=search_data(date_to="2023-12-31"))
        assert response.status_code == 422 and "дата" in response.json()["detail"].lower()
        response = await client.post("/api/download", json={"search_id": "missing", "output_dir": str(tmp_path)})
        assert response.status_code == 404


def test_filename_limits_utf8_bytes_and_handles_old_arxiv_ids():
    from dataclasses import asdict
    paper = asdict(sample_paper("hep-th/0000001", title="наука " * 150))
    name = paper_filename(paper)
    assert len(name.encode("utf-8")) <= 240
    assert "hep-th_0000001.pdf" in name
    assert "/" not in name


def test_filename_year_uses_utc():
    from dataclasses import asdict

    paper = asdict(sample_paper())
    paper["published"] = "2023-12-31T23:30:00-05:00"
    assert paper_filename(paper).startswith("2024 — ")


def test_recovery_after_publishing_before_database_commit(tmp_path, monkeypatch):
    from dataclasses import asdict

    store = Store(tmp_path / "state")
    fake = FakeClient()
    paper = asdict(sample_paper())
    output = tmp_path / "out"
    original = store.complete_pending

    def fail_commit(*args):
        raise OSError("Не удалось записать историю")

    monkeypatch.setattr(store, "complete_pending", fail_commit)
    first = download_papers(fake, store, [paper], str(output), lambda *_: None, lambda: False)
    assert first["failed"] == 1
    assert len(list(output.glob("*.pdf"))) == 1
    assert store.get_pending(output, paper["arxiv_id"])

    monkeypatch.setattr(store, "complete_pending", original)
    second = download_papers(fake, store, [paper], str(output), lambda *_: None, lambda: False)
    assert second["skipped"] == 1 and second["failed"] == 0
    assert len(fake.download_urls) == 1
    assert len(list(output.glob("*.pdf"))) == 1
    assert store.get_pending(output, paper["arxiv_id"]) is None
    store.close()


def test_pending_record_does_not_claim_unrelated_pdf(tmp_path):
    from dataclasses import asdict
    import hashlib

    store = Store(tmp_path / "state")
    paper = asdict(sample_paper())
    output = tmp_path / "out"
    output.mkdir()
    existing = output / paper_filename(paper)
    original = b"%PDF-1.7\nUnrelated\n%%EOF\n"
    existing.write_bytes(original)
    store.save_pending(output, paper["arxiv_id"], paper["version"], existing, hashlib.sha256(PDF).hexdigest())
    result = download_papers(FakeClient(), store, [paper], str(output), lambda *_: None, lambda: False)
    assert result["downloaded"] == 1 and result["skipped"] == 0
    assert existing.read_bytes() == original
    assert len(list(output.glob("*.pdf"))) == 2
    store.close()


def test_changed_indexed_pdf_is_not_mistaken_for_original(tmp_path):
    from dataclasses import asdict

    store = Store(tmp_path / "state")
    fake = FakeClient()
    paper = asdict(sample_paper())
    output = tmp_path / "out"
    first = download_papers(fake, store, [paper], str(output), lambda *_: None, lambda: False)
    assert first["downloaded"] == 1
    original = next(output.glob("*.pdf"))
    replacement = b"%PDF-1.7\nDifferent content\n%%EOF\n"
    original.write_bytes(replacement)
    second = download_papers(fake, store, [paper], str(output), lambda *_: None, lambda: False)
    assert second["downloaded"] == 1 and len(fake.download_urls) == 2
    assert original.read_bytes() == replacement
    assert len(list(output.glob("*.pdf"))) == 2
    store.close()


def test_only_one_application_instance_uses_same_history(tmp_path):
    first = Store(tmp_path / "state")
    try:
        with pytest.raises(RuntimeError, match="уже запущено"):
            Store(tmp_path / "state")
    finally:
        first.close()
    second = Store(tmp_path / "state")
    second.close()


def test_restart_cleans_only_tracked_unchanged_temporary_files(tmp_path):
    import os

    output = tmp_path / "out"
    output.mkdir()
    state = tmp_path / "state"
    store = Store(state)
    orphan = output / ".arxiv-orphan.part"
    orphan.write_bytes(b"partial content")
    info = orphan.stat()
    store.track_temporary(orphan, info.st_dev, info.st_ino)

    replaced = output / ".arxiv-replaced.part"
    replaced.write_bytes(b"old data")
    info = replaced.stat()
    store.track_temporary(replaced, info.st_dev, info.st_ino)
    # Preserve the old inode under a different name, ensuring the replacement
    # cannot reuse it on filesystems that recycle inode numbers immediately.
    os.rename(replaced, output / "old-copy")
    replaced.write_bytes(b"unrelated data")
    store.close()

    reopened = Store(state)
    assert not orphan.exists()
    assert replaced.read_bytes() == b"unrelated data"
    assert (output / "old-copy").read_bytes() == b"old data"
    reopened.close()


@pytest.mark.parametrize("title", ["=2+2", "  +SUM(A1)", "\t@formula", "-1+2"])
def test_csv_report_treats_untrusted_formula_as_text(tmp_path, title):
    from dataclasses import asdict

    store = Store(tmp_path / "state")
    result = download_papers(
        FakeClient(), store, [asdict(sample_paper(title=title))],
        str(tmp_path / "out"), lambda *_: None, lambda: False,
    )
    store.close()
    with open(result["report_path"], encoding="utf-8-sig", newline="") as report:
        assert next(csv.DictReader(report))["title"] == "'" + title
