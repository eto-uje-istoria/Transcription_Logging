"""Verify the deployed stack with two explicitly approved synthetic recordings."""

import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
import pytest
from docx import Document
from dotenv import dotenv_values
from pypdf import PdfReader


def _request(
    client: httpx.Client, method: str, path: str, expected: int = 200, **kwargs
) -> httpx.Response:
    response = client.request(method, path, **kwargs)
    if response.status_code != expected:
        code = response.json().get("error", {}).get("code") if response.is_error else None
        pytest.fail(f"{method} {path}: expected {expected}, got {response.status_code} ({code})")
    return response


def _wait(client: httpx.Client, path: str, *, key: str, expected: str) -> dict:
    deadline = monotonic() + 180
    while monotonic() < deadline:
        result = _request(client, "GET", path).json()
        if result[key] == expected:
            return result
        if result[key] == "FAILED":
            error = result.get("error") or result.get("last_error")
            code = error.get("code") if isinstance(error, dict) else error
            pytest.fail(f"{path}: {result.get('stage')} failed ({code})")
        sleep(2)
    pytest.fail(f"{path}: timed out awaiting {key}={expected}")


def _upload(client: httpx.Client, audio: Path, title: str, recorded_at: str) -> str:
    with audio.open("rb") as source:
        queued = _request(
            client,
            "POST",
            "/v1/meetings",
            202,
            files={"file": (audio.name, source, "audio/wav")},
            data={
                "title": title,
                "recorded_at": recorded_at,
                "denoise": "false",
                "language": "ru",
                "num_speakers": "1",
            },
        ).json()
    assert queued["status"] == "QUEUED"
    started = monotonic()
    meeting = f"/v1/meetings/{queued['meeting_id']}"
    _wait(client, f"/v1/jobs/{queued['job_id']}", key="status", expected="SUCCEEDED")
    print(f"{audio.name}: worker completed in {monotonic() - started:.1f} s")
    draft = _request(client, "GET", f"{meeting}/transcript?view=draft").json()
    summary = _request(client, "GET", f"{meeting}/summary?view=draft").json()
    assert draft["turns"] and draft["timestamp_level"] == "word"
    assert draft["turns"][0]["end"] > draft["turns"][0]["start"]
    assert summary["short_summary"]
    return meeting


