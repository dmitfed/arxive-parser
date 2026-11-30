"""The arXiv search API and a rate-limited HTTP client.

The API speaks Atom XML.  Search date boundaries are UTC and are expanded at
the upper bound because the API accepts timestamps only to the minute.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from importlib.resources import files
import json
import re
import threading
import time
from typing import Callable, Iterator
from urllib import error, parse, request
import xml.etree.ElementTree as ET


API_URL = "https://export.arxiv.org/api/query"
_ALLOWED_HOSTS = frozenset({"arxiv.org", "export.arxiv.org"})
_ATOM = "{http://www.w3.org/2005/Atom}"
_OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
_ID_PATTERN = re.compile(
    r"(?P<id>(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7}))(?P<version>v[1-9]\d*)?\Z"
)
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST_AT: float | None = None
_MAX_PARTITION_RESULTS = 1000
# The current API may reject offsets at or above 10,000 even when it reports
# more matching documents.  Never call a partial scan complete.
_MAX_UPDATED_SCAN_RESULTS = 10_000
_MAX_RESPONSE_BYTES = 20 * 1024 * 1024
_MAX_GET_URL_BYTES = 7000


class ArxivError(RuntimeError):
    """A transport, response, or arXiv access error."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class ArxivCancelled(ArxivError):
    """The caller cancelled the search."""


@dataclass
class SearchConfig:
    keywords: list[str]
    fields: list[str]
    match: str
    date_from: date
    date_to: date
    date_type: str
    max_results: int | None = None
    categories: list[str] = field(default_factory=list)


@dataclass
class Paper:
    arxiv_id: str
    version: str | None
    title: str
    authors: list[str]
    summary: str
    published: str
    updated: str
    pdf_url: str
    abs_url: str


@dataclass
class SearchResult:
    papers: list[Paper]
    total: int
    truncated: bool
    warning: str | None


