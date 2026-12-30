import base64
import io
import json
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

PDF_OCR_ROOT = Path(__file__).resolve().parents[1]
if str(PDF_OCR_ROOT) not in sys.path:
    sys.path.insert(0, str(PDF_OCR_ROOT))

from app import main  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
WEBP_BYTES = b"RIFF" + b"\x20\x00\x00\x00" + b"WEBP" + b"VP8 " + b"\x00" * 12
GIF87_BYTES = b"GIF87a" + b"\x00" * 16
GIF89_BYTES = b"GIF89a" + b"\x00" * 16
PDF_BYTES = b"%PDF-1.7\n%test\n%%EOF\n"


def _make_result_zip(markdown: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("markdown.md", markdown)
    return buf.getvalue()


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def no_sleep(monkeypatch):
    async def _noop(_delay: float) -> None:
        return None

    monkeypatch.setattr(main.asyncio, "sleep", _noop)


def _install_mock_mineru(monkeypatch, handler):
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(main, "MINERU_BASE_URL", "http://mineru.test")
    monkeypatch.setattr(main, "MINERU_API_KEY", "")
    monkeypatch.setattr(main, "MINERU_TIER", "")
    monkeypatch.setattr(main, "client", lambda: mock_client)
    return mock_client


@pytest.mark.parametrize(
    ("payload", "expected_mime", "expected_filename", "wrong_content_type"),
    [
        (PNG_BYTES, "image/png", "image.png", "application/octet-stream"),
        (JPEG_BYTES, "image/jpeg", "image.jpg", "image/png"),
        (WEBP_BYTES, "image/webp", "image.webp", "text/plain"),
        (GIF87_BYTES, "image/gif", "image.gif", "application/pdf"),
        (GIF89_BYTES, "image/gif", "image.gif", "application/octet-stream"),
    ],
)
def test_v1_ocr_accepts_supported_image_formats_via_magic_bytes(
    client,
    monkeypatch,
    no_sleep,
    payload,
    expected_mime,
    expected_filename,
    wrong_content_type,
):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            captured["create_body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                202,
                json={
                    "task_id": "task-123",
                    "files": [
                        {"upload": {"url": "/upload/task-123", "headers": {}}}
                    ],
                },
            )
        if request.method == "PUT" and request.url.path == "/upload/task-123":
            captured["uploaded_bytes"] = request.content
            return httpx.Response(200)
        if request.method == "GET" and request.url.path == "/v1/tasks/task-123":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "files": [
                        {"status": "completed", "result_url": "/result/task-123.zip"}
                    ],
                },
            )
        if request.method == "GET" and request.url.path == "/result/task-123.zip":
            return httpx.Response(200, content=_make_result_zip("# OCR Text\n\nHello"))
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post(
        "/v1/ocr",
        content=payload,
        headers={"Content-Type": wrong_content_type},
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "markdown": "# OCR Text\n\nHello",
        "empty": False,
        "mime_type": expected_mime,
        "api": "v1",
    }

    create_body = captured["create_body"]
    assert create_body["ocr_mode"] == "ocr"
    assert len(create_body["files"]) == 1
    file_entry = create_body["files"][0]
    assert file_entry["file_name"] == expected_filename
    assert file_entry["bytes"] == len(payload)
    assert "page_range" not in file_entry
    assert captured["uploaded_bytes"] == payload


def test_v1_ocr_rejects_invalid_and_empty_bodies(client, monkeypatch):
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"MinerU should not be called: {request.url}")

    _install_mock_mineru(monkeypatch, fail_if_called)

    for bad_body in (b"", b"not an image", PDF_BYTES, b"RIFF\x10\x00\x00\x00WAVEfmt "):
        resp = client.post(
            "/v1/ocr",
            content=bad_body,
            headers={"Content-Type": "image/png"},
        )
        assert resp.status_code == 400
        assert "error" in resp.json()


