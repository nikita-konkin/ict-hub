"""Tests for the token-authenticated HTTP API and the API-token account page."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from app.auth import generate_token, hash_token
from app.job_runtime import xml_payload
from app.models import ApiToken, AuditLog, JobEvent, JobRun, User


@pytest.fixture(autouse=True)
def converter_env_roots(monkeypatch):
    """Point the converter environment paths at throwaway hosts for these tests."""
    from app import config as cfg

    monkeypatch.setattr(cfg, "RINEX_DATA_PATH_HOST", "/data/rinex")
    monkeypatch.setattr(cfg, "TECSUITE_OUT_DAT_DATA_PATH_HOST", "/data/tecs-out")
    monkeypatch.setattr(cfg, "ABSTEC_OUTPUT_DATA_PATH_HOST", "/data/abstec-out")
    monkeypatch.setattr(cfg, "ABSTEC_NATIVE_OUTPUT_DATA_PATH_HOST", "/data/abstec-native-out")
    monkeypatch.setattr(cfg, "PARQUET_OUTPUT_TECSUITE_DATA_PATH_HOST", "/data/tecsuite-parquet")
    monkeypatch.setattr(cfg, "PARQUET_OUTPUT_ABSTEC_DATA_PATH_HOST", "/data/abstec-parquet")


def _make_token(db, user, name="test-token") -> str:
    token, token_hash, prefix = generate_token()
    db.add(ApiToken(user_id=user.id, name=name, token_hash=token_hash, prefix=prefix))
    db.commit()
    return token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestTokenStorageAndAuth:
    def test_only_hash_stored_and_token_shown_once(self, operator_client, operator_user, db):
        response = operator_client.post("/account/tokens", data={"name": "agent-yosh"}, follow_redirects=False)
        assert response.status_code == 200
        import re

        match = re.search(r'id="new-token"[^>]*>([^<]+)<', response.text)
        assert match, "new token was not shown"
        plaintext = match.group(1).strip()
        assert plaintext.startswith("ict_")

        row = db.query(ApiToken).filter(ApiToken.user_id == operator_user.id).first()
        assert row is not None
        assert row.token_hash == hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
        assert row.token_hash != plaintext
        assert row.name == "agent-yosh"
        assert row.prefix == plaintext[:12]

        listing = operator_client.get("/account/tokens")
        assert plaintext not in listing.text
        assert row.prefix in listing.text

    def test_token_listed_with_prefix_not_plaintext(self, operator_client, operator_user, db):
        token, token_hash, prefix = generate_token()
        db.add(ApiToken(user_id=operator_user.id, name="agent", token_hash=token_hash, prefix=prefix))
        db.commit()
        response = operator_client.get("/account/tokens")
        assert response.status_code == 200
        assert token not in response.text
        assert prefix in response.text

    def test_401_for_missing_token(self, client):
        response = client.get("/api/v1/health")
        assert response.status_code == 401
        assert response.headers.get("www-authenticate") == "Bearer"
        assert "detail" in response.json()

    def test_401_for_malformed_token(self, client):
        response = client.get("/api/v1/health", headers={"Authorization": "ict_not-a-bearer"})
        assert response.status_code == 401

    def test_401_for_unknown_token(self, client):
        response = client.get("/api/v1/health", headers={"Authorization": "Bearer ict_unknown-token"})
        assert response.status_code == 401

    def test_401_for_revoked_token(self, client, operator_user, db):
        token, token_hash, prefix = generate_token()
        db.add(
            ApiToken(
                user_id=operator_user.id,
                name="revoked",
                token_hash=token_hash,
                prefix=prefix,
                revoked_at=datetime.now(UTC),
            )
        )
        db.commit()
        response = client.get("/api/v1/health", headers=_auth(token))
        assert response.status_code == 401

    def test_401_for_inactive_user(self, client, inactive_user, db):
        token = _make_token(db, inactive_user)
        response = client.get("/api/v1/health", headers=_auth(token))
        assert response.status_code == 401

    def test_api_rejects_session_cookie_without_token(self, operator_client):
        response = operator_client.get("/api/v1/health")
        assert response.status_code == 401

    def test_last_used_at_is_touched(self, client, operator_user, db):
        token, token_hash, prefix = generate_token()
        row = ApiToken(user_id=operator_user.id, name="t", token_hash=token_hash, prefix=prefix)
        db.add(row)
        db.commit()
        db.refresh(row)
        assert row.last_used_at is None
        client.get("/api/v1/health", headers=_auth(token))
        db.refresh(row)
        assert row.last_used_at is not None

    def test_token_page_lists_and_revokes(self, operator_client, operator_user, db):
        _token, token_hash, prefix = generate_token()
        row = ApiToken(user_id=operator_user.id, name="agent", token_hash=token_hash, prefix=prefix)
        db.add(row)
        db.commit()
        db.refresh(row)

        listing = operator_client.get("/account/tokens")
        assert listing.status_code == 200
        assert "agent" in listing.text

        revoke = operator_client.post(f"/account/tokens/{row.id}/revoke", follow_redirects=False)
        assert revoke.status_code == 302
        db.refresh(row)
        assert row.revoked_at is not None

    def test_token_create_and_revoke_are_audited(self, operator_client, operator_user, db):
        operator_client.post("/account/tokens", data={"name": "agent"}, follow_redirects=False)
        created = db.query(AuditLog).filter(AuditLog.action == "token.create").first()
        assert created is not None
        assert created.target == "agent"

        row = db.query(ApiToken).filter(ApiToken.user_id == operator_user.id).first()
        operator_client.post(f"/account/tokens/{row.id}/revoke", follow_redirects=False)
        revoked = db.query(AuditLog).filter(AuditLog.action == "token.revoke").first()
        assert revoked is not None

    def test_token_requires_name(self, operator_client, operator_user, db):
        response = operator_client.post("/account/tokens", data={"name": "   "}, follow_redirects=False)
        assert response.status_code == 400
        assert db.query(ApiToken).filter(ApiToken.user_id == operator_user.id).count() == 0


class TestJobEndpoints:
    def test_403_for_converter_not_allowed(self, client, db):
        user = User(
            username="restricted",
            hashed_pw="x",
            role="operator",
            permissions_json=json.dumps(
                {"pages": {"analysis": True}, "converters": {"tec-suite": False, "abstec-native": False}}
            ),
        )
        db.add(user)
        db.commit()
        token = _make_token(db, user)
        response = client.post(
            "/api/v1/jobs",
            json={"converter": "tec-suite", "params": {"root_subpath": "/2026_original/001"}},
            headers=_auth(token),
        )
        assert response.status_code == 403

    def test_validation_error_returns_400(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        response = client.post(
            "/api/v1/jobs", json={"converter": "tec-suite", "params": {"root_subpath": ""}}, headers=_auth(token)
        )
        assert response.status_code == 400
        assert "detail" in response.json()

    def test_unknown_converter_returns_400(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        response = client.post("/api/v1/jobs", json={"converter": "nope", "params": {}}, headers=_auth(token))
        assert response.status_code == 400

    def test_docker_failure_returns_502_with_job_id(self, client, operator_user, db):
        import docker.errors

        token = _make_token(db, operator_user)
        with patch("app.jobs.start_container", side_effect=docker.errors.DockerException("daemon down")):
            response = client.post(
                "/api/v1/jobs",
                json={"converter": "tec-suite", "params": {"root_subpath": "/2026_original/001"}},
                headers=_auth(token),
            )
        assert response.status_code == 502
        body = response.json()
        assert "job_id" in body
        assert "daemon down" in body["detail"]

    def test_job_submission_matches_html_form_flags(self, client, operator_client, operator_user, db):
        token = _make_token(db, operator_user)
        with patch("app.jobs.start_container", return_value="container_api"):
            api_response = client.post(
                "/api/v1/jobs",
                json={
                    "converter": "tec-suite",
                    "params": {"root_subpath": "/2026_original/001", "jobs": "4", "verbose": True, "cleanup": True},
                },
                headers=_auth(token),
            )
        assert api_response.status_code == 201

        with patch("app.jobs.start_container", return_value="container_html"):
            operator_client.post(
                "/jobs/start",
                data={
                    "converter_name": "tec-suite",
                    "root_subpath": "/2026_original/001",
                    "jobs": "4",
                    "verbose": "on",
                    "cleanup": "on",
                },
                follow_redirects=False,
            )

        jobs = db.query(JobRun).order_by(JobRun.id.asc()).all()
        assert len(jobs) == 2
        api_flags = json.loads(jobs[0].flags_json)
        html_flags = json.loads(jobs[1].flags_json)
        assert api_flags == html_flags
        assert api_flags["root"] == "/data/rinex"

    def test_job_detail_includes_errors_and_log_tail(self, client, operator_user, completed_job, db):
        db.add(
            JobEvent(
                job_id=completed_job.id,
                event_type="job_error",
                payload_xml=xml_payload("job_error", message="station failed"),
            )
        )
        db.add(
            JobEvent(
                job_id=completed_job.id,
                event_type="log",
                payload_xml=xml_payload("log", message="line one", level="info"),
            )
        )
        db.add(
            JobEvent(
                job_id=completed_job.id,
                event_type="log",
                payload_xml=xml_payload("log", message="line two", level="info"),
            )
        )
        db.add(JobEvent(job_id=completed_job.id, event_type="progress", payload_xml=xml_payload("progress", value=42)))
        db.commit()

        token = _make_token(db, operator_user)
        response = client.get(f"/api/v1/jobs/{completed_job.id}", headers=_auth(token))
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == completed_job.id
        assert body["owner"] == "test_operator"
        assert body["errors"] == ["station failed"]
        assert body["progress_percent"] == 42
        assert body["log"] == ["line one", "line two"]
        assert body["links"]["self"] == f"/api/v1/jobs/{completed_job.id}"

    def test_job_detail_404_for_other_users_job(self, client, operator_user, admin_user, db):
        other = JobRun(user_id=admin_user.id, converter="tec-suite", flags_json="{}", status="success")
        db.add(other)
        db.commit()
        token = _make_token(db, operator_user)
        response = client.get(f"/api/v1/jobs/{other.id}", headers=_auth(token))
        assert response.status_code == 404

    def test_list_filters_and_visibility(self, client, operator_user, admin_user, db):
        j1 = JobRun(
            user_id=operator_user.id,
            converter="abstec-native",
            status="success",
            flags_json=json.dumps({"site": "yosh", "year": "2023"}),
        )
        j2 = JobRun(
            user_id=operator_user.id,
            converter="tec-suite",
            status="running",
            flags_json=json.dumps({"root_subpath": "/2023_original/060"}),
        )
        j3 = JobRun(
            user_id=admin_user.id,
            converter="abstec-native",
            status="success",
            flags_json=json.dumps({"site": "yosh", "year": "2023"}),
        )
        db.add_all([j1, j2, j3])
        db.commit()

        op_token = _make_token(db, operator_user)
        assert client.get("/api/v1/jobs", headers=_auth(op_token)).json()["total"] == 2

        station = client.get("/api/v1/jobs?station=YOSH", headers=_auth(op_token)).json()
        assert station["total"] == 1
        assert station["items"][0]["id"] == j1.id

        year = client.get("/api/v1/jobs?year=2023", headers=_auth(op_token)).json()
        assert year["total"] == 2

        status = client.get("/api/v1/jobs?status=running", headers=_auth(op_token)).json()
        assert status["total"] == 1
        assert status["items"][0]["id"] == j2.id

        admin_token = _make_token(db, admin_user)
        assert client.get("/api/v1/jobs", headers=_auth(admin_token)).json()["total"] == 3

    def test_list_clamps_limit(self, client, operator_user, db):
        for _ in range(3):
            db.add(JobRun(user_id=operator_user.id, converter="tec-suite", flags_json="{}", status="success"))
        db.commit()
        token = _make_token(db, operator_user)
        response = client.get("/api/v1/jobs?limit=999999", headers=_auth(token))
        assert response.status_code == 200
        assert len(response.json()["items"]) == 3

    def test_log_endpoint_returns_text(self, client, operator_user, completed_job, db):
        db.add(
            JobEvent(
                job_id=completed_job.id, event_type="log", payload_xml=xml_payload("log", message="hello", level="info")
            )
        )
        db.commit()
        token = _make_token(db, operator_user)
        response = client.get(f"/api/v1/jobs/{completed_job.id}/log", headers=_auth(token))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert response.text == "hello\n"

    def test_stop_works(self, client, operator_user, completed_job, db):
        completed_job.status = "running"
        completed_job.container_id = "abc123def456"
        db.commit()
        token = _make_token(db, operator_user)
        with patch("app.jobs.stop_container") as mock_stop:
            response = client.post(f"/api/v1/jobs/{completed_job.id}/stop", headers=_auth(token))
        assert response.status_code == 200
        mock_stop.assert_called_once_with("abc123def456")
        db.refresh(completed_job)
        assert completed_job.status == "stopped"


class TestHealth:
    def test_health_reports_disks_for_temp_dirs(self, client, operator_user, db, monkeypatch, tmp_path):
        from app import config as cfg

        monkeypatch.setattr(cfg, "RINEX_DATA_PATH_CONTAINER", str(tmp_path))
        monkeypatch.setattr(cfg, "RINEX_DATA_PATH_HOST", str(tmp_path))
        monkeypatch.setattr("app.api._docker_ping", lambda: (True, None))

        token = _make_token(db, operator_user)
        response = client.get("/api/v1/health", headers=_auth(token))
        assert response.status_code == 200
        body = response.json()
        assert "version" in body
        assert body["docker"]["reachable"] is True
        assert body["running_jobs"] == 0
        names = [disk["name"] for disk in body["disks"]]
        assert "rinex" in names
        rinex = next(disk for disk in body["disks"] if disk["name"] == "rinex")
        assert rinex["container_path"] == str(tmp_path)
        assert rinex["total"] > 0
        assert rinex["free"] > 0
        assert "low" in rinex

    def test_health_reports_docker_error(self, client, operator_user, db, monkeypatch):
        monkeypatch.setattr("app.api._docker_ping", lambda: (False, "daemon down"))
        token = _make_token(db, operator_user)
        response = client.get("/api/v1/health", headers=_auth(token))
        assert response.status_code == 200
        body = response.json()
        assert body["docker"]["reachable"] is False
        assert "daemon down" in body["docker"]["error"]


class TestAvailability:
    def test_availability_with_fake_sources(self, client, operator_user, db, monkeypatch):
        from app import config as cfg

        monkeypatch.setattr(cfg, "DATA_INDEXER_URL", "http://indexer:8000")
        monkeypatch.setattr(cfg, "TECSUITE_OUT_DAT_DATA_PATH_CONTAINER", "/mnt/tecsuite")
        monkeypatch.setattr(cfg, "ABSTEC_NATIVE_OUTPUT_DATA_PATH_CONTAINER", "/mnt/native")
        monkeypatch.setattr(cfg, "ABSTEC_OUTPUT_DATA_PATH_CONTAINER", "/mnt/legacy")

        async def _fake_tec(root):
            return [{"year": "2023", "days": [{"day": "060", "sites": ["yosh"]}, {"day": "061", "sites": []}]}]

        async def _fake_abstec(root):
            if root == "/mnt/native":
                return [{"year": "2023", "days": [{"day": "061", "sites": ["yosh"]}]}]
            return [{"year": "2023", "days": [{"day": "060", "sites": ["yosh"]}]}]

        async def _ok_health():
            return (True, None)

        async def _fake_days(station, year):
            return {"060", "061"}

        monkeypatch.setattr("app.api.list_tecsuite_output_structure_async", _fake_tec)
        monkeypatch.setattr("app.api.list_abstec_output_structure_async", _fake_abstec)
        monkeypatch.setattr("app.api._indexer_health", _ok_health)
        monkeypatch.setattr("app.api._analysis_days", _fake_days)

        token = _make_token(db, operator_user)
        response = client.get("/api/v1/availability?station=yosh&year=2023&days=060-061", headers=_auth(token))
        assert response.status_code == 200
        body = response.json()
        assert body["days"]["060"] == {
            "tecsuite_dat": True,
            "abstec_native": False,
            "abstec_legacy": True,
            "abstec_parquet": True,
        }
        assert body["days"]["061"] == {
            "tecsuite_dat": False,
            "abstec_native": True,
            "abstec_legacy": False,
            "abstec_parquet": True,
        }
        assert body["warnings"] == []

    def test_availability_unreachable_sources(self, client, operator_user, db, monkeypatch):
        from app import config as cfg

        monkeypatch.setattr(cfg, "DATA_INDEXER_URL", "http://indexer:8000")

        async def _bad_health():
            return (False, "boom")

        async def _no_days(station, year):
            return None

        monkeypatch.setattr("app.api._indexer_health", _bad_health)
        monkeypatch.setattr("app.api._analysis_days", _no_days)

        token = _make_token(db, operator_user)
        response = client.get("/api/v1/availability?station=yosh&year=2023&days=060", headers=_auth(token))
        assert response.status_code == 200
        body = response.json()
        assert body["days"]["060"]["tecsuite_dat"] is None
        assert body["days"]["060"]["abstec_native"] is None
        assert body["days"]["060"]["abstec_legacy"] is None
        assert body["days"]["060"]["abstec_parquet"] is None
        assert body["warnings"]


class TestConvertersEndpoint:
    def test_converters_lists_only_allowed(self, client, db):
        user = User(
            username="tec-only",
            hashed_pw="x",
            role="operator",
            permissions_json=json.dumps(
                {"pages": {"analysis": True}, "converters": {"tec-suite": True, "abstec-native": False}}
            ),
        )
        db.add(user)
        db.commit()
        token = _make_token(db, user)
        response = client.get("/api/v1/converters", headers=_auth(token))
        assert response.status_code == 200
        names = [item["name"] for item in response.json()["converters"]]
        assert "tec-suite" in names
        assert "abstec-native" not in names

    def test_converters_include_params_and_extras(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        response = client.get("/api/v1/converters", headers=_auth(token))
        assert response.status_code == 200
        by_name = {item["name"]: item for item in response.json()["converters"]}
        tec = by_name["tec-suite"]
        keys = [param["key"] for param in tec["params"]]
        assert "root_subpath" in keys
        assert "jobs" in keys
        dat = by_name["dat-parquet-handler"]
        keys = [param["key"] for param in dat["params"]]
        assert "dataset_profile" in keys
        assert "root_subpath" in keys


def _fake_backend(monkeypatch) -> list[dict[str, Any]]:
    from app import config as cfg

    monkeypatch.setattr(cfg, "ANALYSIS_API_BASE_URL", "http://tec-backend:8000")
    calls: list[dict[str, Any]] = []

    class FakeResponse:
        status_code = 200
        content = b'{"ok": true}'
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, headers=None, content=None):
            calls.append({"method": method, "url": url, "headers": dict(headers or {})})
            return FakeResponse()

    monkeypatch.setattr("app.analysis.httpx.AsyncClient", FakeClient)
    return calls


class TestAnalysisDownload:
    def test_token_downloads_results_through_the_api(self, client, operator_user, db, monkeypatch):
        _fake_backend(monkeypatch)
        token = _make_token(db, operator_user)
        response = client.get("/api/v1/analysis/absoltec/raw?year=2023&doy=1&station=yosh", headers=_auth(token))
        assert response.json() == {"ok": True}, "The API did not relay the analysis backend answer"

    def test_api_forwards_the_path_and_query_to_the_backend(self, client, operator_user, db, monkeypatch):
        calls = _fake_backend(monkeypatch)
        token = _make_token(db, operator_user)
        client.get(
            "/api/v1/analysis/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx",
            headers=_auth(token),
        )
        assert calls[0]["url"] == (
            "http://tec-backend:8000/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx"
        ), "The API did not forward the path and query unchanged"

    def test_api_does_not_pass_the_token_to_the_backend(self, client, operator_user, db, monkeypatch):
        calls = _fake_backend(monkeypatch)
        token = _make_token(db, operator_user)
        client.get("/api/v1/analysis/absoltec/days?year=2023&station=yosh", headers=_auth(token))
        assert "authorization" not in {name.lower() for name in calls[0]["headers"]}, "The token leaked to the backend"

    def test_api_refuses_a_token_without_the_analysis_page(self, client, db, monkeypatch):
        _fake_backend(monkeypatch)
        user = User(
            username="no-analysis",
            hashed_pw="x",
            role="operator",
            permissions_json=json.dumps({"pages": {"analysis": False, "indexed_data": True}, "converters": {}}),
        )
        db.add(user)
        db.commit()
        token = _make_token(db, user)
        response = client.get("/api/v1/analysis/absoltec/raw?year=2023&doy=1&station=yosh", headers=_auth(token))
        assert response.status_code == 403, "A token without the analysis page reached the backend"

    def test_api_answers_401_for_an_unknown_token(self, client):
        response = client.get("/api/v1/analysis/absoltec/days?year=2023&station=yosh", headers=_auth("ict_wrong-k3"))
        assert response.status_code == 401, "The analysis download accepted an unknown token"


def test_token_hash_matches_sha256():
    token, token_hash, prefix = generate_token()
    assert token.startswith("ict_")
    assert token_hash == hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert token_hash == hash_token(token)
    assert prefix == token[:12]


class TestTokenScope:
    def test_token_cannot_open_session_pages(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        response = client.get("/history", headers=_auth(token), follow_redirects=False)
        assert response.headers.get("location") == "/login", "A token opened a session page"

    def test_token_cannot_create_another_token(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        client.post("/account/tokens", data={"name": "minted-7q"}, headers=_auth(token), follow_redirects=False)
        assert db.query(ApiToken).filter(ApiToken.name == "minted-7q").count() == 0, "A token minted another token"

    def test_token_cannot_use_the_browser_analysis_proxy(self, client, operator_user, db, monkeypatch):
        _fake_backend(monkeypatch)
        token = _make_token(db, operator_user)
        response = client.get(
            "/analysis/api/absoltec/days?year=2023&station=yosh", headers=_auth(token), follow_redirects=False
        )
        assert response.headers.get("location") == "/login", "A token opened the browser analysis proxy"

    def test_token_is_refused_while_its_account_must_change_the_password(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        operator_user.must_change_password = True
        db.commit()
        response = client.get("/api/v1/converters", headers=_auth(token))
        assert response.status_code == 403, "A token worked while its account had to change the password"

    def test_page_showing_a_new_token_is_not_cached(self, operator_client):
        response = operator_client.post("/account/tokens", data={"name": "cache-probe-4f"}, follow_redirects=False)
        assert "no-store" in response.headers.get("cache-control", ""), "The page showing a new token may be cached"


class TestProbeTolerance:
    def test_availability_refuses_a_station_shorter_than_a_marker_code(self, client, operator_user, db):
        token = _make_token(db, operator_user)
        response = client.get("/api/v1/availability?station=yos&year=2023&days=060", headers=_auth(token))
        assert response.status_code == 400, "A partial station name was accepted and could match other stations"

    def test_availability_matches_station_folders_with_suffixes(self, client, operator_user, db, monkeypatch):
        from app import config as cfg

        monkeypatch.setattr(cfg, "DATA_INDEXER_URL", "http://indexer:8000")

        async def tree(root):
            return [{"year": "2023", "days": [{"day": "060", "sites": ["YOSH0600"]}]}]

        async def reachable():
            return (True, None)

        async def no_days(station, year):
            return set()

        monkeypatch.setattr("app.api.list_tecsuite_output_structure_async", tree)
        monkeypatch.setattr("app.api.list_abstec_output_structure_async", tree)
        monkeypatch.setattr("app.api._indexer_health", reachable)
        monkeypatch.setattr("app.api._analysis_days", no_days)
        token = _make_token(db, operator_user)
        body = client.get("/api/v1/availability?station=yosh&year=2023&days=060", headers=_auth(token)).json()
        assert body["days"]["060"]["tecsuite_dat"] is True, "A station folder with a suffix was not matched"

    def test_analysis_backend_without_health_route_counts_as_reachable(self, client, operator_user, db, monkeypatch):
        from app import config as cfg

        monkeypatch.setattr(cfg, "ANALYSIS_API_BASE_URL", "http://tec-backend:8000")
        monkeypatch.setattr("app.api._docker_ping", lambda: (True, None))

        class Answer:
            status_code = 404

        class Backend:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url):
                return Answer()

        monkeypatch.setattr("app.api.httpx.AsyncClient", Backend)
        token = _make_token(db, operator_user)
        body = client.get("/api/v1/health", headers=_auth(token)).json()
        assert body["analysis_backend"]["reachable"] is True, "A responding backend was reported unreachable"
