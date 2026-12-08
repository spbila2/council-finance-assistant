"""OWASP Top 10 (2025) hardening: one test per finding of the security review (docs/security-review.md)."""
import base64
import hashlib
import re
from dataclasses import replace

import pytest

from app import config, limits
from app.db import Invoice
from app.tools.invoices import log_invoice

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode()


@pytest.fixture(autouse=True)
def _fresh_login_counter():
    limits.clear_login_failures()
    yield
    limits.clear_login_failures()


# A07 Authentication failures --------------------------------------------------------------------------
def test_repeated_wrong_passwords_are_throttled_and_a_good_one_is_blocked_too(client):
    client.cookies.clear()
    codes = [client.post("/api/login", json={"name": "Eve", "password": f"guess{i}"}).status_code for i in range(10)]
    assert codes[:limits.LOGIN_MAX_FAILURES] == [401] * limits.LOGIN_MAX_FAILURES
    assert set(codes[limits.LOGIN_MAX_FAILURES:]) == {429}
    assert client.post("/api/login", json={"name": "Eve", "password": "test-pass"}).status_code == 429


def test_a_colleague_with_a_typo_does_not_lock_the_rest_of_the_office(client):
    for _ in range(limits.LOGIN_MAX_FAILURES):
        client.post("/api/login", json={"name": "Dana", "password": "typo"})
    assert client.post("/api/login", json={"name": "Dana", "password": "test-pass"}).status_code == 429
    assert client.post("/api/login", json={"name": "Yossi", "password": "test-pass"}).status_code == 200


def test_changing_the_name_does_not_dodge_the_address_ceiling(client):
    codes = [client.post("/api/login", json={"name": f"Name{i}", "password": "x"}).status_code
             for i in range(limits.LOGIN_MAX_FAILURES_ADDRESS + 3)]
    assert codes[-1] == 429 and 401 in codes
    assert client.post("/api/login", json={"name": "Dana", "password": "test-pass"}).status_code == 429


def test_a_successful_login_resets_the_counter(client):
    for _ in range(3):
        client.post("/api/login", json={"name": "Dana", "password": "bad"})
    assert client.post("/api/login", json={"name": "Dana", "password": "test-pass"}).status_code == 200
    assert not any(k.endswith("|dana") for k in limits._login_failures)


def test_a_forged_forwarded_for_header_does_not_dodge_the_throttle(client):
    # Locally nothing in front of the app sets these headers, so a caller's values are ignored.
    for i in range(limits.LOGIN_MAX_FAILURES):
        client.post("/api/login", json={"name": "Eve", "password": "x"},
                    headers={"X-Forwarded-For": f"1.1.1.{i}", "X-Real-IP": f"2.2.2.{i}"})
    r = client.post("/api/login", json={"name": "Eve", "password": "x"}, headers={"X-Real-IP": "3.3.3.3"})
    assert r.status_code == 429


def test_behind_the_railway_proxy_the_real_ip_is_the_client_not_the_edge(client, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "settings", replace(main.settings, environment="production"))
    # The edge node differs from request to request; the client address does not.
    for i in range(limits.LOGIN_MAX_FAILURES):
        client.post("/api/login", json={"name": "Eve", "password": "x"},
                    headers={"X-Real-IP": "46.0.0.1", "X-Forwarded-For": f"46.0.0.1, 152.233.13.{i}"})
    r = client.post("/api/login", json={"name": "Eve", "password": "x"},
                    headers={"X-Real-IP": "46.0.0.1", "X-Forwarded-For": "46.0.0.1, 152.233.12.99"})
    assert r.status_code == 429
    other = client.post("/api/login", json={"name": "Eve", "password": "x"}, headers={"X-Real-IP": "46.0.0.2"})
    assert other.status_code == 401  # a different client address is counted on its own


