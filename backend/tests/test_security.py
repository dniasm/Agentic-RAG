"""Web hardening (backend/security.py, backend/web.py): host and cross-site checks, security headers, the login
cookie's Secure flag, API docs off, and the page's Content-Security-Policy."""
import base64
import hashlib
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import security
from backend.config.settings import settings
from backend.web import content_security_policy

PUBLIC = "https://laptop.tail1234.ts.net"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "allowed_hosts", "*.ts.net")
    monkeypatch.setattr(settings, "api_docs", False)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(security.SecurityMiddleware)

    @app.get("/api/thing")
    def get_thing():
        return {"ok": True}

    @app.post("/api/thing")
    def post_thing():
        return {"ok": True}

    @app.get("/docs")
    def docs():   # stands in for a docs route that exists: the middleware still hides it
        return {"docs": True}

    return TestClient(app)


def test_only_this_sites_names_are_served(client):
    assert client.get("/api/thing", headers={"host": "laptop.tail1234.ts.net"}).status_code == 200
    for local in ("localhost:8000", "127.0.0.1:8000", "192.168.1.87:5173", "[::1]:8000"):
        assert client.get("/api/thing", headers={"host": local}).status_code == 200, local
    for other in ("evil.example.com", "ts.net", "laptop.ts.net.evil.com", ""):
        assert client.get("/api/thing", headers={"host": other}).status_code == 400, other


def test_a_change_from_another_site_is_refused(client):
    public = {"host": "laptop.tail1234.ts.net"}
    assert client.post("/api/thing", headers={**public, "origin": PUBLIC}).status_code == 200
    assert client.post("/api/thing", headers={**public, "origin": "https://evil.example.com"}).status_code == 403
    assert client.post("/api/thing", headers={**public, "referer": "https://evil.example.com/page"}).status_code == 403
    assert client.post("/api/thing", headers={**public, "origin": "null"}).status_code == 403
    assert client.post("/api/thing", headers=public).status_code == 200            # curl: no Origin, no Referer
    # development: the Vite page (another port, a LAN address) through its proxy
    dev = {"host": "127.0.0.1:8000", "origin": "http://192.168.1.87:5173"}
    assert client.post("/api/thing", headers=dev).status_code == 200
    # but on the public name, a page on the visitor's own machine or network is another site (Origin or Referer)
    for page in ("http://192.168.1.1", "http://localhost:3000"):
        assert client.post("/api/thing", headers={**public, "origin": page}).status_code == 403, page
        assert client.post("/api/thing", headers={**public, "referer": page + "/admin"}).status_code == 403, page
    # reading is never refused for its Origin
    assert client.get("/api/thing", headers={**public, "origin": "https://evil.example.com"}).status_code == 200


def test_security_headers_and_hsts_on_the_public_name_only(client):
    public = client.get("/api/thing", headers={"host": "laptop.tail1234.ts.net"})
    assert public.headers["x-content-type-options"] == "nosniff"
    assert public.headers["referrer-policy"] == "same-origin"
    assert public.headers["x-frame-options"] == "DENY"
    assert public.headers["strict-transport-security"] == security.HSTS
    local = client.get("/api/thing", headers={"host": "localhost:8000"})
    assert local.headers["x-content-type-options"] == "nosniff"
    assert "strict-transport-security" not in local.headers


def test_api_docs_are_off_unless_asked_for(client, monkeypatch):
    for host in ("laptop.tail1234.ts.net", "localhost"):   # not decided by the Host header a visitor sends
        assert client.get("/docs", headers={"host": host}).status_code == 404
    monkeypatch.setattr(settings, "api_docs", True)
    assert client.get("/docs", headers={"host": "localhost"}).status_code == 200


