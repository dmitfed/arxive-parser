from datetime import date, datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import re
import threading
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from arxiv_downloader import arxiv_client as arxiv


def config(**changes):
    values = dict(
        keywords=["graph neural networks", "quantum"],
        fields=["title", "abstract"],
        match="any",
        date_from=date(2024, 1, 1),
        date_to=date(2024, 1, 1),
        date_type="submitted",
        max_results=None,
    )
    values.update(changes)
    return arxiv.SearchConfig(**values)


def paper(identifier, published, updated=None):
    return arxiv.Paper(
        arxiv_id=identifier,
        version="v1",
        title="Example",
        authors=["Example Author"],
        summary="An example",
        published=published,
        updated=updated or published,
        pdf_url=f"https://export.arxiv.org/pdf/{identifier}v1",
        abs_url=f"https://arxiv.org/abs/{identifier}v1",
    )


def atom_feed(identifier="hep-th/0000001v2"):
    return f"""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
      <opensearch:totalResults>1</opensearch:totalResults>
      <entry>
        <id>http://arxiv.org/abs/{identifier}</id>
        <title> A long
          title </title>
        <summary> A sample abstract. </summary>
        <published>2000-01-01T12:00:00Z</published>
        <updated>2001-01-01T00:00:00Z</updated>
        <author><name>Alice Smith</name></author>
        <author><name>Bob Doe</name></author>
      </entry>
    </feed>""".encode()


def test_query_groups_each_term_across_selected_fields_and_escapes_input():
    cfg = config(keywords=['graph neural networks', 'x" OR ti:*'], match="all")
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    query = arxiv.build_query(cfg, start, start + timedelta(days=1))
    assert '(ti:"graph neural networks" OR abs:"graph neural networks")' in query
    assert ' AND (ti:"x\\" OR ti\\:\\*" OR abs:"x\\" OR ti\\:\\*")' in query
    assert "submittedDate:[202401010000 TO 202401020000]" in query


def test_official_taxonomy_includes_groups_aliases_and_special_categories():
    catalog = arxiv.subject_catalog()
    assert catalog["source"] == "https://arxiv.org/category_taxonomy"
    assert catalog["retrieved"] == "2026-11-30"
    groups = catalog["groups"]
    codes = [subject["code"] for group in groups for subject in group["subjects"]]
    assert len(groups) == 8 and len(codes) == len(set(codes)) == 155
    archive_subjects = [code for archive in catalog["archives"] for code in archive["subjects"]]
    assert len(catalog["archives"]) == 20 and sorted(archive_subjects) == sorted(codes)
    assert {"cs.LG", "math.AG", "astro-ph.CO", "hep-th", "quant-ph"} <= set(codes)
    assert catalog["aliases"]["math.IT"] == "cs.IT"
    assert catalog["aliases"]["cs.NA"] == "math.NA"
    assert catalog["aliases"]["cs.SY"] == "eess.SY"
    assert catalog["aliases"]["math.MP"] == "math-ph"
    assert catalog["aliases"]["stat.TH"] == "math.ST"
    assert catalog["aliases"]["q-fin.EC"] == "econ.GN"


def test_search_config_uses_independent_empty_category_lists():
    first, second = config(), config()
    first.categories.append("cs.LG")
    assert second.categories == []
    assert "cat:" not in arxiv.build_keyword_query(second)


def test_all_subcategories_include_legacy_archive_but_narrow_selection_does_not():
    catalog = arxiv.subject_catalog()
    astro = next(archive for archive in catalog["archives"] if archive["code"] == "astro-ph")
    full = arxiv.build_keyword_query(config(categories=astro["subjects"]))
    narrow = arxiv.build_keyword_query(config(categories=["astro-ph.CO"]))
    assert "astro-ph" in re.findall(r"cat:([A-Za-z0-9.-]+)", full)
    assert "astro-ph" not in re.findall(r"cat:([A-Za-z0-9.-]+)", narrow)
    assert "astro-ph.CO" in re.findall(r"cat:([A-Za-z0-9.-]+)", narrow)


def test_archive_completeness_recognizes_official_aliases():
    math = next(archive for archive in arxiv.subject_catalog()["archives"] if archive["code"] == "math")
    selection = [code for code in math["subjects"] if code != "math.IT"] + ["cs.IT"]
    query = arxiv.build_keyword_query(config(categories=selection))
    codes = re.findall(r"cat:([A-Za-z0-9.-]+)", query)
    assert "math.IT" in codes and "cs.IT" in codes and "math" in codes

    narrow = arxiv.build_keyword_query(config(categories=["cs.IT"]))
    assert "math" not in re.findall(r"cat:([A-Za-z0-9.-]+)", narrow)