def test_v1_ocr_rejects_oversize_body_with_413(client, monkeypatch):
    monkeypatch.setattr(main, "IMAGE_OCR_MAX_BYTES", 20)

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"MinerU should not be called: {request.url}")

    _install_mock_mineru(monkeypatch, fail_if_called)

    resp = client.post(
        "/v1/ocr",
        content=PNG_BYTES,  # 24 bytes > 20 bytes
        headers={"Content-Type": "image/png"},
    )
    assert resp.status_code == 413
    assert "error" in resp.json()


def test_v1_ocr_empty_markdown_from_v1_zip_returns_200_empty_true(
    client, monkeypatch, no_sleep
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(
                200,
                json={
                    "task_id": "empty-task",
                    "files": [{"upload": {"url": "/upload/empty-task"}}],
                },
            )
        if request.method == "PUT" and request.url.path == "/upload/empty-task":
            return httpx.Response(200)
        if request.method == "GET" and request.url.path == "/v1/tasks/empty-task":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "files": [
                        {"status": "completed", "result_url": "/result/empty.zip"}
                    ],
                },
            )
        if request.method == "GET" and request.url.path == "/result/empty.zip":
            return httpx.Response(200, content=_make_result_zip("   \n\t  "))
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post("/v1/ocr", content=PNG_BYTES)
    assert resp.status_code == 200
    assert resp.json() == {
        "markdown": "",
        "empty": True,
        "mime_type": "image/png",
        "api": "v1",
    }


def test_v1_ocr_empty_markdown_from_monkeypatch_returns_200_empty_true(
    client, monkeypatch
):
    async def fake_v1(
        file_bytes, filename, budget_s, max_pages, ocr_mode="auto", allow_empty=False
    ):
        assert ocr_mode == "ocr"
        assert max_pages is None
        assert allow_empty is True
        return "   \n"

    monkeypatch.setattr(main, "_run_mineru_v1", fake_v1)

    resp = client.post("/v1/ocr", content=JPEG_BYTES)
    assert resp.status_code == 200
    assert resp.json() == {
        "markdown": "",
        "empty": True,
        "mime_type": "image/jpeg",
        "api": "v1",
    }


