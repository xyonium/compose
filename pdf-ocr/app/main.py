"""pdf-ocr — RunPod-MU-compatible PDF OCR and native image OCR adapter for MinerU.

firecrawl's api compat preload wraps its pdf-parse fallback and speaks the
RunPod serverless contract — POST /runpod/v2/{pod_id}/runsync taking
{input: {file_content: <base64 pdf>, ...}} and returning
{id, status: "COMPLETED", output: {markdown}}. This service implements that
contract and forwards the PDF to a MinerU server.

It also exposes POST /v1/ocr accepting raw PNG/JPEG/WebP/GIF bytes for
internal image OCR callers (e.g. MCP firecrawl_read_image), sniffing format
by magic bytes and forwarding the original image bytes directly to MinerU.

MinerU 4.x exposes /v1/tasks: create a task, upload the file to the per-file
upload link, poll the task, download the result zip and read markdown.md.
Older MinerU 3.x deployments expose /file_parse instead; when /v1/tasks
returns 404 this adapter falls back to /file_parse.

If MinerU V1 API auth is enabled, set MINERU_API_KEY and requests carry it as
a Bearer token; RUNPOD_MU_API_KEY/POD_ID only need to be non-empty (the bearer
key received from firecrawl is ignored here).

Any failure returns 502 on purpose: firecrawl treats MU errors as
"fall back to in-container pdf-parse", which is exactly what we want.
"""

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import time
import uuid
import zipfile
from urllib.parse import urljoin

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

# 无默认地址：真实 MinerU 主机名不入库，部署时由 compose 经项目 env 注入（必填）。
MINERU_BASE_URL = os.environ.get("MINERU_BASE_URL", "").rstrip("/")
MINERU_BACKEND = os.environ.get("MINERU_BACKEND", "pipeline")
MINERU_API_KEY = os.environ.get("MINERU_API_KEY", "").strip()
MINERU_TIER = os.environ.get("MINERU_TIER", "").strip()
VALID_MINERU_TIERS = frozenset({"flash", "basic", "standard", "advanced"})
# Hard ceiling for one MinerU job; the per-request `timeout` (ms, from
# firecrawl's scrapeTimeout) can lower it further.
MINERU_TIMEOUT_S = float(os.environ.get("MINERU_TIMEOUT_S", "300"))
IMAGE_OCR_MAX_BYTES = int(os.environ.get("IMAGE_OCR_MAX_BYTES", str(10 * 1024 * 1024)))
DEFAULT_IMAGE_OCR_TIMEOUT_MS = 120000
POLL_INTERVAL_S = 2.0

logger = logging.getLogger("pdf-ocr")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

if not MINERU_BASE_URL:
    logger.warning("MINERU_BASE_URL is empty — every OCR request will 502 "
                   "(firecrawl falls back to in-container pdf-parse)")

app = FastAPI(title="firecrawl pdf-ocr adapter")

_client: httpx.AsyncClient | None = None


class MinerUError(Exception):
    """A MinerU request failed with a useful, non-secret message."""


class UseLegacyMinerU(Exception):
    """MinerU server does not implement /v1/tasks; use /file_parse."""


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(MINERU_TIMEOUT_S))
    return _client


def _err(status: int, msg: str):
    return JSONResponse({"error": msg}, status_code=status)


def _mineru_headers() -> dict[str, str]:
    """Bearer auth for MinerU V1 deployments that set MINERU_API_KEY."""
    return {"Authorization": f"Bearer {MINERU_API_KEY}"} if MINERU_API_KEY else {}


def _headers_for_mineru_url(url: str) -> dict[str, str]:
    if not MINERU_API_KEY or not MINERU_BASE_URL:
        return {}
    if url == MINERU_BASE_URL or url.startswith(f"{MINERU_BASE_URL}/"):
        return _mineru_headers()
    return {}


def _safe_filename(name: str | None) -> str:
    base = os.path.basename(str(name or "document.pdf")).strip()
    base = re.sub(r"[\x00-\x1f/\\:]", "_", base)
    if base in ("", ".", ".."):
        return "document.pdf"
    return base


