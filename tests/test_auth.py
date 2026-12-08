"""Check API authentication, password rotation and private route protection."""

from datetime import timedelta
from pathlib import Path

import jwt
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import AdminAuth
from app.db.base import utc_now
from app.db.models import AdminUser
from app.db.session import sessions, sqlite_engine, upgrade_database
from app.main import create_app


def test_admin_workflow_and_invalid_tokens(tmp_path: Path, monkeypatch) -> None:
    """Store an Argon2id hash and require valid tokens on private routes."""
    password = "test administrator password"
    secret = "test secret with enough different characters 0123456789"
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        jwt_secret=secret,
        admin_password=password,
        max_upload_size_mb=1,
    )
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    factory = sessions(engine)
    AdminAuth(settings, factory).bootstrap()
    changed = settings.model_copy(
        update={"admin_password": type(settings.admin_password)("different administrator password")}
    )
    AdminAuth(changed, factory).bootstrap()
    with factory() as session:
        record = session.get(AdminUser, 1)
        assert record and record.password_hash.startswith("$argon2id$")
        assert password not in record.password_hash

    with TestClient(create_app(settings)) as client:
        monkeypatch.setattr(client.app.state.qdrant, "ready", lambda: True)
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert client.get("/v1/auth/me").status_code == 401
        assert client.get("/v1/transcriptions/" + "0" * 32).status_code == 404
        identifier = "00000000-0000-0000-0000-000000000000"
        meeting_url = "/v1/meetings/" + identifier
        private_routes = [
            ("GET", meeting_url + "/status"),
            ("GET", meeting_url + "/audio"),
            ("GET", "/v1/jobs/" + identifier),
            ("POST", "/v1/meetings"),
            ("PATCH", meeting_url),
            ("DELETE", meeting_url + "?expected_revision=1"),
            ("PATCH", meeting_url + "/transcript"),
            ("PATCH", meeting_url + "/participants"),
            ("PUT", meeting_url + "/summary"),
            *(
                ("POST", meeting_url + "/" + action)
                for action in (
                    "retry",
                    "regenerate-summary",
                    "reindex",
                    "publish",
                    "unpublish",
                )
            ),
        ]
        for method, url in private_routes:
            assert client.request(method, url, json={}).status_code == 401, (method, url)
        assert client.get("/v1/meetings?view=draft").status_code == 401
        assert client.get("/v1/meetings?date_from=0").status_code == 422
        assert client.get("/v1/meetings?date_to=2026-12-01T00:00:00Z").status_code == 422
        assert client.get("/v1/meetings?date_from=2026-12-01&date_to=2026-12-02").status_code == 200
        assert client.get(meeting_url).status_code == 404
        assert (
            client.get("/v1/meetings/00000000-0000-0000-0000-000000000000/status").status_code
            == 401
        )
        bad = client.post("/v1/auth/login", json={"username": "admin", "password": "bad"})
        assert bad.status_code == 401
        assert bad.json()["error"]["request_id"] == bad.headers["X-Request-ID"]
        response = client.post("/v1/auth/login", json={"username": "admin", "password": password})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        token = response.json()["access_token"]
        good = {"Authorization": f"Bearer {token}"}
        assert client.get("/v1/auth/me", headers=good).json() == {"username": "admin"}
        invalid_date = client.post(
            "/v1/meetings",
            files={"file": ("sample.wav", b"fixture")},
            data={"title": "Проверка", "recorded_at": "0"},
            headers=good,
        )
        assert invalid_date.status_code == 422 and invalid_date.json()["error"]["details"]
        large_upload = client.post(
            "/v1/meetings",
            files={"file": ("sample.wav", b"x" * (1024 * 1024 + 70_000))},
            data={"title": "Проверка", "recorded_at": "2026-12-01"},
            headers=good,
        )
        assert large_upload.status_code == 413
        assert not (tmp_path / "meetings").exists()
        schema = client.get("/openapi.json").json()
        assert schema["paths"]["/v1/meetings"]["post"]["responses"]["422"]["content"][
            "application/json"
        ]["schema"]["$ref"].endswith("APIErrorResponse")

        payload = jwt.decode(token, secret, algorithms=["HS256"], options={"verify_iss": False})
        payload["exp"] = utc_now() - timedelta(minutes=1)
        expired = jwt.encode(payload, secret, algorithm="HS256")
        for value in (expired, jwt.encode(payload, "x" * 40, algorithm="HS256"), token + "."):
            assert (
                client.get("/v1/auth/me", headers={"Authorization": f"Bearer {value}"}).status_code
                == 401
            )

        AdminAuth(changed, factory).rotate_password()
        assert client.get("/v1/auth/me", headers=good).status_code == 401
    engine.dispose()