def test_v1_ocr_legacy_fallback_sends_image_content_type_and_filename(
    client, monkeypatch
):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(404)
        if request.method == "POST" and request.url.path == "/file_parse":
            captured["content_type_header"] = request.headers.get("content-type", "")
            captured["raw_body"] = request.content
            return httpx.Response(
                200,
                json={"results": {"image": {"md_content": "legacy text"}}},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post("/v1/ocr", content=WEBP_BYTES)
    assert resp.status_code == 200
    assert resp.json() == {
        "markdown": "legacy text",
        "empty": False,
        "mime_type": "image/webp",
        "api": "legacy",
    }
    raw_body = captured["raw_body"]
    assert b'filename="image.webp"' in raw_body
    assert b"Content-Type: image/webp" in raw_body
    assert b"end_page_id" not in raw_body
    assert WEBP_BYTES in raw_body


def test_v1_ocr_legacy_fallback_empty_markdown_returns_200_empty_true(
    client, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(404)
        if request.method == "POST" and request.url.path == "/file_parse":
            return httpx.Response(
                200,
                json={"results": {"image": {"md_content": "   "}}},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post("/v1/ocr", content=GIF89_BYTES)
    assert resp.status_code == 200
    assert resp.json() == {
        "markdown": "",
        "empty": True,
        "mime_type": "image/gif",
        "api": "legacy",
    }


def test_v1_ocr_mineru_error_returns_502(client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(500, text="upstream exploded")
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post("/v1/ocr", content=PNG_BYTES)
    assert resp.status_code == 502
    assert "500" in resp.json()["error"]


def test_v1_ocr_mineru_transport_error_returns_502(client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post("/v1/ocr", content=PNG_BYTES)
    assert resp.status_code == 502
    assert "ConnectError" in resp.json()["error"]


@pytest.mark.parametrize(
    ("query", "expected_budget_s"),
    [
        ("", 120.0),
        ("?timeout_ms=invalid", 120.0),
        ("?timeout_ms=-500", 120.0),
        ("?timeout_ms=0", 120.0),
        ("?timeout_ms=1000", 10.0),
        ("?timeout_ms=45000", 45.0),
        ("?timeout_ms=9999999", 300.0),
    ],
)
def test_v1_ocr_timeout_ms_parsing(client, monkeypatch, query, expected_budget_s):
    seen = {}
    monkeypatch.setattr(main, "MINERU_TIMEOUT_S", 300.0)

    async def fake_v1(
        file_bytes, filename, budget_s, max_pages, ocr_mode="auto", allow_empty=False
    ):
        seen["budget_s"] = budget_s
        return "ok"

    monkeypatch.setattr(main, "_run_mineru_v1", fake_v1)

    resp = client.post(f"/v1/ocr{query}", content=PNG_BYTES)
    assert resp.status_code == 200
    assert seen["budget_s"] == expected_budget_s


def test_runsync_still_rejects_image_bytes(client, monkeypatch):
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"MinerU should not be called: {request.url}")

    _install_mock_mineru(monkeypatch, fail_if_called)

    resp = client.post(
        "/runpod/v2/local/runsync",
        json={"input": {"file_content": base64.b64encode(PNG_BYTES).decode("ascii")}},
    )
    assert resp.status_code == 400
    assert "PDF" in resp.json()["error"]


def test_runsync_pdf_preserves_auto_mode_page_range_and_empty_502(
    client, monkeypatch, no_sleep
):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            captured["create_body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                202,
                json={
                    "task_id": "pdf-task",
                    "files": [{"upload": {"url": "/upload/pdf-task"}}],
                },
            )
        if request.method == "PUT" and request.url.path == "/upload/pdf-task":
            return httpx.Response(200)
        if request.method == "GET" and request.url.path == "/v1/tasks/pdf-task":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "files": [
                        {"status": "completed", "result_url": "/result/pdf-task.zip"}
                    ],
                },
            )
        if request.method == "GET" and request.url.path == "/result/pdf-task.zip":
            return httpx.Response(200, content=_make_result_zip(captured["md"]))
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    captured["md"] = "# PDF Content"
    resp = client.post(
        "/runpod/v2/local/runsync",
        json={
            "input": {
                "file_content": base64.b64encode(PDF_BYTES).decode("ascii"),
                "filename": "report.pdf",
                "max_pages": 3,
                "id": "job-1",
            }
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "id": "job-1",
        "status": "COMPLETED",
        "output": {"markdown": "# PDF Content"},
    }
    assert captured["create_body"]["ocr_mode"] == "auto"
    assert captured["create_body"]["files"][0]["file_name"] == "report.pdf"
    assert captured["create_body"]["files"][0]["page_range"] == "1-3"

    # Empty markdown remains 502 on runsync (unchanged semantics).
    captured["md"] = "   \n"
    empty_resp = client.post(
        "/runpod/v2/local/runsync",
        json={
            "input": {
                "file_content": base64.b64encode(PDF_BYTES).decode("ascii"),
                "id": "job-2",
            }
        },
    )
    assert empty_resp.status_code == 502


def test_runsync_legacy_fallback_keeps_application_pdf(client, monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(404)
        if request.method == "POST" and request.url.path == "/file_parse":
            captured["raw_body"] = request.content
            return httpx.Response(
                200,
                json={"results": {"doc": {"md_content": "pdf legacy"}}},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_mock_mineru(monkeypatch, handler)

    resp = client.post(
        "/runpod/v2/local/runsync",
        json={
            "input": {
                "file_content": base64.b64encode(PDF_BYTES).decode("ascii"),
                "id": "job-leg",
            }
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "id": "job-leg",
        "status": "COMPLETED",
        "output": {"markdown": "pdf legacy"},
    }
    assert b"Content-Type: application/pdf" in captured["raw_body"]