# A02 Security misconfiguration ------------------------------------------------------------------------
def _env(monkeypatch, **values):
    for name in ("APP_ENV", "APP_PASSWORD", "APP_SECRET", "ANTHROPIC_API_KEY", "MODEL_PROVIDER", "RAILWAY_PROJECT_ID",
                 "RAILWAY_ENVIRONMENT_NAME"):
        monkeypatch.delenv(name, raising=False)
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def test_production_refuses_to_start_without_real_secrets(monkeypatch):
    _env(monkeypatch, APP_ENV="production", MODEL_PROVIDER="fake")
    with pytest.raises(RuntimeError, match="Missing"):
        config.load_settings()
    _env(monkeypatch, APP_ENV="production", MODEL_PROVIDER="fake", APP_PASSWORD="council", APP_SECRET="s" * 32)
    with pytest.raises(RuntimeError, match="known default"):
        config.load_settings()
    _env(monkeypatch, APP_ENV="production", MODEL_PROVIDER="fake", APP_PASSWORD="a-real-passphrase", APP_SECRET="short")
    with pytest.raises(RuntimeError, match="32"):
        config.load_settings()


def test_a_railway_deploy_without_app_env_is_production_not_local(monkeypatch):
    _env(monkeypatch, RAILWAY_PROJECT_ID="p1", MODEL_PROVIDER="fake")
    with pytest.raises(RuntimeError):
        config.load_settings()
    _env(monkeypatch, RAILWAY_PROJECT_ID="p1", MODEL_PROVIDER="fake", APP_PASSWORD="a-real-passphrase", APP_SECRET="s" * 32)
    assert config.load_settings().environment == "production"


def test_security_headers_on_pages_static_files_and_the_api(client):
    for path in ("/", "/static/app.js", "/health"):
        h = client.get(path).headers
        assert "script-src 'self';" in h["content-security-policy"], path
        assert "http" not in h["content-security-policy"], path  # no other host is allowed anything
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
        assert h["referrer-policy"] == "no-referrer"


def test_the_map_of_the_api_is_not_published(client):
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 404, path


def test_production_refuses_a_short_team_password(monkeypatch):
    base = dict(APP_ENV="production", MODEL_PROVIDER="fake", APP_SECRET="s" * 32)
    for short in ("1234", "x" * (config.MIN_PASSWORD_LENGTH - 1)):
        _env(monkeypatch, APP_PASSWORD=short, **base)
        with pytest.raises(RuntimeError, match="shorter than 12"):
            config.load_settings()
    _env(monkeypatch, APP_PASSWORD="x" * config.MIN_PASSWORD_LENGTH, **base)
    assert config.load_settings().environment == "production"


def test_a_session_lasts_one_working_day(monkeypatch):
    monkeypatch.delenv("SESSION_HOURS", raising=False)
    _env(monkeypatch, APP_ENV="local", MODEL_PROVIDER="fake")
    assert config.load_settings().session_hours == 12


def test_health_is_public_and_says_nothing_about_the_setup(client):
    assert client.get("/health").json() == {"status": "ok"}


# A05 Injection (XSS) and A03 supply chain -------------------------------------------------------------
VENDOR = {  # file -> the fingerprint of the published release
    "marked-12.0.2.min.js": "/TQbtLCAerC3jgaim+N78RZSDYV7ryeoBCVqTuzRrFec2akfBkHS7ACQ3PQhvMVi",
    "purify-3.5.1.min.js": "0wW2WsM7JTc/TTsxe+kNSzU+dvZH64ADzDeTAofsegjyZ0zHFqR13c2PNlRYidAV",
}


def test_every_script_is_our_own_file_and_the_libraries_are_the_published_ones(client):
    sources = re.findall(r'<script[^>]+src="([^"]+)"', client.get("/").text)
    assert sources and all(src.startswith("/static/") for src in sources)
    for name, fingerprint in VENDOR.items():
        assert f"/static/vendor/{name}" in sources
        served = client.get(f"/static/vendor/{name}").content
        assert base64.b64encode(hashlib.sha384(served).digest()).decode() == fingerprint


def test_the_ui_cleans_the_model_reply_before_it_becomes_html(client):
    js = client.get("/static/app.js").text
    assert "DOMPurify.sanitize(marked.parse(" in js
    assert "return marked.parse" not in js  # the unsanitised path is gone