def test_the_login_cookie_is_secure_unless_the_setting_turns_it_off(library_docs_free_signup, monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", True)
    # the Host header doesn't decide: a proxy may pass a local-looking one through from the client
    for base in (PUBLIC, "http://localhost:8000", "http://192.168.1.87:8000"):
        r = library_docs_free_signup(base)
        assert r.status_code == 200, r.text
        cookie = r.headers["set-cookie"].lower()
        assert "; secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie, base
    monkeypatch.setattr(settings, "cookie_secure", False)          # COOKIE_SECURE=false: plain-HTTP development
    r = library_docs_free_signup("http://localhost:8000")
    assert r.status_code == 200, r.text
    assert "; secure" not in r.headers["set-cookie"].lower()


@pytest.fixture
def library_docs_free_signup(monkeypatch, user_db):
    """Sign up through the real app at a given address; the accounts are removed afterwards (the library's tests expect
    to make the first account themselves)."""
    from backend.app import app
    from backend.library import config
    monkeypatch.setattr(config, "SIGNUP_CODE", "let-me-in")
    monkeypatch.setattr(settings, "allowed_hosts", "*.ts.net")   # whatever the machine's .env pins it to
    made = []

    def sign_up(base_url):
        c = TestClient(app, base_url=base_url)
        made.append(f"user_{uuid.uuid4().hex[:8]}")
        return c.post("/api/auth/signup", json={"username": made[-1], "password": "correct horse", "invite": "let-me-in"})
    yield sign_up
    with user_db.tx() as c:
        for name in made:
            c.execute("DELETE FROM users WHERE username = ?", (name,))


def test_the_page_policy_allows_only_its_own_inline_script():
    theme = "\n  try { applyTheme(); } catch (e) {}\n"
    html = (f"<head><script>{theme}</script></head><body>"
            '<script type="module" crossorigin src="/assets/index-abc.js"></script></body>')
    policy = content_security_policy(html)
    digest = base64.b64encode(hashlib.sha256(theme.encode()).digest()).decode()
    script_src = next(p for p in policy.split("; ") if p.startswith("script-src"))
    assert script_src == f"script-src 'self' 'sha256-{digest}'"
    assert "'unsafe-inline'" not in script_src and "frame-ancestors 'none'" in policy
    assert "connect-src 'self'" in policy and "object-src 'none'" in policy
    # pdf.js and its worker are bundled: no CDN, and no blob workers
    assert "worker-src 'self';" in policy + ";" and "jsdelivr" not in policy and "blob:" not in policy.split("img-src")[0]


def test_the_build_has_the_pdf_worker_and_no_cdn():
    """The real build: pdf.js's worker is one of its own files, and nothing in it loads pdf.js from a CDN."""
    from backend.web import DIST
    assets = DIST / "assets"
    if not assets.is_dir():
        pytest.skip("no frontend build (npm run build)")
    assert list(assets.glob("pdf.worker*.mjs")), "the pdf.js worker isn't in the build"
    for js in assets.glob("pdfViewer-*.js"):
        assert "cdn.jsdelivr" not in js.read_text(encoding="utf-8", errors="ignore")


# ---------------------------------------------------------------- 2026-12-11 probes
def test_a_blank_chat_message_is_refused():
    from pydantic import ValidationError
    from backend.models.schemas import ChatRequest
    for blank in ("   ", "\n\t \n"):
        with pytest.raises(ValidationError, match="empty"):
            ChatRequest(message=blank)
    assert ChatRequest(message="  hi  ").message == "  hi  "   # kept as typed


def test_today_is_the_browsers_date_from_the_timezone_header():
    import contextvars
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from backend import tools
    from backend.app import _UserTimezone

    seen = {}

    async def inner(scope, receive, send):
        seen["today"] = tools.today()

    def run(headers):
        import asyncio
        ctx = contextvars.copy_context()   # as each request gets its own
        ctx.run(asyncio.run, _UserTimezone(inner)({"type": "http", "headers": headers}, None, None))
        return seen["today"]

    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):   # UTC+14 and UTC-11: never the same date
        assert run([(b"x-timezone", zone.encode())]) == datetime.now(ZoneInfo(zone)).strftime("%B %d, %Y")
    assert run([(b"x-timezone", b"Not/AZone")]) == run([])   # invalid: the server's date, as before
