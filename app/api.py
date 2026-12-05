"""
api.py — Token-authenticated JSON HTTP API under /api/v1.

Agents use these endpoints instead of SSH: check health and disk space, list
converters, start and follow jobs, stop them, inspect what is already computed
and download results from the analysis backend.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import docker
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import build_info
from app import config as cfg
from app.analysis import forward
from app.auth import get_current_user_from_token
from app.converters import FormError, dat_parquet_profiles
from app.data_indexer_client import list_abstec_output_structure_async, list_tecsuite_output_structure_async
from app.database import get_db
from app.jobs import ConverterAccessDenied, JobLaunchFailed, stop_job_by_id, submit_job
from app.models import JobEvent, JobRun, User
from app.registry import CONVERTERS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["api"])

_HEALTH_TIMEOUT_SEC = 2.0
_LOG_LINES_DEFAULT = 500
_LOG_LINES_MAX = 20000
_DETAIL_LOG_LINES = 50
_LIST_LIMIT_DEFAULT = 50
_LIST_LIMIT_MAX = 500


class JobCreate(BaseModel):
    """Request body for POST /api/v1/jobs."""

    converter: str
    params: dict[str, Any] = Field(default_factory=dict)
    auto_remove: bool = False


# ─────────────────────────────────────────────────────────────────────────────
# Event payload parsing
# ─────────────────────────────────────────────────────────────────────────────


def _event_text(payload_xml: str) -> str:
    try:
        root = ET.fromstring(payload_xml)  # noqa: S314
    except ET.ParseError:
        return ""
    node = root.find("message")
    return (node.text or "").strip() if node is not None and node.text else ""


def _event_int(payload_xml: str) -> int | None:
    try:
        root = ET.fromstring(payload_xml)  # noqa: S314
    except ET.ParseError:
        return None
    node = root.find("value")
    if node is None or node.text is None:
        return None
    try:
        return int(node.text)
    except ValueError:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Serialization helpers
# ─────────────────────────────────────────────────────────────────────────────


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _latest_progress(db: Session, job_id: int) -> int | None:
    row = (
        db.query(JobEvent.payload_xml)
        .filter(JobEvent.job_id == job_id, JobEvent.event_type == "progress")
        .order_by(JobEvent.id.desc())
        .limit(1)
        .scalar()
    )
    return _event_int(row) if row is not None else None


def _job_errors(db: Session, job_id: int) -> list[str]:
    rows = (
        db.query(JobEvent.payload_xml)
        .filter(JobEvent.job_id == job_id, JobEvent.event_type == "job_error")
        .order_by(JobEvent.id.asc())
        .all()
    )
    errors: list[str] = []
    for (payload,) in rows:
        text = _event_text(payload)
        if text:
            errors.append(text)
    return errors


def _job_log_lines(db: Session, job_id: int, limit: int) -> list[str]:
    rows = (
        db.query(JobEvent.payload_xml)
        .filter(JobEvent.job_id == job_id, JobEvent.event_type == "log")
        .order_by(JobEvent.id.desc())
        .limit(limit)
        .all()
    )
    return list(reversed([_event_text(payload) for (payload,) in rows]))


def _job_payload(db: Session, job: JobRun, include_log: bool) -> dict[str, Any]:
    owner = db.query(User).filter(User.id == job.user_id).first()
    payload: dict[str, Any] = {
        "id": job.id,
        "converter": job.converter,
        "status": job.status,
        "exit_code": job.exit_code,
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "owner": owner.username if owner is not None else None,
        "params": job.flags,
        "input_note": job.rinex_path,
        "output_path": job.output_path,
        "progress_percent": _latest_progress(db, job.id),
        "errors": _job_errors(db, job.id),
        "links": {"self": f"/api/v1/jobs/{job.id}", "log": f"/api/v1/jobs/{job.id}/log"},
    }
    if include_log:
        payload["log"] = _job_log_lines(db, job.id, _DETAIL_LOG_LINES)
    return payload


def _job_for_user(db: Session, current_user: User, job_id: int) -> JobRun:
    job = db.query(JobRun).filter(JobRun.id == job_id).first()
    if job is None or (not current_user.is_admin and job.user_id != current_user.id):
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _job_year(flags: dict[str, Any]) -> str | None:
    raw = str(flags.get("year", "") or "").strip()
    if raw:
        return raw.split(",")[0].strip() or None
    subpath = str(flags.get("root_subpath", "") or "").strip().replace("\\", "/").strip("/")
    match = re.match(r"^(\d{4})", subpath)
    return match.group(1) if match else None


def _job_site(flags: dict[str, Any]) -> str:
    return str(flags.get("site", "") or "")


# ─────────────────────────────────────────────────────────────────────────────
# Converter parameter listing
# ─────────────────────────────────────────────────────────────────────────────

_EXTRA_PARAMS: dict[str, list[dict[str, Any]]] = {
    "tec-suite": [
        {
            "key": "root_subpath",
            "type": "text",
            "default": "",
            "required": True,
            "help": "Year/day folder under the RINEX root, e.g. /2026_original/060",
        }
    ],
    "dat-parquet-handler": [
        {
            "key": "root_subpath",
            "type": "text",
            "default": "",
            "required": False,
            "help": "Optional year/day folder filter, e.g. /2026/060",
        },
        {
            "key": "dataset_profile",
            "type": "select",
            "default": "tecsuite",
            "required": True,
            "options": [
                {"value": key, "label": profile["label"]}
                for key, profile in dat_parquet_profiles("dat-to-parquet").items()
            ],
            "help": "Env-backed source/destination dataset profile",
        },
    ],
}


def _flag_param(flag: dict[str, Any]) -> dict[str, Any]:
    options = flag.get("options")
    return {
        "key": str(flag.get("long", "")).lstrip("-").replace("-", "_"),
        "type": flag.get("type", "text"),
        "default": flag.get("default", ""),
        "required": bool(flag.get("required", False)),
        "help": flag.get("help", ""),
        "options": [{"value": value, "label": label} for value, label in options] if options else None,
    }


def _converter_params(name: str, conv: dict[str, Any]) -> list[dict[str, Any]]:
    params = [_flag_param(flag) for flag in conv.get("flags", [])]
    params.extend(_EXTRA_PARAMS.get(name, []))
    return params


# ─────────────────────────────────────────────────────────────────────────────
# Health probes and disk usage
# ─────────────────────────────────────────────────────────────────────────────


def _docker_ping() -> tuple[bool, str | None]:
    try:
        client = docker.from_env()
        client.ping()
        return True, None
    except Exception as exc:
        return False, str(exc)


async def _indexer_health() -> tuple[bool, str | None]:
    url = cfg.DATA_INDEXER_URL.strip().rstrip("/")
    if not url:
        return False, "not configured"
    try:
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_SEC, trust_env=False) as client:
            response = await client.get(f"{url}/health")
        if response.status_code < 400:
            return True, None
        return False, f"HTTP {response.status_code}"
    except Exception as exc:
        return False, str(exc)


async def _analysis_health() -> tuple[bool, str | None]:
    url = cfg.ANALYSIS_API_BASE_URL.strip().rstrip("/")
    if not url:
        return False, "not configured"
    try:
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_SEC, trust_env=False) as client:
            response = await client.get(f"{url}/")
        if response.status_code < 500:
            return True, None
        return False, f"HTTP {response.status_code}"
    except Exception as exc:
        return False, str(exc)


def _hub_data_dir() -> str | None:
    url = cfg.DATABASE_URL
    if not url.startswith("sqlite:///"):
        return None
    db_file = url[len("sqlite:///") :]
    if not db_file or db_file == ":memory:":
        return None
    parent = str(Path(db_file).parent)
    return parent if parent not in ("", ".") else None


def _disk_entry(name: str, container_path: str, host_path: str) -> dict[str, Any] | None:
    if not container_path or not os.path.isdir(container_path):
        return None
    try:
        total, used, free = shutil.disk_usage(container_path)
    except OSError:
        return None
    free_percent = (free / total * 100.0) if total > 0 else 0.0
    return {
        "name": name,
        "container_path": container_path,
        "host_path": host_path,
        "total": total,
        "used": used,
        "free": free,
        "free_percent": round(free_percent, 2),
        "low": free_percent < 10.0,
    }


def _disks() -> list[dict[str, Any]]:
    roots = [
        ("rinex", cfg.RINEX_DATA_PATH_CONTAINER, cfg.RINEX_DATA_PATH_HOST),
        ("tecsuite_dat", cfg.TECSUITE_OUT_DAT_DATA_PATH_CONTAINER, cfg.TECSUITE_OUT_DAT_DATA_PATH_HOST),
        ("abstec_native", cfg.ABSTEC_NATIVE_OUTPUT_DATA_PATH_CONTAINER, cfg.ABSTEC_NATIVE_OUTPUT_DATA_PATH_HOST),
        ("abstec_legacy", cfg.ABSTEC_OUTPUT_DATA_PATH_CONTAINER, cfg.ABSTEC_OUTPUT_DATA_PATH_HOST),
        (
            "parquet_tecsuite",
            cfg.PARQUET_OUTPUT_TECSUITE_DATA_PATH_CONTAINER,
            cfg.PARQUET_OUTPUT_TECSUITE_DATA_PATH_HOST,
        ),
        (
            "parquet_abstec",
            cfg.PARQUET_OUTPUT_ABSTEC_DATA_PATH_CONTAINER,
            cfg.PARQUET_OUTPUT_ABSTEC_DATA_PATH_HOST,
        ),
        ("tec_variations", cfg.TEC_VARIATIONS_OUTPUT_DATA_PATH_CONTAINER, cfg.TEC_VARIATIONS_OUTPUT_DATA_PATH_HOST),
    ]
    hub_dir = _hub_data_dir()
    if hub_dir:
        roots.append(("hub_data", hub_dir, hub_dir))
    entries: list[dict[str, Any]] = []
    for name, container_path, host_path in roots:
        entry = _disk_entry(name, container_path, host_path)
        if entry is not None:
            entries.append(entry)
    return entries


# ─────────────────────────────────────────────────────────────────────────────
# Availability
# ─────────────────────────────────────────────────────────────────────────────


def _scan_root(container: str, host: str) -> str:
    return container.strip() or host.strip()


def _leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _parse_days(raw: str | None, year: int) -> list[str]:
    if not raw or not str(raw).strip():
        return [f"{day:03d}" for day in range(1, 367 if _leap_year(year) else 366)]
    days: set[int] = set()
    try:
        for part in str(raw).split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                lo_text, _, hi_text = part.partition("-")
                lo, hi = int(lo_text), int(hi_text)
                if lo > hi:
                    lo, hi = hi, lo
                days.update(range(lo, hi + 1))
            else:
                days.add(int(part))
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Days must be day numbers or an inclusive range, e.g. 060-090"
        ) from exc
    if not days:
        raise HTTPException(status_code=400, detail="No valid days requested")
    return sorted(f"{day:03d}" for day in days)


def _has_site(tree: list[dict[str, Any]], year: str, day: str, station: str) -> bool:
    target = station.strip().lower()
    for year_item in tree:
        if str(year_item.get("year", "")) != year:
            continue
        for day_item in year_item.get("days", []) or []:
            if not isinstance(day_item, dict):
                continue
            if str(day_item.get("day", "")).zfill(3) != day:
                continue
            if any(str(site).lower().startswith(target) for site in day_item.get("sites", [])):
                return True
    return False


def _extract_days(payload: Any) -> set[str]:
    if isinstance(payload, dict):
        for key in ("days", "available_days", "day"):
            if key in payload:
                payload = payload[key]
                break
        else:
            return set()
    if not isinstance(payload, list):
        return set()
    days: set[str] = set()
    for item in payload:
        if isinstance(item, (int, str)):
            days.add(str(item).zfill(3))
        elif isinstance(item, dict):
            for key in ("day", "doy"):
                if key in item:
                    days.add(str(item[key]).zfill(3))
                    break
    return days


async def _analysis_days(station: str, year: str) -> set[str] | None:
    base = cfg.ANALYSIS_API_BASE_URL.strip().rstrip("/")
    if not base:
        return None
    url = f"{base}/absoltec/days?year={quote(year)}&station={quote(station)}"
    try:
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_SEC, trust_env=False) as client:
            response = await client.get(url)
        response.raise_for_status()
        return _extract_days(response.json())
    except Exception as exc:
        logger.warning("Analysis backend /absoltec/days failed: %s", exc)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/health")
async def health(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """Service health: version, Docker, running jobs, dependencies and disk usage."""
    docker_ok, docker_err = await asyncio.to_thread(_docker_ping)
    indexer_ok, indexer_err = await _indexer_health()
    analysis_ok, analysis_err = await _analysis_health()
    running_jobs = db.query(JobRun).filter(JobRun.status == "running").count()
    disks = await asyncio.to_thread(_disks)
    return {
        "version": build_info.BUILD_INFO.version,
        "docker": {"reachable": docker_ok, "error": docker_err},
        "running_jobs": running_jobs,
        "data_indexer": {"reachable": indexer_ok, "error": indexer_err},
        "analysis_backend": {"reachable": analysis_ok, "error": analysis_err},
        "disks": disks,
    }


@router.get("/converters")
async def list_converters(current_user: User = Depends(get_current_user_from_token)):
    """Converters this user may run, with the parameters the API accepts."""
    items = []
    for name, conv in CONVERTERS.items():
        if not current_user.can_access_converter(name):
            continue
        items.append(
            {
                "name": name,
                "label": conv.get("label", name),
                "description": conv.get("description", ""),
                "params": _converter_params(name, conv),
            }
        )
    return {"converters": items}


@router.post("/jobs", status_code=201)
async def create_job(
    payload: JobCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """Start a converter job. Params use the same keys as the web form."""
    params = {str(key): value for key, value in payload.params.items()}
    try:
        submission = await submit_job(db, current_user, payload.converter, params, payload.auto_remove, request=request)
    except FormError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc.message)) from exc
    except ConverterAccessDenied:
        raise HTTPException(status_code=403, detail="Access denied") from None
    except JobLaunchFailed as exc:
        return JSONResponse(status_code=502, content={"detail": f"Docker error: {exc.message}", "job_id": exc.job_id})
    return _job_payload(db, submission.job, include_log=False)


@router.get("/jobs")
async def list_jobs(
    converter: str | None = None,
    status: str | None = None,
    station: str | None = None,
    year: str | None = None,
    limit: int = _LIST_LIMIT_DEFAULT,
    offset: int = 0,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """List jobs with the same visibility as /history."""
    query = db.query(JobRun)
    if not current_user.is_admin:
        query = query.filter(JobRun.user_id == current_user.id)
    if converter:
        query = query.filter(JobRun.converter == converter)
    if status:
        query = query.filter(JobRun.status == status)
    jobs = query.order_by(JobRun.started_at.desc()).all()
    if station:
        needle = station.lower()
        jobs = [job for job in jobs if needle in _job_site(job.flags).lower()]
    if year:
        jobs = [job for job in jobs if _job_year(job.flags) == year]
    total = len(jobs)
    limit = min(max(limit, 1), _LIST_LIMIT_MAX)
    offset = max(offset, 0)
    page = jobs[offset : offset + limit]
    return {"items": [_job_payload(db, job, include_log=False) for job in page], "total": total}


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """One job: status, params, progress, errors and the last log lines."""
    job = _job_for_user(db, current_user, job_id)
    return _job_payload(db, job, include_log=True)


@router.get("/jobs/{job_id}/log")
async def job_log(
    job_id: int,
    tail: int = _LOG_LINES_DEFAULT,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """The job log as text/plain, newest lines last."""
    job = _job_for_user(db, current_user, job_id)
    tail = min(max(tail, 1), _LOG_LINES_MAX)
    lines = _job_log_lines(db, job.id, tail)
    return PlainTextResponse("\n".join(lines) + "\n")


@router.post("/jobs/{job_id}/stop")
async def stop_job(
    job_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """Stop a running job, with the same rules as the HTML stop."""
    job = await stop_job_by_id(db, current_user, job_id)
    return _job_payload(db, job, include_log=False)


@router.get("/availability")
async def availability(
    station: str,
    year: str,
    days: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_from_token),
):
    """Per-day booleans of what is already computed for a station and year."""
    if not re.fullmatch(r"\d{4}", year):
        raise HTTPException(status_code=400, detail="Year must be a four-digit number")
    if not station.strip():
        raise HTTPException(status_code=400, detail="Station is required")
    if len(station.strip()) < 4:
        raise HTTPException(status_code=400, detail="Station must be a code of at least 4 characters, such as yosh")

    day_list = _parse_days(days, int(year))
    result: dict[str, dict[str, bool | None]] = {
        day: {"tecsuite_dat": False, "abstec_native": False, "abstec_legacy": False, "abstec_parquet": None}
        for day in day_list
    }
    warnings: list[str] = []

    if not cfg.DATA_INDEXER_URL.strip():
        warnings.append("Data indexer is not configured")
        for entry in result.values():
            entry["tecsuite_dat"] = None
            entry["abstec_native"] = None
            entry["abstec_legacy"] = None
    else:
        indexer_ok, indexer_err = await _indexer_health()
        if not indexer_ok:
            warnings.append(f"Data indexer is unreachable: {indexer_err}")
            for entry in result.values():
                entry["tecsuite_dat"] = None
                entry["abstec_native"] = None
                entry["abstec_legacy"] = None
        else:
            tec_tree = await list_tecsuite_output_structure_async(
                _scan_root(cfg.TECSUITE_OUT_DAT_DATA_PATH_CONTAINER, cfg.TECSUITE_OUT_DAT_DATA_PATH_HOST)
            )
            native_tree = await list_abstec_output_structure_async(
                _scan_root(cfg.ABSTEC_NATIVE_OUTPUT_DATA_PATH_CONTAINER, cfg.ABSTEC_NATIVE_OUTPUT_DATA_PATH_HOST)
            )
            legacy_tree = await list_abstec_output_structure_async(
                _scan_root(cfg.ABSTEC_OUTPUT_DATA_PATH_CONTAINER, cfg.ABSTEC_OUTPUT_DATA_PATH_HOST)
            )
            for day in day_list:
                result[day]["tecsuite_dat"] = _has_site(tec_tree, year, day, station)
                result[day]["abstec_native"] = _has_site(native_tree, year, day, station)
                result[day]["abstec_legacy"] = _has_site(legacy_tree, year, day, station)

    parquet_days = await _analysis_days(station, year)
    if parquet_days is None:
        warnings.append("Analysis backend is unreachable")
    else:
        for day in day_list:
            result[day]["abstec_parquet"] = day in parquet_days

    return {"station": station, "year": year, "days": result, "warnings": warnings}


@router.get("/analysis/{api_path:path}")
async def analysis_data(
    api_path: str,
    request: Request,
    current_user: User = Depends(get_current_user_from_token),
) -> Response:
    """Read data from the analysis backend, as the Analysis page does; format=csv or xlsx selects a file."""
    if not (current_user.is_admin or current_user.can_access_page("analysis")):
        raise HTTPException(status_code=403, detail="Analysis access denied")
    return await forward(api_path, request)
