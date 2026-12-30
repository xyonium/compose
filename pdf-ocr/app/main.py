"""pdf-ocr — RunPod-MU-compatible OCR adapter backed by a self-hosted MinerU API.

firecrawl's api compat preload wraps its pdf-parse fallback and speaks the
RunPod serverless contract — POST /runpod/v2/{pod_id}/runsync taking
{input: {file_content: <base64 pdf>, ...}} and returning
{id, status: "COMPLETED", output: {markdown}}. This service implements that
contract and forwards the PDF to a MinerU server.

MinerU 4.x exposes /v1/tasks: create a task, upload the PDF to the per-file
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


def _extract_markdown(payload: dict) -> str | None:
    """MinerU 3.x /file_parse response shape."""
    results = payload.get("results") or {}
    parts = [
        v.get("md_content", "")
        for v in results.values()
        if isinstance(v, dict) and v.get("md_content")
    ]
    md = "\n\n".join(parts).strip()
    return md or None


def _extract_markdown_from_result(content: bytes) -> str | None:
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
                return md or None
        except (zipfile.BadZipFile, OSError):
            return None
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        for key in ("markdown", "md_content", "text"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return _extract_markdown(payload)
    return None


async def _run_mineru_v1(pdf_bytes: bytes, filename: str, budget_s: float,
                         max_pages: int | None) -> str:
    """MinerU 4.x /v1/tasks flow: create -> upload -> poll -> download zip."""
    file_entry: dict = {"file_name": filename, "bytes": len(pdf_bytes)}
    if max_pages:
        # MinerU page ranges are 1-based inclusive.
        file_entry["page_range"] = f"1-{max_pages}"
    create_body: dict = {
        "files": [file_entry],
        "output_formats": ["default"],
        "ocr_mode": "auto",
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
        content=pdf_bytes,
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
    md = _extract_markdown_from_result(rr.content)
    if md is None:
        raise MinerUError("mineru result zip has no markdown.md")
    return md


async def _run_mineru_legacy(pdf_bytes: bytes, filename: str, budget_s: float,
                              max_pages: int | None) -> str:
    """MinerU 3.x /file_parse fallback."""
    data: dict[str, str] = {"return_md": "true", "backend": MINERU_BACKEND}
    if max_pages:
        # MinerU 3.x end_page_id is 0-based inclusive.
        data["end_page_id"] = str(max_pages - 1)

    r = await client().post(
        f"{MINERU_BASE_URL}/file_parse",
        headers=_mineru_headers(),
        files=[("files", (filename, pdf_bytes, "application/pdf"))],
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
    md = _extract_markdown(payload)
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
                md = _extract_markdown_from_result(rr.content)
            except (httpx.HTTPError, ValueError):
                md = None
    if md is None:
        raise MinerUError("mineru returned no markdown (empty results)")
    return md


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

    try:
        try:
            md = await _run_mineru_v1(pdf_bytes, filename, budget_s, max_pages)
            api = "v1"
        except UseLegacyMinerU:
            md = await _run_mineru_legacy(pdf_bytes, filename, budget_s, max_pages)
            api = "legacy"
    except MinerUError as e:
        logger.warning("mineru OCR failed job=%s: %s", job_id, e)
        return _err(502, str(e))
    except httpx.HTTPError as e:
        logger.warning("mineru OCR transport failed job=%s: %s", job_id, type(e).__name__)
        return _err(502, f"mineru request failed: {type(e).__name__}")
    except ValueError as e:
        logger.warning("mineru OCR returned invalid JSON job=%s: %s", job_id, e)
        return _err(502, "mineru returned invalid JSON")

    logger.info("mineru OCR completed job=%s api=%s markdown_chars=%d",
                job_id, api, len(md))
    return {"id": job_id, "status": "COMPLETED", "output": {"markdown": md}}


@app.get("/runpod/v2/{pod_id}/status/{job_id}")
async def runpod_status(pod_id: str, job_id: str):
    # runsync never returns IN_QUEUE/IN_PROGRESS, so firecrawl never polls —
    # this exists only so an unexpected poll terminates the loop instead of
    # hanging. A non-success status makes the api fall back to pdf-parse.
    return {"id": job_id, "status": "FAILED", "error": "unknown job (adapter is synchronous)"}
