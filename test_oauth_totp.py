"""Strict (TOTP) mode of gdata_oauth, and that it stays off unless configured."""
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gdata_oauth as oauth

SECRET = base64.b32encode(b"12345678901234567890").decode()
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
CHATGPT = "https://chatgpt.com/connector/oauth/abc_DEF-123"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
NOW = 1_800_000_000.0


@pytest.fixture
def client(tmp_path, monkeypatch):
    key = tmp_path / "totp.key"
    key.write_text(SECRET + "\n")
    monkeypatch.setattr(oauth, "TOTP_SECRET_FILE", str(key))
    monkeypatch.setattr(oauth, "_store", oauth._TokenStore(str(tmp_path / "tokens.json")))
    monkeypatch.setattr(oauth.time, "time", lambda: NOW)
    app = FastAPI()
    app.include_router(oauth.router)
    return TestClient(app, follow_redirects=False)


def code_now(offset=0):
    return oauth.totp_at(b"12345678901234567890", int(NOW // 30) + offset)


def register(client, uri=CLAUDE):
    return client.post("/oauth/register", json={"redirect_uris": [uri], "token_endpoint_auth_method": "none"})


def params(client_id, uri=CLAUDE, **extra):
    return {"client_id": client_id, "redirect_uri": uri, "state": "s&x=1",
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", **extra}


def test_rfc6238_vectors():
    key = b"12345678901234567890"
    assert oauth.totp_at(key, 59 // 30) == "287082"
    assert oauth.totp_at(key, 1111111109 // 30) == "081804"


@pytest.mark.parametrize("uri", [
    "http://evil.example/cb", "javascript:alert(1)", "https://", "/relative",
    "https://claude.ai@evil.example/cb", CLAUDE + "#frag", "https://evil.example\\@claude.ai/",
])
def test_bad_redirects_refused(client, uri):
    assert register(client, uri).status_code == 400
    assert client.get("/oauth/authorize", params=params("gdata", uri)).status_code == 400
    assert client.post("/oauth/authorize", data=params("gdata", uri, totp=code_now())).status_code == 400


def test_page_says_whether_address_is_new(client):
    cid = register(client).json()["client_id"]
    assert "New address" in client.get("/oauth/authorize", params=params(cid)).text
    client.post("/oauth/authorize", data=params(cid, totp=code_now()))
    assert "approved this address before" in client.get("/oauth/authorize", params=params(cid)).text


def test_unregistered_codex_refused(client):
    assert client.get("/oauth/authorize", params=params("codex-anything")).status_code == 400
    r = client.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "codex-anything", "code": "x"})
    assert r.status_code == 401


def test_registered_client_bound_to_its_redirect(client):
    cid = register(client).json()["client_id"]
    assert client.get("/oauth/authorize", params=params(cid, CHATGPT)).status_code == 400


def test_full_flow(client):
    cid = register(client, CHATGPT).json()["client_id"]
    page = client.get("/oauth/authorize", params=params(cid, CHATGPT))
    assert page.status_code == 200 and CHATGPT in page.text and "location" not in page.headers
    r = client.post("/oauth/authorize", data=params(cid, CHATGPT, totp=code_now()))
    assert r.status_code == 303
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["state"] == ["s&x=1"]
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": cid, "code": query["code"][0],
        "redirect_uri": CHATGPT, "code_verifier": VERIFIER})
    assert token.status_code == 200 and oauth.validate_token(token.json()["access_token"])


def test_code_cannot_be_reused_and_failures_lock(client):
    cid = register(client).json()["client_id"]
    assert client.post("/oauth/authorize", data=params(cid, totp=code_now())).status_code == 303
    assert client.post("/oauth/authorize", data=params(cid, totp=code_now())).status_code == 401
    for _ in range(5):
        assert client.post("/oauth/authorize", data=params(cid, totp="000000")).status_code == 401
    r = client.post("/oauth/authorize", data=params(cid, totp=code_now(1)))
    assert r.status_code == 401 and "Too many" in r.text


def test_missing_and_non_ascii_code_refused(client):
    cid = register(client).json()["client_id"]
    for value in ("", "١٢٣٤٥٦"):
        assert client.post("/oauth/authorize", data=params(cid, totp=value)).status_code == 401


def test_values_are_escaped(client):
    cid = register(client).json()["client_id"]
    page = client.get("/oauth/authorize", params={**params(cid), "state": '"><script>x</script>'})
    assert "<script>" not in page.text


def test_enrolment_closes_after_confirmation(client):
    assert SECRET[:4] in client.get("/oauth/authorize/enrol").text
    assert client.post("/oauth/authorize/enrol", data={"totp": "000000"}).status_code == 401
    assert client.post("/oauth/authorize/enrol", data={"totp": code_now()}).status_code == 200
    assert not shows_key(client)
    assert client.post("/oauth/authorize/enrol", data={"totp": code_now(1)}).status_code == 404


def test_approval_closes_enrolment(client):
    cid = register(client).json()["client_id"]
    client.post("/oauth/authorize", data=params(cid, totp="000000"))
    assert shows_key(client)
    assert client.post("/oauth/authorize", data=params(cid, totp=code_now())).status_code == 303
    assert not shows_key(client)


def test_reset_needs_current_code(client):
    reset = "/oauth/authorize/enrol/reset"
    assert client.post(reset, data={"totp": code_now()}).status_code == 404  # not enrolled
    cid = register(client).json()["client_id"]
    client.post("/oauth/authorize", data=params(cid, totp=code_now()))
    token = oauth.issue_token()
    for bad in ("", "000000", code_now()):  # the last one is already used
        assert client.post(reset, data={"totp": bad}).status_code == 401
    assert oauth._totp_secret() == SECRET and oauth.validate_token(token)
    r = client.post(reset, data={"totp": code_now(1)})
    assert r.status_code == 303 and r.headers["location"] == "../enrol"
    assert oauth._totp_secret() != SECRET and not oauth.validate_token(token)
    assert oauth._get_store().get_client(cid) is None
    assert "Add to your authenticator" in client.get("/oauth/authorize/enrol").text


def shows_key(client):
    text = client.get("/oauth/authorize/enrol").text
    return "otpauth" in text and SECRET[:4] in text


def test_off_unless_configured(client, monkeypatch):
    monkeypatch.setattr(oauth, "TOTP_SECRET_FILE", "")
    r = client.get("/oauth/authorize", params=params("codex-anything", "https://example.net/cb"))
    assert r.status_code == 302
    assert client.get("/oauth/authorize/enrol").status_code == 404