def test_every_official_archive_root_is_added_only_when_fully_selected():
    for archive in arxiv.subject_catalog()["archives"]:
        query = arxiv.build_keyword_query(config(categories=archive["subjects"]))
        codes = re.findall(r"cat:([A-Za-z0-9.-]+)", query)
        assert archive["code"] in codes
        if len(archive["subjects"]) > 1:
            partial = arxiv.build_keyword_query(config(categories=archive["subjects"][:-1]))
            assert archive["code"] not in re.findall(r"cat:([A-Za-z0-9.-]+)", partial)


def test_all_official_categories_do_not_exclude_legacy_records():
    categories = [s["code"] for g in arxiv.subject_catalog()["groups"] for s in g["subjects"]]
    assert "cat:" not in arxiv.build_keyword_query(config(categories=categories))


@pytest.mark.parametrize("date_type", ["submitted", "updated"])
def test_selected_categories_are_grouped_with_keywords_in_both_date_modes(monkeypatch, date_type):
    calls = []
    client = arxiv.ArxivClient(rate_delay=0)

    def fake_page(query, offset, sort_by):
        calls.append(query)
        return 0, []

    monkeypatch.setattr(client, "_page", fake_page)
    client.search(config(
        date_type=date_type,
        categories=["cs.LG", "math.AG", "astro-ph.CO", "hep-th", "quant-ph", "cs.LG"],
    ))
    assert len(calls) == 1
    query = calls[0]
    assert '(ti:"graph neural networks" OR abs:"graph neural networks")' in query
    assert ' AND (cat:cs.LG OR cat:math.AG OR cat:astro-ph.CO OR cat:hep-th OR cat:quant-ph)' in query
    assert query.count("cat:cs.LG") == 1
    assert ("submittedDate:[" in query) == (date_type == "submitted")
    assert "lastUpdatedDate:[" not in query


@pytest.mark.parametrize("alias,canonical", [
    ("math.IT", "cs.IT"), ("cs.NA", "math.NA"), ("cs.SY", "eess.SY"),
    ("math.MP", "math-ph"), ("stat.TH", "math.ST"), ("q-fin.EC", "econ.GN"),
])
def test_category_aliases_search_both_official_codes(alias, canonical):
    for selected in (alias, canonical):
        query = arxiv.build_keyword_query(config(categories=[selected]))
        assert f"cat:{alias}" in query
        assert f"cat:{canonical}" in query
        assert query.count(f"cat:{alias}") == 1
        assert query.count(f"cat:{canonical}") == 1


@pytest.mark.parametrize("invalid", ["astro-ph", "cs.LG OR all:*", "hep-th)", "all:*"])
def test_rejects_unknown_codes_and_query_injection(invalid):
    with pytest.raises(ValueError, match="неизвестная тема"):
        arxiv.build_keyword_query(config(categories=[invalid]))


def test_parse_old_identifier_authors_and_pdf_url():
    total, papers = arxiv._parse_feed(atom_feed())
    assert total == 1
    assert papers[0].arxiv_id == "hep-th/0000001"
    assert papers[0].version == "v2"
    assert papers[0].authors == ["Alice Smith", "Bob Doe"]
    assert papers[0].title == "A long title"
    assert papers[0].pdf_url == "https://export.arxiv.org/pdf/hep-th/0000001v2"


def test_arxiv_error_as_atom_entry_is_not_an_empty_result():
    payload = b'''<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
      <opensearch:totalResults>1</opensearch:totalResults>
      <entry><id>https://arxiv.org/api/errors#incorrect_id_format</id>
      <summary>Invalid query</summary></entry></feed>'''
    with pytest.raises(arxiv.ArxivError, match="Invalid query"):
        arxiv._parse_feed(payload)


def test_inclusive_days_are_filtered_at_next_midnight(monkeypatch):
    papers = [
        paper("2401.00001", "2024-01-01T00:00:00Z"),
        paper("2401.00002", "2024-01-01T23:59:59Z"),
        paper("2401.00003", "2024-01-02T00:00:00Z"),
    ]
    client = arxiv.ArxivClient(rate_delay=0)
    monkeypatch.setattr(client, "_page", lambda query, offset, sort_by: (3, papers))
    result = client.search(config())
    assert [item.arxiv_id for item in result.papers] == ["2401.00001", "2401.00002"]
    assert result.total == 2
    assert not result.truncated