def _sniff_image_format(data: bytes) -> tuple[str, str] | None:
    """Identify supported image format by magic bytes -> (mime_type, filename)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "image.png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "image.jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "image.gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "image.webp"
    return None


def _parse_image_timeout_s(raw: str | None) -> float:
    """Parse optional timeout_ms query param safely into a MinerU budget (seconds)."""
    if raw is None or raw == "":
        timeout_ms = DEFAULT_IMAGE_OCR_TIMEOUT_MS
    else:
        try:
            parsed = int(raw)
        except ValueError:
            timeout_ms = DEFAULT_IMAGE_OCR_TIMEOUT_MS
        else:
            timeout_ms = parsed if parsed > 0 else DEFAULT_IMAGE_OCR_TIMEOUT_MS
    return min(MINERU_TIMEOUT_S, max(10.0, timeout_ms / 1000.0))


async def _read_body_limited(request: Request, max_bytes: int) -> bytes | None:
    """Read request body up to max_bytes; return None if it exceeds max_bytes."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_markdown(payload: dict, allow_empty: bool = False) -> str | None:
    """MinerU 3.x /file_parse response shape."""
    results = payload.get("results") or {}
    if not isinstance(results, dict):
        return None
    parts = [
        v.get("md_content", "")
        for v in results.values()
        if isinstance(v, dict) and v.get("md_content")
    ]
    md = "\n\n".join(parts).strip()
    if md:
        return md
    if allow_empty and any(
        isinstance(v, dict) and isinstance(v.get("md_content"), str)
        for v in results.values()
    ):
        return ""
    return None


def _extract_markdown_from_result(content: bytes, allow_empty: bool = False) -> str | None:
    """MinerU 4.x default result: zip with markdown.md (+ middle_json.json)."""
    if content[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = zf.namelist()
                candidate = next(
                    (n for n in ("markdown.md",) if n in names), None
                ) or next(
                    (n for n in names if n.lower().endswith(".md")), None
                )
                if candidate is None:
                    return None
                md = zf.read(candidate).decode("utf-8", errors="replace").strip()
                return md if (md or allow_empty) else None
        except (zipfile.BadZipFile, OSError):
            return None
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        saw_empty = False
        for key in ("markdown", "md_content", "text"):
            value = payload.get(key)
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
                saw_empty = True
        extracted = _extract_markdown(payload, allow_empty=allow_empty)
        if extracted is not None:
            return extracted
        return "" if (allow_empty and saw_empty) else None
    return None


async def _run_mineru_v1(
    file_bytes: bytes,
    filename: str,
    budget_s: float,
    max_pages: int | None,
    ocr_mode: str = "auto",
    allow_empty: bool = False,
) -> str:
    """MinerU 4.x /v1/tasks flow: create -> upload -> poll -> download zip."""
    file_entry: dict = {"file_name": filename, "bytes": len(file_bytes)}
    if max_pages:
        # MinerU page ranges are 1-based inclusive.
        file_entry["page_range"] = f"1-{max_pages}"
    create_body: dict = {
        "files": [file_entry],
        "output_formats": ["default"],
        "ocr_mode": ocr_mode,
    }
    if MINERU_TIER in VALID_MINERU_TIERS:
        create_body["tier"] = MINERU_TIER

    r = await client().post(
        f"{MINERU_BASE_URL}/v1/tasks",
        headers=_mineru_headers(),
        json=create_body,
        timeout=30.0,
    )
    if r.status_code == 404:
        raise UseLegacyMinerU()
    if r.status_code not in (200, 202):
        raise MinerUError(f"mineru create task returned {r.status_code}: {r.text[:200]}")

    created = r.json()
    task_id = created.get("task_id")
    files = created.get("files") or []
    if not task_id or not files:
        raise MinerUError(f"mineru create task returned no task/files: {str(created)[:200]}")

    upload = files[0].get("upload") or {}
    upload_url = upload.get("url")
    if not upload_url:
        raise MinerUError("mineru create task returned no upload link")
    upload_url = urljoin(MINERU_BASE_URL + "/", upload_url)
    upload_headers = dict(upload.get("headers") or {})
    upload_headers.update(_headers_for_mineru_url(upload_url))
    ur = await client().put(
        upload_url,
        headers=upload_headers,
        content=file_bytes,
        timeout=60.0,
    )
    if ur.status_code not in (200, 201, 202, 204):
        raise MinerUError(f"mineru upload returned {ur.status_code}: {ur.text[:200]}")

    deadline = time.monotonic() + budget_s
    detail: dict = {}
    status = None
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_INTERVAL_S)
        try:
            pr = await client().get(
                f"{MINERU_BASE_URL}/v1/tasks/{task_id}",
                headers=_mineru_headers(),
                timeout=15.0,
            )
        except httpx.HTTPError:
            continue
        if pr.status_code != 200:
            continue
        detail = pr.json()
        status = detail.get("status")
        if status in ("completed", "partial", "failed", "canceled"):
            break

    if status not in ("completed", "partial"):
        err = detail.get("error")
        if not err:
            for f in detail.get("files") or []:
                if f.get("error"):
                    err = f["error"]
                    break
        raise MinerUError(f"mineru task {task_id} ended in status {status!r}: {str(err)[:200]}")

    target = None
    for f in detail.get("files") or []:
        if f.get("status") == "completed" and f.get("result_url"):
            target = f
            break
    if target is None:
        raise MinerUError(f"mineru task {task_id} completed without a result_url")

    result_url = urljoin(MINERU_BASE_URL + "/", target["result_url"])
    rr = await client().get(
        result_url,
        headers=_headers_for_mineru_url(result_url),
        timeout=30.0,
    )
    if rr.status_code != 200:
        raise MinerUError(f"mineru result download returned {rr.status_code}")
    md = _extract_markdown_from_result(rr.content, allow_empty=allow_empty)
    if md is None:
        raise MinerUError("mineru result zip has no markdown.md")
    return md


