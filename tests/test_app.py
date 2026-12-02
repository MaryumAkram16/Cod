"""Accounts, per-seller isolation and storage. Runs on SQLite, and on Postgres when TEST_DATABASE_URL is set."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import accounts
import app as app_module
import db as db_module
import manage

SAMPLE = (Path(__file__).resolve().parent.parent / "sample.csv").read_bytes()
PASSWORD = "correct horse battery"


@pytest.fixture(params=["sqlite", "postgres"])
def storage(request, tmp_path, monkeypatch):
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    if request.param == "postgres":
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        monkeypatch.setenv("DATABASE_URL", url)
        import psycopg
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("COD_RESOLVE_DB", str(tmp_path / "cases.sqlite3"))
    db_module._ready.clear()
    with closing(db_module.connect()) as db, db:
        accounts.create_seller(db, "a@example.com", PASSWORD)
        accounts.create_seller(db, "b@example.com", PASSWORD)
    return request.param


def signed_in(email):
    c = TestClient(app_module.app)
    r = c.post("/api/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def a(storage):
    return signed_in("a@example.com")


@pytest.fixture
def b(storage):
    return signed_in("b@example.com")


def import_sample(client):
    r = client.post("/api/imports", content=SAMPLE)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("method,url", [
    ("get", "/api/cases"), ("post", "/api/imports"), ("get", "/api/export"), ("get", "/api/agent"),
    ("post", "/api/cases/1/analyze"), ("post", "/api/cases/1/approve"), ("post", "/api/cases/1/events"),
])
def test_requires_sign_in(storage, method, url):
    assert getattr(TestClient(app_module.app), method)(url).status_code == 401


def test_home_is_public(storage):
    assert TestClient(app_module.app).get("/").status_code == 200


def test_wrong_password_and_lockout(storage):
    c = TestClient(app_module.app)
    for _ in range(accounts.MAX_FAILURES):
        assert c.post("/api/login", json={"email": "a@example.com", "password": "nope"}).status_code == 401
    r = c.post("/api/login", json={"email": "a@example.com", "password": PASSWORD})
    assert r.status_code == 429
    # Other accounts are unaffected.
    assert c.post("/api/login", json={"email": "b@example.com", "password": PASSWORD}).status_code == 200


def test_session_cookie_is_httponly(storage):
    r = TestClient(app_module.app).post("/api/login", json={"email": "A@Example.com ", "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_logout_ends_session(a):
    assert a.get("/api/me").json()["email"] == "a@example.com"
    a.post("/api/logout")
    assert a.get("/api/me").status_code == 401


def test_cross_site_post_blocked(a):
    r = a.post("/api/imports", content=SAMPLE, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_sellers_only_see_their_own_cases(a, b):
    assert import_sample(a) == {"imported": 3, "duplicates": 0, "skipped": [], "skipped_count": 0}
    assert b.get("/api/cases").json() == []
    # The same report imported by another seller creates that seller's own cases.
    assert import_sample(b) == {"imported": 3, "duplicates": 0, "skipped": [], "skipped_count": 0}
    ids_a = {c["id"] for c in a.get("/api/cases").json()}
    ids_b = {c["id"] for c in b.get("/api/cases").json()}
    assert len(ids_a) == len(ids_b) == 3 and not ids_a & ids_b


def test_cannot_touch_another_sellers_case(a, b):
    import_sample(a)
    case_id = a.get("/api/cases").json()[0]["id"]
    assert a.post(f"/api/cases/{case_id}/analyze").status_code == 200
    assert b.post(f"/api/cases/{case_id}/analyze").status_code == 404
    assert b.post(f"/api/cases/{case_id}/approve", json={"buyer_message": "x", "courier_message": "x"}).status_code == 404
    assert b.post(f"/api/cases/{case_id}/events", json={"kind": "buyer_reply", "text": "cancel"}).status_code == 404
    # A's plan and timeline are untouched.
    case = next(c for c in a.get("/api/cases").json() if c["id"] == case_id)
    assert case["plan"] is not None and [e["kind"] for e in case["events"]] == ["imported"]


def test_full_flow_and_export_scoped(a, b):
    import_sample(a)
    case = a.get("/api/cases").json()[0]
    plan = a.post(f"/api/cases/{case['id']}/analyze").json()
    r = a.post(f"/api/cases/{case['id']}/approve", json={"buyer_message": plan["draft"], "courier_message": plan["courier_draft"]})
    assert r.status_code == 200, r.text
    assert a.post(f"/api/cases/{case['id']}/events", json={"kind": "buyer_reply", "text": "nahi chahiye"}).status_code == 200
    plan = a.post(f"/api/cases/{case['id']}/analyze").json()
    assert plan["next_step"] == "recommend_return"
    export_a = a.get("/api/export").text.strip().splitlines()
    assert len(export_a) == 2 and case["tracking_ref"] in export_a[1]
    assert b.get("/api/export").text.strip().splitlines() == export_a[:1]


def test_demo_tools_off_by_default(a, monkeypatch):
    monkeypatch.setattr(app_module, "DEMO", False)
    assert a.post("/api/clock", json={"hours": 24}).status_code == 404
    assert a.post("/api/reset").status_code == 404
    assert a.get("/api/me").json()["demo_tools"] is False


def test_demo_reset_and_clock_are_per_seller(a, b, monkeypatch):
    monkeypatch.setattr(app_module, "DEMO", True)
    import_sample(a)
    import_sample(b)
    a.post("/api/clock", json={"hours": 48})
    assert a.get("/api/cases").json()[0]["now"] > b.get("/api/cases").json()[0]["now"]
    assert b.post("/api/reset").status_code == 200
    assert b.get("/api/cases").json() == []
    assert len(a.get("/api/cases").json()) == 3


def test_vercel_without_database_url_refuses_to_store(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    r = TestClient(app_module.app).get("/api/cases")
    assert r.status_code == 503 and "DATABASE_URL" in r.json()["detail"]


def test_legacy_single_user_database_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as old:
        old.execute("CREATE TABLE cases (id INTEGER PRIMARY KEY, tracking_ref TEXT)")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("COD_RESOLVE_DB", str(path))
    r = TestClient(app_module.app).post("/api/login", json={"email": "a@example.com", "password": PASSWORD})
    assert r.status_code == 503 and "single-user demo" in r.json()["detail"]


def test_manage_create_seller_and_reset_password(storage, monkeypatch, capsys):
    monkeypatch.setenv("COD_RESOLVE_PASSWORD", "another long password")
    manage.main(["create-seller", "New@Example.com"])
    signed_in_new = TestClient(app_module.app)
    assert signed_in_new.post("/api/login", json={"email": "new@example.com", "password": "another long password"}).status_code == 200
    monkeypatch.setenv("COD_RESOLVE_PASSWORD", "a brand new password")
    manage.main(["reset-password", "new@example.com"])
    assert signed_in_new.get("/api/me").status_code == 401  # signed out everywhere
    with pytest.raises(SystemExit):
        manage.main(["create-seller", "new@example.com"])
    monkeypatch.setenv("COD_RESOLVE_PASSWORD", "short")
    with pytest.raises(SystemExit):
        manage.main(["create-seller", "other@example.com"])


# ---------------------------------------------------------------- self-service sign-up

def signup(client, email, password=PASSWORD, code="", ip="203.0.113.7"):
    return client.post("/api/signup", json={"email": email, "password": password, "code": code},
                       headers={"x-forwarded-for": ip})


def test_signup_closed_by_default(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", False)
    c = TestClient(app_module.app)
    assert c.get("/api/config").json() == {"signup": False, "signup_code_required": False}
    assert signup(c, "judge@example.com").status_code == 404


def test_signup_creates_private_account_and_signs_in(storage, a, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "")
    import_sample(a)
    judge = TestClient(app_module.app)
    r = signup(judge, "Judge@Example.com")
    assert r.status_code == 201 and "httponly" in r.headers["set-cookie"].lower()
    assert judge.get("/api/me").json()["email"] == "judge@example.com"
    assert judge.get("/api/cases").json() == []          # can't see seller A's parcels
    # Can sign in again later with the same password.
    assert TestClient(app_module.app).post("/api/login", json={"email": "judge@example.com", "password": PASSWORD}).status_code == 200


def test_signup_validation(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "")
    c = TestClient(app_module.app)
    assert signup(c, "a@example.com").status_code == 409          # already exists
    assert signup(c, "short@example.com", password="short").status_code == 422
    assert signup(c, "not-an-email").status_code == 422


def test_signup_invite_code(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "BUILD2026")
    c = TestClient(app_module.app)
    assert c.get("/api/config").json() == {"signup": True, "signup_code_required": True}
    assert signup(c, "judge@example.com").status_code == 403
    assert signup(c, "judge@example.com", code="wrong").status_code == 403
    assert signup(c, "judge@example.com", code=" BUILD2026 ").status_code == 201


def test_signup_rate_limited_per_network(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "")
    c = TestClient(app_module.app)
    for i in range(accounts.SIGNUPS_PER_HOUR):
        assert signup(c, f"judge{i}@example.com").status_code == 201
    assert signup(c, "one-more@example.com").status_code == 429
    assert signup(c, "other-network@example.com", ip="198.51.100.9").status_code == 201


# ---------------------------------------------------------------- messy imports and sample reports

def test_import_reports_skipped_rows(a):
    r = a.post("/api/imports", content=b"AWB;Status\nX-1;CNEE REFUSED\nX-2;Delivered\n;Refused\n")
    assert r.status_code == 200
    body = r.json()
    assert body["imported"] == 1 and body["skipped_count"] == 2
    assert [s["line"] for s in body["skipped"]] == [3, 4]
    case = a.get("/api/cases").json()[0]
    assert case["courier_status"] == "Customer refused"
    assert "“CNEE REFUSED” → Customer refused" in case["events"][0]["text"]


def test_import_with_nothing_usable(a):
    r = a.post("/api/imports", content=b"name,city\nAli,Lahore\n")
    assert r.status_code == 422 and "tracking number column" in r.json()["detail"]


def test_samples_are_listed_and_downloadable(storage):
    c = TestClient(app_module.app)
    samples = c.get("/api/samples").json()
    assert len(samples) == 5
    for s in samples:
        r = c.get(s["url"])
        assert r.status_code == 200 and len(r.content) > 50
    assert c.get("/samples/../app.py").status_code == 404
    assert c.get("/samples/nope.csv").status_code == 404


def test_every_sample_imports_through_the_api(a):
    for s in TestClient(app_module.app).get("/api/samples").json():
        r = a.post("/api/imports", content=TestClient(app_module.app).get(s["url"]).content)
        assert r.status_code == 200 and r.json()["imported"] >= 4, (s["name"], r.text)


def test_demo_signup_starts_with_a_random_sample(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "")
    monkeypatch.setattr(app_module, "DEMO", True)
    judge = TestClient(app_module.app)
    r = signup(judge, "judge@example.com")
    sample = r.json()["sample"]
    assert sample["imported"] >= 4 and sample["title"]
    assert len(judge.get("/api/cases").json()) == sample["imported"]


def test_real_signup_starts_empty(storage, monkeypatch):
    monkeypatch.setattr(app_module, "SIGNUP", True)
    monkeypatch.setattr(app_module, "SIGNUP_CODE", "")
    monkeypatch.setattr(app_module, "DEMO", False)
    seller = TestClient(app_module.app)
    assert signup(seller, "seller@example.com").json()["sample"] is None
    assert seller.get("/api/cases").json() == []