@pytest.mark.live
def test_isolated_compose_acceptance() -> None:
    """Run real processing, publish, and edit through a loopback test deployment.

    The earlier sample must contain a decision the later sample explicitly references.
    A manifest of synthetic IDs and hashes allows restart and restore checks to reuse
    existing results without repeating any paid processing.
    """
    if os.getenv("RUN_COMPOSE_ACCEPTANCE") != "1":
        pytest.skip("Set RUN_COMPOSE_ACCEPTANCE=1 for the isolated paid audio scenario")
    base = os.environ["ACCEPTANCE_API_URL"]
    assert urlsplit(base).hostname in {"127.0.0.1", "localhost", "::1"}
    samples = Path(os.environ["ACCEPTANCE_AUDIO_DIR"])
    earlier, later = samples / "earlier.wav", samples / "later.wav"
    assert earlier.is_file() and later.is_file()
    credentials = dotenv_values(os.environ["ACCEPTANCE_AUTH_FILE"])
    with (
        httpx.Client(base_url=base, timeout=30, trust_env=False) as admin,
        httpx.Client(base_url=base, timeout=30, trust_env=False) as public,
    ):
        for path in ("/health", "/ready"):
            assert _request(public, "GET", path).json()["status"] == "ok"
        _request(public, "POST", "/v1/meetings", 401)
        _request(public, "GET", "/v1/auth/me", 401)
        login = _request(
            admin,
            "POST",
            "/v1/auth/login",
            json={
                "username": credentials["ADMIN_USERNAME"],
                "password": credentials["ADMIN_PASSWORD"],
            },
        ).json()
        admin.headers["Authorization"] = f"Bearer {login['access_token']}"
        _request(admin, "GET", "/v1/auth/me")
        earlier_id = os.getenv("ACCEPTANCE_REUSE_EARLIER_ID")
        target = (
            f"/v1/meetings/{earlier_id}"
            if earlier_id
            else _upload(admin, earlier, "Резервная копия проекта Север", "2026-12-01")
        )
        if not earlier_id:
            _request(public, "GET", target, 404)
        _request(public, "GET", f"{target}/audio", 401)
        assert _request(admin, "GET", f"{target}/audio").content == earlier.read_bytes()
        _wait(admin, f"{target}?view=draft", key="index_status", expected="READY")
        _request(admin, "POST", f"{target}/publish", json={"expected_revision": 1})

        source = _upload(admin, later, "Проверка графика проекта Север", "2026-12-02")
        _request(public, "GET", f"{source}/summary", 404)
        _wait(admin, f"{source}?view=draft", key="index_status", expected="READY")
        _request(admin, "POST", f"{source}/publish", json={"expected_revision": 1})
        references = _request(public, "GET", f"{source}/references").json()["references"]
        refs = [item for item in references if target.endswith(item["target"]["meeting_id"])]
        if refs:
            chunk_id = refs[0]["target"]["chunk_id"]
            chunk = _request(public, "GET", f"/v1/chunks/{chunk_id}").json()
            assert chunk["text"] == refs[0]["target"]["text"]
            print(f"Confirmed reference with cosine similarity {refs[0]['score']:.4f}")
        else:
            chunk_id = None

        document = _request(public, "GET", f"{source}/transcript").json()
        turn = document["turns"][0]
        corrected = f"{turn['text']} График подтверждён."
        assert _request(
            admin,
            "PATCH",
            f"{source}/transcript",
            json={"expected_revision": 1, "turns": [{"id": turn["id"], "text": corrected}]},
        ).json()["summary_stale"]
        assert _request(public, "GET", f"{source}/transcript").json()["revision"] == 1
        _wait(admin, f"{source}?view=draft", key="index_status", expected="READY")
        _request(admin, "POST", f"{source}/publish", 409, json={"expected_revision": 2})
        _request(
            admin,
            "POST",
            f"{source}/publish",
            json={"expected_revision": 2, "confirm_stale_summary": True},
        )
        updated_response = _request(public, "GET", f"{source}/transcript")
        updated = updated_response.json()["turns"][0]
        assert updated["text"] == corrected
        assert all(updated[key] == turn[key] for key in ("id", "speaker_id", "start", "end"))
        assert (
            _request(
                public,
                "GET",
                "/v1/meetings",
                params={"q": "ГРАФИКА", "date_from": "2026-12-02", "limit": 1},
            ).json()["total"]
            == 1
        )

        for kind in ("summary", "transcript"):
            for format_name in ("pdf", "docx", "md"):
                artifact = _request(public, "GET", f"{source}/exports/{kind}?format={format_name}")
                assert "filename*=utf-8" in artifact.headers["content-disposition"].lower()
                if format_name == "pdf":
                    pdf_text = "\n".join(
                        page.extract_text() for page in PdfReader(BytesIO(artifact.content)).pages
                    )
                    assert "Проверка графика" in pdf_text
                elif format_name == "docx":
                    assert any(
                        "Проверка графика" in paragraph.text
                        for paragraph in Document(BytesIO(artifact.content)).paragraphs
                    )
                else:
                    assert "Проверка графика" in artifact.content.decode("utf-8")
        print("Public ACL, edit, reindex, publish, filters and six exports passed")

        (samples / "acceptance-state.json").write_text(
            json.dumps(
                {
                    "target": target,
                    "source": source,
                    "target_chunk_id": chunk_id,
                    "target_audio_sha256": hashlib.sha256(earlier.read_bytes()).hexdigest(),
                    "source_transcript_sha256": hashlib.sha256(
                        updated_response.content
                    ).hexdigest(),
                }
            ),
            encoding="utf-8",
        )
        assert refs, "No confirmed RAG reference from the later sample to the earlier decision"