async def _run_mineru_legacy(
    file_bytes: bytes,
    filename: str,
    budget_s: float,
    max_pages: int | None,
    content_type: str = "application/pdf",
    allow_empty: bool = False,
) -> str:
    """MinerU 3.x /file_parse fallback."""
    data: dict[str, str] = {"return_md": "true", "backend": MINERU_BACKEND}
    if max_pages:
        # MinerU 3.x end_page_id is 0-based inclusive.
        data["end_page_id"] = str(max_pages - 1)

    r = await client().post(
        f"{MINERU_BASE_URL}/file_parse",
        headers=_mineru_headers(),
        files=[("files", (filename, file_bytes, content_type))],
        data=data,
        timeout=budget_s,
    )
    if r.status_code != 200:
        raise MinerUError(f"mineru /file_parse returned {r.status_code}: {r.text[:200]}")

    payload = r.json()
    status = payload.get("status")
    if status not in ("completed", None):
        task_id = payload.get("task_id")
        if not task_id:
            raise MinerUError(f"mineru async response without task_id: {str(payload)[:200]}")
        deadline = time.monotonic() + budget_s
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_S)
            try:
                sr = await client().get(
                    f"{MINERU_BASE_URL}/tasks/{task_id}",
                    headers=_mineru_headers(),
                    timeout=15.0,
                )
                payload = sr.json()
            except (httpx.HTTPError, ValueError):
                continue
            status = payload.get("status")
            if status in ("completed", "failed"):
                break
        if status != "completed":
            raise MinerUError(f"mineru task {task_id} ended in status {status!r}")

    if payload.get("error"):
        raise MinerUError(f"mineru error: {str(payload['error'])[:200]}")
    md = _extract_markdown(payload, allow_empty=allow_empty)
    if md is None:
        result_url = payload.get("result_url")
        if result_url:
            result_url = urljoin(MINERU_BASE_URL + "/", result_url)
            try:
                rr = await client().get(
                    result_url,
                    headers=_headers_for_mineru_url(result_url),
                    timeout=30.0,
                )
                md = _extract_markdown_from_result(rr.content, allow_empty=allow_empty)
            except (httpx.HTTPError, ValueError):
                md = None
    if md is None:
        raise MinerUError("mineru returned no markdown (empty results)")
    return md


async def _execute_mineru(
    file_bytes: bytes,
    filename: str,
    budget_s: float,
    max_pages: int | None,
    job_label: str,
    *,
    ocr_mode: str = "auto",
    content_type: str = "application/pdf",
    allow_empty: bool = False,
) -> tuple[str, str] | JSONResponse:
    """Run MinerU v1 with 404 fallback to legacy, mapping failures to 502."""
    try:
        try:
            md = await _run_mineru_v1(
                file_bytes,
                filename,
                budget_s,
                max_pages,
                ocr_mode=ocr_mode,
                allow_empty=allow_empty,
            )
            return md, "v1"
        except UseLegacyMinerU:
            md = await _run_mineru_legacy(
                file_bytes,
                filename,
                budget_s,
                max_pages,
                content_type=content_type,
                allow_empty=allow_empty,
            )
            return md, "legacy"
    except MinerUError as e:
        logger.warning("mineru OCR failed %s: %s", job_label, e)
        return _err(502, str(e))
    except httpx.HTTPError as e:
        logger.warning("mineru OCR transport failed %s: %s", job_label, type(e).__name__)
        return _err(502, f"mineru request failed: {type(e).__name__}")
    except ValueError as e:
        logger.warning("mineru OCR returned invalid JSON %s: %s", job_label, e)
        return _err(502, "mineru returned invalid JSON")


