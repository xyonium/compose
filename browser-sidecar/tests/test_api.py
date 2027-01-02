from fastapi.testclient import TestClient

from app.browser import BrowserManager, BrowserUnavailableError, QueueFullError
from app.config import Settings
from app.main import create_app
from app.schemas import BrowseResponse, HealthResponse, StepResult


class StubManager:
    def __init__(self, response=None, exc=None, health_state="ready"):
        self.response = response
        self.exc = exc
        self.health_state = health_state
        self.called = False

    def health(self, proxy_running: bool) -> HealthResponse:
        return HealthResponse(
            ok=self.health_state in ("uninitialized", "idle", "ready", "launching", "recycling"),
            engine="playwright+chrome",
            browser_version="131.0.0.0" if self.health_state == "ready" else None,
            state=self.health_state,
            display_available=True,
            chrome_available=True,
            proxy_running=proxy_running,
            active_browses=0,
            queued_browses=0,
        )

    async def browse(self, req):
        self.called = True
        if self.exc:
            raise self.exc
        return self.response

    def start_background_tasks(self):
        self.bg_started = getattr(self, "bg_started", 0) + 1

    async def startup(self):
        pass

    async def shutdown(self):
        self.shutdown_called = getattr(self, "shutdown_called", 0) + 1


def test_healthz_endpoint():
    app = create_app(settings=Settings(), manager=StubManager(), start_proxy=False)
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["engine"] == "playwright+chrome"
        assert body["browser_version"] == "131.0.0.0"
        assert body["display_available"] is True
        assert body["chrome_available"] is True


def test_browse_ssrf_url_returns_400_without_calling_browser():
    mgr = StubManager()
    app = create_app(settings=Settings(), manager=mgr, start_proxy=False)
    with TestClient(app) as client:
        for bad_url in (
            "http://127.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://redis/",
            "http://svc.internal/",
            "file:///etc/passwd",
            "https://user:pass@example.com/",
            "https://example.com:22/",
        ):
            r = client.post("/v1/browse", json={"url": bad_url})
            assert r.status_code == 400, (bad_url, r.status_code, r.text)
            body = r.json()
            assert body["ok"] is False
            assert body["error_code"]
    assert mgr.called is False


def test_browse_validation_error_returns_422():
    app = create_app(settings=Settings(), manager=StubManager(), start_proxy=False)
    with TestClient(app) as client:
        r = client.post("/v1/browse", json={"url": "https://example.com", "unknown": 1})
        assert r.status_code == 422
        r2 = client.post("/v1/browse", json={"url": "https://example.com", "timeout_ms": 100})
        assert r2.status_code == 422
        r3 = client.post("/v1/browse", json={"url": "https://example.com", "text_mode": "invalid"})
        assert r3.status_code == 422


def test_browse_accepts_text_mode_full_and_empty_actions():
    resp = BrowseResponse(ok=True, status=200, title="Doc", text_excerpt="Full text", images=[])
    mgr = StubManager(response=resp)
    app = create_app(settings=Settings(), manager=mgr, start_proxy=False)
    with TestClient(app) as client:
        r = client.post(
            "/v1/browse",
            json={"url": "https://example.com/article", "actions": [], "text_mode": "full"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["images"] == []
        assert body["engine_used"] == "playwright+chrome"
        assert body["text_excerpt"] == "Full text"


def test_browse_queue_full_returns_503():
    app = create_app(
        settings=Settings(),
        manager=StubManager(exc=QueueFullError("Server busy")),
        start_proxy=False,
    )
    with TestClient(app) as client:
        r = client.post("/v1/browse", json={"url": "https://example.com"})
        assert r.status_code == 503
        assert r.json()["error_code"] == "queue_full"


def test_browse_unavailable_returns_503():
    app = create_app(
        settings=Settings(),
        manager=StubManager(exc=BrowserUnavailableError("Chrome missing")),
        start_proxy=False,
    )
    with TestClient(app) as client:
        r = client.post("/v1/browse", json={"url": "https://example.com"})
        assert r.status_code == 503
        assert r.json()["error_code"] == "browser_unavailable"


def test_browse_partial_failure_returns_200_ok_false():
    partial = BrowseResponse(
        ok=False,
        final_url="https://example.com",
        status=200,
        title="Example",
        steps=[
            StepResult(index=0, type="screenshot", ok=True, duration_ms=120),
            StepResult(
                index=1,
                type="click",
                ok=False,
                duration_ms=40,
                error_code="element_not_found",
                error_message="No matching element",
                candidates=0,
            ),
        ],
        error_code="element_not_found",
        error_message="No matching element",
    )
    app = create_app(settings=Settings(), manager=StubManager(response=partial), start_proxy=False)
    with TestClient(app) as client:
        r = client.post("/v1/browse", json={"url": "https://example.com"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False
        assert body["error_code"] == "element_not_found"
        assert len(body["steps"]) == 2


def test_browse_unexpected_error_hides_traceback():
    app = create_app(
        settings=Settings(),
        manager=StubManager(exc=RuntimeError("secret internal path /etc/foo")),
        start_proxy=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post("/v1/browse", json={"url": "https://example.com"})
        assert r.status_code == 500
        text = r.text
        assert "Traceback" not in text
        assert "/etc/foo" not in text
        assert r.json()["error_code"] == "internal_error"


def test_lifespan_starts_background_tasks_without_warm_start_and_reports_idle_healthy():
    mgr = StubManager(health_state="idle")
    app = create_app(settings=Settings(), manager=mgr, start_proxy=False, warm_start=False)
    with TestClient(app) as client:
        assert getattr(mgr, "bg_started", 0) == 1
        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["state"] == "idle"
        assert "requests_since_launch" in body
        assert "total_requests" in body
        assert "browser_uptime_s" in body
        assert "rss_mb" in body
        assert "idle_shutdowns" in body
        assert "recycles" in body
    assert getattr(mgr, "shutdown_called", 0) == 1