# A06 Insecure design: uploads -------------------------------------------------------------------------
def test_a_body_larger_than_any_valid_request_is_refused_before_it_is_read(client, logged_in):
    r = client.post("/api/chat", content=b"x" * (20 * 1024 * 1024), headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_a_chunked_body_without_content_length_is_cut_off_at_the_limit(client, logged_in):
    from app import main

    def chunks():  # a generator body is sent chunked, with no Content-Length header
        for _ in range(main.MAX_BODY_BYTES // (1024 * 1024) + 3):
            yield b"x" * (1024 * 1024)

    r = client.post("/api/chat", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert "content-security-policy" in r.headers  # the refusal carries the security headers too


def test_a_normal_chunked_request_still_works(client, logged_in, fake):
    def chunks():
        yield b'{"message": "hel'
        yield b'lo"}'

    r = client.post("/api/chat", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 200


def test_image_field_is_length_bounded_by_the_schema(client, logged_in):
    huge = "A" * (limits.max_b64_chars() + 1)
    r = client.post("/api/chat", json={"message": "hi", "image": {"media_type": "image/png", "data": huge}})
    assert r.status_code in (413, 422)


@pytest.mark.parametrize("payload", [base64.b64encode(b"<script>alert(1)</script>").decode(),
                                     base64.b64encode(b"GIF89a" + b"0" * 9).decode(), "not base64!!"])
def test_bytes_that_are_not_the_claimed_image_type_are_refused(client, logged_in, fake, payload):
    r = client.post("/api/chat", json={"message": "invoice", "image": {"media_type": "image/png", "data": payload}})
    assert r.status_code == 400


def test_a_real_png_still_goes_through(client, logged_in, fake):
    assert client.post("/api/chat", json={"message": "invoice", "image": {"media_type": "image/png", "data": PNG}}).status_code == 200


# A04 / A09 secrets and logging ------------------------------------------------------------------------
def test_cron_secret_is_checked_and_a_refusal_is_logged(client, caplog):
    with caplog.at_level("WARNING", logger="app.security"):
        assert client.post("/internal/digest").status_code == 401
        assert client.post("/internal/digest", headers={"X-Cron-Secret": "wrong"}).status_code == 401
    assert "X-Cron-Secret" in caplog.text
    assert client.post("/internal/digest", headers={"X-Cron-Secret": "cron-test"}).status_code == 200


def test_a_failed_login_is_logged_with_the_address_but_not_the_password(client, caplog):
    client.cookies.clear()
    with caplog.at_level("WARNING", logger="app.security"):
        client.post("/api/login", json={"name": "Mallory", "password": "hunter2-secret"})
    assert "failed login" in caplog.text and "Mallory" in caplog.text and "hunter2-secret" not in caplog.text


def test_session_cookie_is_secure_outside_local(client, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "settings", replace(main.settings, environment="staging"))
    r = client.post("/api/login", json={"name": "Dana", "password": "test-pass"})
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie


# A10 Exceptional conditions ---------------------------------------------------------------------------
def test_a_failing_tool_does_not_leak_exception_details(db, monkeypatch):
    from app.tools import budget, registry

    def boom(*a, **k):
        raise ValueError("SECRET-INTERNAL-DETAIL postgres://user:pw@host")

    monkeypatch.setattr(budget, "budget_query", boom)
    out = registry.execute("budget_query", {"metric": "spent", "group_by": "none"}, db)
    assert "SECRET" not in out and "ValueError" not in out and "error" in out


# A08 Integrity ----------------------------------------------------------------------------------------
def test_the_model_cannot_file_an_invoice_under_a_history_reference(db):
    row = log_invoice(db, supplier="החשמל", invoice_number="SEC-1", amount=20000, invoice_date="2026-03-01",
                      source_ref="history-evil")
    assert row["source_ref"] is None
    db.query(Invoice).filter_by(invoice_number="SEC-1").delete()
    db.commit()


def test_the_failed_login_log_shows_the_proxy_headers_but_not_cookies(client, caplog):
    client.cookies.clear()
    with caplog.at_level("WARNING", logger="app.security"):
        client.post("/api/login", json={"name": "Mallory", "password": "bad"},
                    headers={"X-Real-IP": "203.0.113.7", "X-Forwarded-For": "203.0.113.7, 10.0.0.1", "Cookie": "bc_session=SECRET"})
    assert "203.0.113.7" in caplog.text and "x-real-ip" in caplog.text and "SECRET" not in caplog.text