@app.get("/healthz")
async def healthz():
    mineru_ok = False
    api = None
    version = None
    headers = _mineru_headers()
    try:
        r = await client().get(f"{MINERU_BASE_URL}/v1/health", headers=headers, timeout=5.0)
        if r.status_code == 200:
            mineru_ok = True
            api = "v1"
            try:
                version = r.json().get("version")
            except ValueError:
                pass
    except httpx.HTTPError:
        pass
    if not mineru_ok:
        try:
            r = await client().get(f"{MINERU_BASE_URL}/health", headers=headers, timeout=5.0)
            mineru_ok = r.status_code == 200
            if mineru_ok:
                api = "legacy"
        except httpx.HTTPError:
            pass
    return {
        "ok": True,
        "mineru": MINERU_BASE_URL,
        "mineruReachable": mineru_ok,
        "mineruApi": api,
        "mineruVersion": version,
        "mineruAuthConfigured": bool(MINERU_API_KEY),
    }


@app.post("/v1/ocr")
async def image_ocr(request: Request):
    max_bytes = IMAGE_OCR_MAX_BYTES
    image_bytes = await _read_body_limited(request, max_bytes)
    if image_bytes is None:
        return _err(413, f"image exceeds maximum size of {max_bytes} bytes")
    if not image_bytes:
        return _err(400, "empty image body")

    sniffed = _sniff_image_format(image_bytes)
    if sniffed is None:
        return _err(400, "unsupported or invalid image format (expected PNG, JPEG, WebP, or GIF)")
    mime_type, filename = sniffed

    budget_s = _parse_image_timeout_s(request.query_params.get("timeout_ms"))
    job_id = str(uuid.uuid4())
    logger.info("image_ocr job=%s file=%s mime=%s bytes=%d budget=%.0fs",
                job_id, filename, mime_type, len(image_bytes), budget_s)

    result = await _execute_mineru(
        image_bytes,
        filename,
        budget_s,
        None,
        f"image_job={job_id}",
        ocr_mode="ocr",
        content_type=mime_type,
        allow_empty=True,
    )
    if isinstance(result, JSONResponse):
        return result

    md, api = result
    text = (md or "").strip()
    logger.info("mineru image OCR completed job=%s api=%s markdown_chars=%d",
                job_id, api, len(text))
    return {
        "markdown": text,
        "empty": not text,
        "mime_type": mime_type,
        "api": api,
    }


@app.post("/runpod/v2/{pod_id}/runsync")
async def runsync(pod_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return _err(400, "invalid JSON body")
    inp = body.get("input") or {}

    b64 = inp.get("file_content")
    if not b64 or not isinstance(b64, str):
        return _err(400, "input.file_content (base64 pdf) is required")
    try:
        pdf_bytes = base64.b64decode(b64)
    except (binascii.Error, ValueError):
        return _err(400, "input.file_content is not valid base64")
    if not pdf_bytes.startswith(b"%PDF"):
        return _err(400, "decoded file_content is not a PDF")

    filename = _safe_filename(inp.get("filename") or "document.pdf")
    job_id = inp.get("id") or str(uuid.uuid4())

    # firecrawl passes scrapeTimeout in ms; floor at 30s so tiny scrape
    # timeouts don't instantly kill OCR, cap at MINERU_TIMEOUT_S.
    timeout_ms = inp.get("timeout")
    budget_s = min(MINERU_TIMEOUT_S, max(30.0, (timeout_ms or 120000) / 1000.0))
    max_pages = inp.get("max_pages")
    if not (isinstance(max_pages, int) and max_pages > 0):
        max_pages = None

    logger.info("runsync job=%s pod=%s file=%s bytes=%d budget=%.0fs",
                job_id, pod_id, filename, len(pdf_bytes), budget_s)

    result = await _execute_mineru(
        pdf_bytes,
        filename,
        budget_s,
        max_pages,
        f"job={job_id}",
    )
    if isinstance(result, JSONResponse):
        return result

    md, api = result
    logger.info("mineru OCR completed job=%s api=%s markdown_chars=%d",
                job_id, api, len(md))
    return {"id": job_id, "status": "COMPLETED", "output": {"markdown": md}}


@app.get("/runpod/v2/{pod_id}/status/{job_id}")
async def runpod_status(pod_id: str, job_id: str):
    # runsync never returns IN_QUEUE/IN_PROGRESS, so firecrawl never polls —
    # this exists only so an unexpected poll terminates the loop instead of
    # hanging. A non-success status makes the api fall back to pdf-parse.
    return {"id": job_id, "status": "FAILED", "error": "unknown job (adapter is synchronous)"}