@lru_cache(maxsize=1)
def subject_catalog() -> dict:
    """Load the packaged arXiv taxonomy without depending on network access."""
    resource = files("arxiv_downloader").joinpath("data", "subjects.json")
    return json.loads(resource.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _subject_codes() -> frozenset[str]:
    return frozenset(
        subject["code"]
        for group in subject_catalog()["groups"]
        for subject in group["subjects"]
    )


def validate_categories(categories: list[str]) -> list[str]:
    """Validate exact taxonomy codes and remove duplicates in input order."""
    if not isinstance(categories, list):
        raise ValueError("Некорректный список тем arXiv.")
    if any(not isinstance(code, str) or code not in _subject_codes() for code in categories):
        raise ValueError("Выбрана неизвестная тема arXiv.")
    return list(dict.fromkeys(categories))


def _expand_category_aliases(categories: list[str]) -> list[str]:
    """Include aliases and archive roots only for fully selected archives."""
    selected = validate_categories(categories)
    expanded = list(selected)
    for code in tuple(expanded):
        for alias, canonical in subject_catalog()["aliases"].items():
            if code == alias and canonical not in expanded:
                expanded.append(canonical)
            elif code == canonical and alias not in expanded:
                expanded.append(alias)
    selected_codes = set(expanded)
    for archive in subject_catalog()["archives"]:
        if set(archive["subjects"]).issubset(selected_codes) and archive["code"] not in expanded:
            expanded.append(archive["code"])
    return expanded


def _validate_url(url: str) -> None:
    """Disallow arbitrary hosts, credentials, cleartext, and unusual ports."""
    try:
        parsed = parse.urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise ArxivError("Некорректный адрес arXiv.") from exc
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ArxivError("Разрешены только HTTPS-адреса arxiv.org и export.arxiv.org.")


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        raise ValueError("Дата должна быть указана без времени.")
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Дата должна быть указана в формате ГГГГ-ММ-ДД.") from exc


def _validate_config(config: SearchConfig) -> tuple[date, date]:
    start, end = _as_date(config.date_from), _as_date(config.date_to)
    if start > end:
        raise ValueError("Начальная дата не может быть позже конечной.")
    if end == date.max:
        raise ValueError("Укажите более раннюю конечную дату.")
    if not config.keywords or any(not isinstance(k, str) or not k.strip() for k in config.keywords):
        raise ValueError("Укажите хотя бы одно непустое ключевое слово или фразу.")
    if not config.fields or any(f not in {"title", "abstract", "all"} for f in config.fields):
        raise ValueError("Неизвестная область поиска.")
    if "all" in config.fields and len(set(config.fields)) != 1:
        raise ValueError("Поиск по всем полям нельзя сочетать с отдельными полями.")
    if config.match not in {"any", "all"}:
        raise ValueError("Неизвестный режим совпадения слов.")
    if config.date_type not in {"submitted", "updated"}:
        raise ValueError("Неизвестный тип даты.")
    if config.max_results is not None and (
        not isinstance(config.max_results, int)
        or isinstance(config.max_results, bool)
        or config.max_results < 1
    ):
        raise ValueError("Ограничение количества должно быть положительным целым числом.")
    validate_categories(config.categories)
    return start, end


def _quote_term(term: str) -> str:
    """Treat user input as a literal phrase, not as an API query expression."""
    # Lucene special characters are escaped before adding phrase quotes.  This
    # also makes inputs such as AND, parentheses and quotes safe to combine.
    term = " ".join(term.split())
    escaped = re.sub(r'([+\-!(){}\[\]^"~*?:\\/|&])', r"\\\1", term)
    return f'"{escaped}"'


def build_keyword_query(config: SearchConfig) -> str:
    """Build grouped keyword conditions without applying a date filter."""
    _validate_config(config)
    fields = list(dict.fromkeys(config.fields))
    prefixes = {"title": "ti", "abstract": "abs", "all": "all"}
    expressions = []
    for keyword in config.keywords:
        term = _quote_term(keyword)
        expressions.append("(" + " OR ".join(f"{prefixes[f]}:{term}" for f in fields) + ")")
    operator = " OR " if config.match == "any" else " AND "
    query = "(" + operator.join(expressions) + ")"
    selected_categories = validate_categories(config.categories)
    # Selecting all categories is equivalent to an unrestricted subject
    # search and also captures older arXiv records with archive-only labels.
    if selected_categories and len(selected_categories) != len(_subject_codes()):
        categories = _expand_category_aliases(selected_categories)
        query += " AND (" + " OR ".join(f"cat:{code}" for code in categories) + ")"
    return query


def build_query(config: SearchConfig, start: datetime, end: datetime) -> str:
    """Build a grouped arXiv query for a UTC interval with minute precision."""
    keyword_query = build_keyword_query(config)
    date_field = "submittedDate" if config.date_type == "submitted" else "lastUpdatedDate"
    def api_time(value: datetime) -> str:
        value = value.astimezone(timezone.utc)
        return f"{value.year:04}{value.month:02}{value.day:02}{value.hour:02}{value.minute:02}"

    start_text = api_time(start)
    end_text = api_time(end)
    return f"{keyword_query} AND {date_field}:[{start_text} TO {end_text}]"


def _plain_text(element: ET.Element | None) -> str:
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


def _parse_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ArxivError("arXiv вернул некорректную дату статьи.") from exc
    if parsed.tzinfo is None:
        raise ArxivError("arXiv вернул дату статьи без часового пояса.")
    return parsed.astimezone(timezone.utc)


def _parse_entry(entry: ET.Element) -> Paper:
    raw_id = _plain_text(entry.find(f"{_ATOM}id"))
    try:
        uri = parse.urlsplit(raw_id)
        hostname = (uri.hostname or "").lower()
        path = parse.unquote(uri.path)
    except ValueError as exc:
        raise ArxivError("arXiv вернул некорректный идентификатор статьи.") from exc
    if hostname not in _ALLOWED_HOSTS or not path.startswith("/abs/"):
        message = _plain_text(entry.find(f"{_ATOM}summary"))
        if "api/errors" in raw_id:
            raise ArxivError(f"Ошибка API arXiv: {message or 'некорректный запрос'}")
        raise ArxivError("arXiv вернул неизвестный идентификатор статьи.")
    match = _ID_PATTERN.fullmatch(path[len("/abs/"):])
    if not match:
        raise ArxivError("arXiv вернул некорректный идентификатор статьи.")
    arxiv_id, version = match.group("id"), match.group("version")
    versioned_id = arxiv_id + (version or "")
    encoded_id = parse.quote(versioned_id, safe="/")
    published = _plain_text(entry.find(f"{_ATOM}published"))
    updated = _plain_text(entry.find(f"{_ATOM}updated"))
    _parse_timestamp(published)
    _parse_timestamp(updated)
    title = _plain_text(entry.find(f"{_ATOM}title"))
    if not title:
        raise ArxivError("arXiv вернул статью без названия.")
    authors = [
        name for author in entry.findall(f"{_ATOM}author")
        if (name := _plain_text(author.find(f"{_ATOM}name")))
    ]
    return Paper(
        arxiv_id=arxiv_id,
        version=version,
        title=title,
        authors=authors,
        summary=_plain_text(entry.find(f"{_ATOM}summary")),
        published=published,
        updated=updated,
        pdf_url=f"https://export.arxiv.org/pdf/{encoded_id}",
        abs_url=f"https://arxiv.org/abs/{encoded_id}",
    )


def _parse_feed(data: bytes) -> tuple[int, list[Paper]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ArxivError("Не удалось разобрать ответ API arXiv.") from exc
    if root.tag != f"{_ATOM}feed":
        raise ArxivError("API arXiv вернул ответ в неожиданном формате.")
    # Some API errors are returned as an Atom entry with HTTP status 200.
    entries = root.findall(f"{_ATOM}entry")
    papers = [_parse_entry(entry) for entry in entries]
    total_text = _plain_text(root.find(f"{_OPENSEARCH}totalResults"))
    try:
        total = int(total_text)
    except ValueError as exc:
        raise ArxivError("API arXiv не указал количество результатов.") from exc
    if total < 0:
        raise ArxivError("API arXiv вернул некорректное количество результатов.")
    return total, papers


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        # Handle redirects ourselves so the target is checked *before* access.
        return None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            instant = parsedate_to_datetime(value)
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            return max(0.0, (instant - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


class ArxivClient:
    """Search arXiv and open validated URLs with a shared connection limit.

    ``opener`` may be an object with an ``open(request, timeout=...)`` method
    for tests.  Keep one instance in the application and use ``open_url`` for
    PDF downloads as well as API calls.
    """

    def __init__(
        self,
        opener=None,
        *,
        rate_delay: float = 3.0,
        timeout: float = 30.0,
        page_size: int = 100,
        retries: int = 2,
    ):
        if rate_delay < 0 or timeout <= 0 or not 1 <= page_size <= 1000 or retries < 0:
            raise ValueError("Некорректные параметры сетевого клиента.")
        self.opener = opener if opener is not None else request.build_opener(_NoRedirect())
        self.rate_delay = float(rate_delay)
        self.timeout = float(timeout)
        self.page_size = page_size
        self.retries = retries

    @contextmanager
    def open_url(
        self, url: str, *, timeout: float | None = None, headers: dict[str, str] | None = None
    ) -> Iterator[object]:
        """Open an HTTPS arXiv URL, holding the shared lock until it is closed.

        Raises ``ArxivError`` with ``status_code`` for an HTTP error.  Both API
        and PDF requests, including redirects and retries, use the same gate.
        """
        global _LAST_REQUEST_AT
        _validate_url(url)
        current_url = url
        redirect_count = 0
        failures = 0
        with _REQUEST_LOCK:
            while True:
                _validate_url(current_url)
                if _LAST_REQUEST_AT is not None:
                    remaining = self.rate_delay - (time.monotonic() - _LAST_REQUEST_AT)
                    if remaining > 0:
                        time.sleep(remaining)
                _LAST_REQUEST_AT = time.monotonic()
                req = request.Request(
                    current_url,
                    headers={"User-Agent": "arxiv-org-parser/0.1", **(headers or {})},
                    method="GET",
                )
                try:
                    response = self.opener.open(req, timeout=timeout or self.timeout)
                except error.HTTPError as exc:
                    status = exc.code
                    location = exc.headers.get("Location") if exc.headers else None
                    retry_header = exc.headers.get("Retry-After") if exc.headers else None
                    exc.close()
                    if status in {301, 302, 303, 307, 308} and location:
                        redirect_count += 1
                        if redirect_count > 5:
                            raise ArxivError("Слишком много перенаправлений arXiv.") from exc
                        current_url = parse.urljoin(current_url, location)
                        _validate_url(current_url)
                        continue
                    if status == 403:
                        raise ArxivError("arXiv запретил доступ (HTTP 403).", status_code=403) from exc
                    if status == 429 or 500 <= status <= 599:
                        if failures < self.retries:
                            wait = _retry_after(retry_header)
                            if wait is None:
                                wait = max(self.rate_delay, float(2 ** (failures + 1)))
                            failures += 1
                            # Very long Retry-After values require the user to try later.
                            if wait > 60:
                                raise ArxivError(
                                    "arXiv просит повторить запрос позже.", status_code=status
                                ) from exc
                            time.sleep(wait)
                            continue
                    raise ArxivError(f"Ошибка arXiv HTTP {status}.", status_code=status) from exc
                except (error.URLError, TimeoutError, OSError) as exc:
                    if failures < self.retries:
                        failures += 1
                        time.sleep(max(self.rate_delay, float(2 ** failures)))
                        continue
                    raise ArxivError("Не удалось подключиться к arXiv.") from exc
                try:
                    if hasattr(response, "geturl"):
                        _validate_url(response.geturl())
                    yield response
                finally:
                    response.close()
                return

    def _page(self, query: str, offset: int, sort_by: str) -> tuple[int, list[Paper]]:
        params = {
            "search_query": query,
            "start": str(offset),
            "max_results": str(self.page_size),
            "sortBy": sort_by,
            "sortOrder": "descending" if sort_by == "lastUpdatedDate" else "ascending",
        }
        url = API_URL + "?" + parse.urlencode(params)
        if len(url.encode("ascii")) > _MAX_GET_URL_BYTES:
            raise ArxivError(
                "Поисковый запрос слишком длинный для arXiv. "
                "Уменьшите число или длину ключевых слов либо выберите меньше тем."
            )
        with self.open_url(url, headers={"Accept": "application/atom+xml"}) as response:
            data = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(data) > _MAX_RESPONSE_BYTES:
            raise ArxivError("Ответ API arXiv слишком велик.")
        return _parse_feed(data)

    def _search_updated(
        self,
        config: SearchConfig,
        lower: datetime,
        upper: datetime,
        progress: Callable[[int, int], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> SearchResult:
        """Filter the API's ``updated`` field locally across all submission years.

        The currently deployed API can silently return zero for a valid
        ``lastUpdatedDate`` range, so that server filter is not reliable.  We
        cannot use a submission-date window instead: a paper first posted
        years ago can have an update in the requested interval. Newer updates
        are scanned first to make a limited scan useful for recent periods.
        """
        query = build_keyword_query(config)
        if cancelled and cancelled():
            raise ArxivCancelled("Поиск остановлен пользователем.")
        total, page = self._page(query, 0, "lastUpdatedDate")
        if cancelled and cancelled():
            raise ArxivCancelled("Поиск остановлен пользователем.")
        if progress:
            progress(0, total)

        warnings: list[str] = []
        incomplete = False
        if total > _MAX_UPDATED_SCAN_RESULTS:
            incomplete = True
            warnings.append(
                f"По словам найдено {total} записей; API позволяет проверить не более "
                f"{_MAX_UPDATED_SCAN_RESULTS}. Поиск по дате обновления неполный; уточните слова."
            )
        if len(page) > total:
            incomplete = True
            warnings.append("Количество результатов в ответе arXiv противоречиво.")

        target = min(max(total, len(page)), _MAX_UPDATED_SCAN_RESULTS)
        seen: set[str] = set()
        results: list[Paper] = []
        previous_timestamp: datetime | None = None
        offset = 0
        while offset < target:
            if cancelled and cancelled():
                raise ArxivCancelled("Поиск остановлен пользователем.")
            if not page:
                incomplete = True
                warnings.append("API arXiv вернул неполную страницу результатов.")
                break
            if len(page) > self.page_size:
                incomplete = True
                warnings.append("API arXiv вернул слишком много записей на странице.")
                page = page[: self.page_size]
            examined = 0
            for paper in page:
                if offset + examined >= target:
                    break
                examined += 1
                stamp = _parse_timestamp(paper.updated)
                if previous_timestamp is not None and stamp > previous_timestamp:
                    incomplete = True
                    warnings.append(
                        "Сортировка по дате обновления в ответе arXiv нестабильна; "
                        "полнота выдачи не гарантируется."
                    )
                previous_timestamp = stamp
                if paper.arxiv_id in seen:
                    incomplete = True
                    warnings.append("В выдаче arXiv обнаружены повторы; результаты могут быть неполными.")
                    continue
                seen.add(paper.arxiv_id)
                if lower <= stamp < upper:
                    results.append(paper)
                    if config.max_results is not None and len(results) >= config.max_results:
                        if examined < len(page) or offset + len(page) < total:
                            incomplete = True
                            warnings.append("Результаты ограничены заданным количеством.")
                        break
            offset += examined
            if progress:
                progress(offset, total)
            if config.max_results is not None and len(results) >= config.max_results:
                break
            if offset >= target:
                break
            if cancelled and cancelled():
                raise ArxivCancelled("Поиск остановлен пользователем.")
            try:
                current_total, page = self._page(query, offset, "lastUpdatedDate")
            except ArxivError as exc:
                if exc.status_code == 400:
                    incomplete = True
                    warnings.append(
                        "API arXiv ограничил глубину выдачи; поиск по дате обновления "
                        "неполный. Уточните слова."
                    )
                    break
                raise
            if current_total != total:
                incomplete = True
                warnings.append("Выдача arXiv изменилась во время поиска; результаты могут быть неполными.")
                target = min(target, current_total)
        if cancelled and cancelled():
            raise ArxivCancelled("Поиск остановлен пользователем.")
        # The server's total counts *all* submission and update dates.  It is
        # not the number matching the user's date interval.
        return SearchResult(
            papers=results,
            total=len(results),
            truncated=incomplete,
            warning=" ".join(dict.fromkeys(warnings)) or None,
        )

    def search(
        self,
        config: SearchConfig,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> SearchResult:
        """Search, partition broad date intervals, and report incomplete results.

        ``total`` is exact for a completed search.  If a user limit or an
        interruption stops the search, it is an estimate from the first API
        response. ``truncated`` then prevents treating it as a complete result.
        """
        date_from, date_to = _validate_config(config)
        lower = datetime.combine(date_from, datetime_time.min, timezone.utc)
        upper = datetime.combine(date_to + timedelta(days=1), datetime_time.min, timezone.utc)
        if config.date_type == "updated":
            return self._search_updated(config, lower, upper, progress, cancelled)
        sort_by = "submittedDate" if config.date_type == "submitted" else "lastUpdatedDate"
        intervals = [(lower, upper)]
        result: list[Paper] = []
        seen: set[str] = set()
        root_total: int | None = None
        incomplete = False
        warnings: list[str] = []

        while intervals:
            if cancelled and cancelled():
                raise ArxivCancelled("Поиск остановлен пользователем.")
            start, end = intervals.pop()
            query = build_query(config, start, end)
            total, page = self._page(query, 0, sort_by)
            if cancelled and cancelled():
                raise ArxivCancelled("Поиск остановлен пользователем.")
            if root_total is None:
                root_total = total
                if progress:
                    progress(0, total)
            minutes = int((end - start).total_seconds() // 60)
            if total > _MAX_PARTITION_RESULTS and minutes > 1:
                mid = start + timedelta(minutes=minutes // 2)
                # Ranges overlap at the boundary; arXiv IDs are deduplicated.
                intervals.extend(((mid, end), (start, mid)))
                continue
            if total > _MAX_PARTITION_RESULTS:
                incomplete = True
                warnings.append(
                    "В коротком интервале слишком много результатов; уточните запрос."
                )
            if len(page) > total:
                incomplete = True
                warnings.append("Количество результатов в ответе arXiv противоречиво.")
            target = min(max(total, len(page)), _MAX_PARTITION_RESULTS)
            offset = 0
            seen_in_interval: set[str] = set()
            while offset < target:
                if cancelled and cancelled():
                    raise ArxivCancelled("Поиск остановлен пользователем.")
                if not page:
                    incomplete = True
                    warnings.append("API arXiv вернул неполную страницу результатов.")
                    break
                if len(page) > self.page_size:
                    incomplete = True
                    warnings.append("API arXiv вернул слишком много записей на странице.")
                    page = page[: self.page_size]
                for paper in page:
                    stamp = _parse_timestamp(paper.published if config.date_type == "submitted" else paper.updated)
                    # An API range ending at HH:MM may include that entire
                    # minute. The final result still uses a half-open interval.
                    if stamp < start or stamp >= end + timedelta(minutes=1):
                        incomplete = True
                        warnings.append(
                            "Дата в ответе arXiv не совпадает с фильтром; результаты могут быть неполными."
                        )
                    if not (lower <= stamp < upper):
                        continue
                    if paper.arxiv_id in seen_in_interval:
                        incomplete = True
                        warnings.append("В выдаче arXiv обнаружены повторы; результаты могут быть неполными.")
                    seen_in_interval.add(paper.arxiv_id)
                    if paper.arxiv_id in seen:
                        continue
                    seen.add(paper.arxiv_id)
                    result.append(paper)
                    if config.max_results is not None and len(result) >= config.max_results:
                        if root_total > len(result) or intervals or offset + len(page) < total:
                            incomplete = True
                            warnings.append("Результаты ограничены заданным количеством.")
                        intervals.clear()
                        break
                if progress:
                    progress(len(result), root_total or 0)
                offset += len(page)
                if config.max_results is not None and len(result) >= config.max_results:
                    break
                if offset >= target:
                    break
                current_total, page = self._page(query, offset, sort_by)
                if current_total != total:
                    incomplete = True
                    warnings.append("Выдача arXiv изменилась во время поиска; результаты могут быть неполными.")
                    target = min(target, current_total)

        if cancelled and cancelled():
            raise ArxivCancelled("Поиск остановлен пользователем.")
        total_result = max(root_total or 0, len(result)) if incomplete else len(result)
        return SearchResult(
            papers=result,
            total=total_result,
            truncated=incomplete,
            warning=" ".join(dict.fromkeys(warnings)) or None,
        )
