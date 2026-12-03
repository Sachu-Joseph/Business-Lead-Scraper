import csv
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

import webapp


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "DB_PATH", tmp_path / "jobs.sqlite3")
    with TestClient(webapp.app) as test_client:
        yield test_client


def test_job_request_bounds_and_normalizes_inputs():
    request = webapp.JobRequest(
        categories=[" cafe ", "cafe"],
        locations=["Chennai"],
    )
    assert request.categories == ["cafe"]
    assert request.locations == ["Chennai"]

    with pytest.raises(ValueError):
        webapp.JobRequest(categories=[" "], locations=["Chennai"])
    with pytest.raises(ValueError):
        webapp.JobRequest(
            categories=["cafe", "salon", "gym", "bakery", "clinic"],
            locations=["Chennai", "Madurai", "Coimbatore", "Erode", "Salem"],
        )


def test_app_startup_uses_temp_database_and_serves_home(client):
    response = client.get("/")

    assert response.status_code == 200
    with webapp.db() as connection:
        assert connection.execute(
            "PRAGMA foreign_keys"
        ).fetchone()[0] == 1
        assert connection.execute(
            "PRAGMA index_list(leads)"
        ).fetchall()
        assert connection.execute(
            "PRAGMA index_list(diagnostics)"
        ).fetchall()


def test_foreign_keys_reject_orphan_leads(client):
    assert client.get("/").status_code == 200
    with pytest.raises(sqlite3.IntegrityError):
        with webapp.db() as connection:
            connection.execute(
                """
                INSERT INTO leads
                (job_id, business_name, category, website, phone, address, email)
                VALUES ('missing', 'Example', 'Cafe', '', '', '', '')
                """
            )


def test_request_body_limit_returns_413(client):
    response = client.post(
        "/api/jobs",
        content=b"x" * (webapp.MAX_REQUEST_BODY_BYTES + 1),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "Request body is too large"}


def test_job_capacity_returns_retryable_error(client, monkeypatch):
    slots = webapp.threading.BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    monkeypatch.setattr(webapp, "_job_slots", slots)

    response = client.post(
        "/api/jobs",
        json={"categories": ["cafe"], "locations": ["Chennai"]},
    )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    slots.release()


def test_cancel_requests_set_the_active_job_event(client):
    with webapp.db() as connection:
        connection.execute(
            """
            INSERT INTO jobs(id, categories, locations, status, created_at, updated_at)
            VALUES ('job-cancel', 'Cafe', 'Chennai', 'running', 'now', 'now')
            """
        )
    event = webapp.threading.Event()
    with webapp._jobs_lock:
        webapp._jobs["job-cancel"] = event

    try:
        response = client.post("/api/jobs/job-cancel/cancel")
        assert response.status_code == 200
        assert response.json()["status"] == "cancelling"
        assert event.is_set()
    finally:
        with webapp._jobs_lock:
            webapp._jobs.pop("job-cancel", None)


def test_diagnostics_redact_tokens_and_url_queries():
    message = (
        "failed https://example.com/path?access_token=secret&limit=1 "
        "Bearer abc.def.ghi https://user:password@example.com/"
    )

    safe_message = webapp.sanitize_diagnostic(message)

    assert "secret" not in safe_message
    assert "abc.def.ghi" not in safe_message
    assert "password" not in safe_message
    assert "https://example.com/path?[REDACTED]" in safe_message


def test_lead_and_csv_routes_preserve_fields_and_escape_formulas(client):
    with webapp.db() as connection:
        connection.execute(
            """
            INSERT INTO jobs(id, categories, locations, status, created_at, updated_at)
            VALUES ('job-test', 'Cafe', 'Chennai', 'completed', 'now', 'now')
            """
        )
        connection.execute(
            """
            INSERT INTO leads
            (job_id, business_name, category, website, phone, address, email)
            VALUES ('job-test', '=1+1', 'Cafe', '', '+123', '', '')
            """
        )

    leads = client.get("/api/jobs/job-test/leads").json()
    assert leads == [{
        "business_name": "=1+1",
        "category": "Cafe",
        "website": "",
        "phone": "+123",
        "address": "",
        "email": "",
    }]

    csv_response = client.get("/api/jobs/job-test/csv")
    assert csv_response.status_code == 200
    csv_rows = list(csv.reader(io.StringIO(
        csv_response.content.decode("utf-8-sig"),
        newline="",
    )))
    assert csv_rows[0] == [
        "business_name",
        "category",
        "website",
        "phone",
        "address",
        "email",
    ]
    assert csv_rows[1][0] == "'=1+1"
    assert csv_rows[1][3] == "+123"


def test_diagnostics_endpoint_sanitizes_existing_messages(client):
    with webapp.db() as connection:
        connection.execute(
            """
            INSERT INTO jobs(id, categories, locations, status, created_at, updated_at)
            VALUES ('job-diagnostic', 'Cafe', 'Chennai', 'failed', 'now', 'now')
            """
        )
        connection.execute(
            """
            INSERT INTO diagnostics(job_id, message, created_at)
            VALUES (?, ?, ?)
            """,
            (
                "job-diagnostic",
                "failed https://example.com/?token=hidden",
                "now",
            ),
        )

    response = client.get("/api/jobs/job-diagnostic/diagnostics")
    assert response.status_code == 200
    assert "hidden" not in response.text
    assert "[REDACTED]" in response.text
