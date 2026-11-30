"""Local-only web interface and JSON API."""

from __future__ import annotations

import ipaddress
import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .arxiv_client import ArxivClient, SearchConfig, subject_catalog, validate_categories
from .jobs import JobManager

PACKAGE_DIR = Path(__file__).resolve().parent


class SearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keywords: list[str] = Field(min_length=1, max_length=30)
    fields: list[Literal["title", "abstract", "all"]] = Field(min_length=1, max_length=2)
    match: Literal["any", "all"]
    date_from: date
    date_to: date
    date_type: Literal["submitted", "updated"]
    max_results: int | None = Field(default=None, ge=1, le=1_000_000)
    categories: list[str] = Field(default_factory=list)

    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        cleaned = [item.strip() for item in values]
        if any(not item or len(item) > 200 or "\x00" in item for item in cleaned):
            raise ValueError("Укажите непустые ключевые слова длиной до 200 символов.")
        return list(dict.fromkeys(cleaned))

    @field_validator("categories")
    @classmethod
    def clean_categories(cls, values: list[str]) -> list[str]:
        return validate_categories(values)

    @model_validator(mode="after")
    def check_parameters(self) -> "SearchBody":
        if self.date_to < self.date_from:
            raise ValueError("Конечная дата должна быть не раньше начальной.")
        if len(set(self.fields)) != len(self.fields) or ("all" in self.fields and len(self.fields) != 1):
            raise ValueError("Выберите отдельные поля или все поля метаданных.")
        return self


class DownloadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search_id: str = Field(min_length=1, max_length=100)
    output_dir: str = Field(min_length=1, max_length=4096)

    @field_validator("output_dir")
    @classmethod
    def valid_directory(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("Укажите путь к папке.")
        return value


class LocalOnlyMiddleware(BaseHTTPMiddleware):
    """Reject remote, cross-origin and DNS-rebinding requests before routing."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        peer = request.client.host if request.client else ""
        try:
            local_peer = ipaddress.ip_address(peer).is_loopback
        except ValueError:
            local_peer = False
        host = request.headers.get("host", "")
        try:
            target = urlsplit("//" + host)
            target_host = target.hostname
            target_port = target.port or (443 if request.url.scheme == "https" else 80)
        except ValueError:
            target_host, target_port = None, None
        if not local_peer or target_host not in {"localhost", "127.0.0.1", "::1"}:
            return JSONResponse({"detail": "Доступ разрешён только с этого компьютера."}, status_code=403)
        origin = request.headers.get("origin")
        if origin:
            try:
                parsed = urlsplit(origin)
                origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                valid_origin = (
                    parsed.scheme in {"http", "https"} and parsed.scheme == request.url.scheme
                    and parsed.hostname == target_host and origin_port == target_port
                    and not parsed.username and not parsed.password and not parsed.path
                    and not parsed.query and not parsed.fragment
                )
            except ValueError:
                valid_origin = False
            if not valid_origin:
                return JSONResponse({"detail": "Запрос с другого сайта отклонён."}, status_code=403)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return JSONResponse({"detail": "Требуется запрос в формате JSON."}, status_code=415)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response


async def _json_body(request: Request) -> Any:
    # All expected requests are small. Limit even chunked bodies, not just the
    # Content-Length header, before attempting JSON parsing.
    import json

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 64 * 1024:
            raise ValueError("Запрос слишком большой.")
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Не удалось прочитать JSON-запрос.") from None


def _validation_error(exc: ValidationError) -> str:
    error = exc.errors()[0]
    location = ".".join(str(part) for part in error["loc"])
    details = str(error["msg"]).removeprefix("Value error, ")
    if error["type"] in {"date_from_datetime_parsing", "date_parsing", "date_from_datetime_inexact"}:
        details = "Укажите дату в формате ГГГГ-ММ-ДД."
    elif error["type"] in {"missing", "literal_error", "int_parsing", "greater_than_equal", "less_than_equal", "too_long", "too_short"}:
        details = "Проверьте значение этого поля."
    return f"{location}: {details}" if location else details


async def index(request: Request) -> Response:
    return FileResponse(PACKAGE_DIR / "templates" / "index.html", media_type="text/html")


async def list_subjects(request: Request) -> Response:
    return JSONResponse({"groups": subject_catalog()["groups"]})


async def search(request: Request) -> Response:
    try:
        data = SearchBody.model_validate(await _json_body(request))
        config = SearchConfig(**data.model_dump())
    except ValidationError as exc:
        return JSONResponse({"detail": _validation_error(exc)}, status_code=422)
    except (TypeError, ValueError) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    return JSONResponse({"job_id": request.app.state.manager.start_search(config)}, status_code=202)


async def download(request: Request) -> Response:
    try:
        data = DownloadBody.model_validate(await _json_body(request))
        job_id = request.app.state.manager.start_download(data.search_id, data.output_dir)
    except ValidationError as exc:
        return JSONResponse({"detail": _validation_error(exc)}, status_code=422)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except KeyError as exc:
        return JSONResponse({"detail": str(exc.args[0])}, status_code=404)
    return JSONResponse({"job_id": job_id}, status_code=202)


async def get_job(request: Request) -> Response:
    job = request.app.state.manager.store.get_job(request.path_params["job_id"])
    return JSONResponse(job) if job else JSONResponse({"detail": "Задание не найдено."}, status_code=404)


async def list_jobs(request: Request) -> Response:
    return JSONResponse({"jobs": request.app.state.manager.store.list_jobs()})


async def cancel_job(request: Request) -> Response:
    try:
        await _json_body(request)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    if not request.app.state.manager.cancel(request.path_params["job_id"]):
        return JSONResponse({"detail": "Задание не найдено или уже завершено."}, status_code=404)
    return JSONResponse({"ok": True})


def _state_directory() -> Path:
    explicit = os.environ.get("ARXIV_DOWNLOADER_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".local" / "state") / "arxiv-downloader"


def create_app(state_dir: Path | None = None, client: ArxivClient | None = None) -> Starlette:
    @asynccontextmanager
    async def lifespan(application: Starlette):
        application.state.manager = JobManager(state_dir or _state_directory(), client=client)
        try:
            yield
        finally:
            application.state.manager.close()

    routes = [
        Route("/", index),
        Route("/api/subjects", list_subjects),
        Route("/api/search", search, methods=["POST"]),
        Route("/api/download", download, methods=["POST"]),
        Route("/api/jobs", list_jobs),
        Route("/api/jobs/{job_id}", get_job),
        Route("/api/jobs/{job_id}/cancel", cancel_job, methods=["POST"]),
        Mount("/static", app=StaticFiles(directory=PACKAGE_DIR / "static", check_dir=False), name="static"),
    ]
    application = Starlette(routes=routes, lifespan=lifespan)
    application.add_middleware(LocalOnlyMiddleware)
    return application


app = create_app()