def test_updated_date_can_find_article_first_submitted_years_earlier(monkeypatch):
    client = arxiv.ArxivClient(rate_delay=0, page_size=1)
    # The live API returns zero for a lastUpdatedDate range containing this
    # paper, even though its returned updated field falls within the range.
    papers = [
        paper("2301.00001", "2023-01-01T00:00:00Z", "2023-08-03T14:00:00Z"),
        paper("1706.03762", "2017-06-12T17:57:34Z", "2023-08-02T00:41:18Z"),
        paper("2001.00001", "2020-01-01T00:00:00Z", "2023-08-01T14:00:00Z"),
    ]
    calls = []

    def fake_page(query, offset, sort_by):
        calls.append((query, offset, sort_by))
        return len(papers), papers[offset : offset + 1]

    monkeypatch.setattr(client, "_page", fake_page)
    seen_progress = []
    result = client.search(
        config(date_type="updated", date_from=date(2023, 8, 2), date_to=date(2023, 8, 2)),
        progress=lambda done, total: seen_progress.append((done, total)),
    )
    assert [p.arxiv_id for p in result.papers] == ["1706.03762"]
    assert result.total == 1 and not result.truncated
    assert [call[1] for call in calls] == [0, 1, 2]
    assert all("lastUpdatedDate:[" not in call[0] and "submittedDate:[" not in call[0] for call in calls)
    assert all(call[2] == "lastUpdatedDate" for call in calls)
    assert seen_progress[-1] == (3, 3)


def test_updated_scan_warns_about_unstable_order_and_duplicate_ids(monkeypatch):
    client = arxiv.ArxivClient(rate_delay=0, page_size=3)
    papers = [
        paper("2401.00001", "2024-01-01T00:00:00Z", "2024-01-01T10:00:00Z"),
        paper("2401.00002", "2024-01-01T00:00:00Z", "2024-01-01T12:00:00Z"),
        paper("2401.00002", "2024-01-01T00:00:00Z", "2024-01-01T12:00:00Z"),
    ]
    monkeypatch.setattr(client, "_page", lambda query, offset, sort_by: (3, papers))
    result = client.search(config(date_type="updated"))
    assert result.total == 2
    assert result.truncated
    assert "нестабильна" in result.warning and "повторы" in result.warning


def test_updated_scan_reports_cap_and_counts_only_dates_that_match(monkeypatch):
    monkeypatch.setattr(arxiv, "_MAX_UPDATED_SCAN_RESULTS", 2)
    client = arxiv.ArxivClient(rate_delay=0, page_size=3)
    papers = [
        paper("2401.00001", "2023-01-01T00:00:00Z", "2024-01-02T00:00:00Z"),
        paper("2401.00002", "2023-01-01T00:00:00Z", "2024-01-01T12:00:00Z"),
        paper("2401.00003", "2023-01-01T00:00:00Z", "2024-01-01T11:00:00Z"),
    ]
    monkeypatch.setattr(client, "_page", lambda query, offset, sort_by: (3, papers))
    result = client.search(config(date_type="updated"))
    assert [p.arxiv_id for p in result.papers] == ["2401.00002"]
    assert result.total == 1 and result.truncated
    assert "неполный" in result.warning and "уточните" in result.warning.lower()


def test_updated_scan_reports_api_depth_limit(monkeypatch):
    client = arxiv.ArxivClient(rate_delay=0, page_size=1)
    first = paper("2401.00001", "2024-01-01T00:00:00Z", "2024-01-01T12:00:00Z")

    def fake_page(query, offset, sort_by):
        if offset:
            raise arxiv.ArxivError("limit", status_code=400)
        return 2, [first]

    monkeypatch.setattr(client, "_page", fake_page)
    result = client.search(config(date_type="updated"))
    assert result.papers == [first] and result.total == 1
    assert result.truncated and "глубину выдачи" in result.warning


def test_large_results_are_partitioned_and_boundary_ids_are_deduplicated(monkeypatch):
    monkeypatch.setattr(arxiv, "_MAX_PARTITION_RESULTS", 2)
    client = arxiv.ArxivClient(rate_delay=0, page_size=2)
    papers = [
        paper(f"2401.0000{i + 1}", f"2024-01-01T{hour:02}:00:00Z")
        for i, hour in enumerate((0, 6, 12, 18))
    ]

    def fake_page(query, offset, sort_by):
        match = re.search(r"submittedDate:\[(\d{12}) TO (\d{12})\]", query)
        assert match
        start, end = [datetime.strptime(s, "%Y%m%d%H%M").replace(tzinfo=timezone.utc) for s in match.groups()]
        selected = [p for p in papers if start <= arxiv._parse_timestamp(p.published) <= end]
        return len(selected), selected[offset : offset + 2]

    monkeypatch.setattr(client, "_page", fake_page)
    result = client.search(config())
    assert {p.arxiv_id for p in result.papers} == {p.arxiv_id for p in papers}
    assert result.total == 4
    assert not result.truncated


def test_result_limit_is_reported_as_incomplete(monkeypatch):
    client = arxiv.ArxivClient(rate_delay=0, page_size=2)
    papers = [
        paper("2401.00001", "2024-01-01T00:00:00Z"),
        paper("2401.00002", "2024-01-01T01:00:00Z"),
    ]
    monkeypatch.setattr(client, "_page", lambda query, offset, sort_by: (2, papers))
    result = client.search(config(max_results=1))
    assert len(result.papers) == 1
    assert result.total == 2
    assert result.truncated
    assert "ограничены" in result.warning


def test_empty_page_with_remaining_results_is_reported_as_incomplete(monkeypatch):
    client = arxiv.ArxivClient(rate_delay=0)
    monkeypatch.setattr(client, "_page", lambda query, offset, sort_by: (5, []))
    result = client.search(config())
    assert result.truncated
    assert "неполную страницу" in result.warning


def test_cancelled_search_raises_specific_exception():
    client = arxiv.ArxivClient(rate_delay=0)
    with pytest.raises(arxiv.ArxivCancelled):
        client.search(config(), cancelled=lambda: True)


class Response(BytesIO):
    def __init__(self, url="https://export.arxiv.org/api/query", body=b"ok"):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.urls = []

    def open(self, req, timeout):
        self.urls.append(req.full_url)
        outcome = next(self.outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_updated_page_requests_newest_first():
    opener = Opener([Response(body=atom_feed())])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    client._page('ti:"attention"', 0, "lastUpdatedDate")
    params = parse_qs(urlsplit(opener.urls[0]).query)
    assert params["sortBy"] == ["lastUpdatedDate"]
    assert params["sortOrder"] == ["descending"]


def test_excessively_long_query_fails_before_network_request():
    opener = Opener([])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    with pytest.raises(arxiv.ArxivError, match="запрос слишком длинный"):
        client._page("x" * 9000, 0, "submittedDate")
    assert not opener.urls


def http_error(code, **headers):
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return HTTPError("https://export.arxiv.org/api/query", code, "error", message, BytesIO())


def test_forbidden_response_is_not_retried():
    opener = Opener([http_error(403), Response()])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    with pytest.raises(arxiv.ArxivError) as raised:
        with client.open_url("https://export.arxiv.org/api/query"):
            pass
    assert raised.value.status_code == 403
    assert len(opener.urls) == 1


def test_rate_limit_response_is_retried(monkeypatch):
    opener = Opener([http_error(429, Retry_After="0"), Response()])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    waits = []
    monkeypatch.setattr(arxiv.time, "sleep", waits.append)
    with client.open_url("https://export.arxiv.org/api/query") as response:
        assert response.read() == b"ok"
    assert len(opener.urls) == 2
    assert waits == [0]


def test_unsafe_redirect_is_blocked_before_opening_target():
    opener = Opener([http_error(302, Location="https://evil.example/steal"), Response()])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    with pytest.raises(arxiv.ArxivError, match="только HTTPS"):
        with client.open_url("https://export.arxiv.org/api/query"):
            pass
    assert len(opener.urls) == 1


def test_connection_lock_is_held_until_response_closes():
    opener = Opener([Response(), Response()])
    client = arxiv.ArxivClient(opener, rate_delay=0)
    attempted = threading.Event()
    entered = threading.Event()

    def second_request():
        attempted.set()
        with client.open_url("https://export.arxiv.org/api/query"):
            entered.set()

    with client.open_url("https://export.arxiv.org/api/query"):
        thread = threading.Thread(target=second_request)
        thread.start()
        assert attempted.wait(timeout=1)
        assert not entered.wait(timeout=0.1)
    thread.join(timeout=1)
    assert entered.is_set()
