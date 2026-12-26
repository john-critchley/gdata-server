"""
gdata_oauth.py — minimal OAuth 2.1 authorization server for gdata MCP access.

Single user, single client.  Supports authorization_code + PKCE (S256 only).
Access tokens live 30 days; auth codes expire in 5 minutes.

Required environment variables (put in ~/.oauth_env, sourced at startup):
  OAUTH_CLIENT_ID      — client identifier, must match Claude.ai connector setting
  OAUTH_CLIENT_SECRET  — client secret, must match Claude.ai connector setting
  OAUTH_PASSWORD       — pbkdf2:<salt_hex>:<hash_hex>  (generate with make_password_hash())
  OAUTH_ISSUER         — base URL, e.g. https://www.critchley.biz
  OAUTH_TOKEN_FILE     — path to JSON token store (default: ~/.oauth_tokens.json)

Generate a password hash:
  python3 -c "import gdata_oauth; print(gdata_oauth.make_password_hash())"
"""

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CLIENT_ID     = os.environ.get("OAUTH_CLIENT_ID",    "gdata")
CLIENT_SECRET = os.environ.get("OAUTH_CLIENT_SECRET", "")
PASSWORD_HASH  = os.environ.get("OAUTH_PASSWORD",  "")
PASSWORD_HASH2 = os.environ.get("OAUTH_PASSWORD2", "")
ISSUER        = os.environ.get("OAUTH_ISSUER",        "https://www.critchley.biz")
AUTHORIZATION_ENDPOINT = os.environ.get(
    "OAUTH_AUTHORIZATION_ENDPOINT", f"{ISSUER}/oauth/authorize"
)
_issuer_path  = ISSUER.replace("https://", "").replace("http://", "").split("/", 1)
_STORE_LABEL  = _issuer_path[1].strip("/") if len(_issuer_path) > 1 and _issuer_path[1].strip("/") else "notes"
TOKEN_FILE    = os.environ.get("OAUTH_TOKEN_FILE",
                               str(Path.home() / ".oauth_tokens.json"))

CODE_TTL  = 300           # 5 min
TOKEN_TTL = 30 * 86400    # 30 days

# Strict mode, switched on by naming a TOTP key file.  Authorising a client then
# needs a 6-digit code entered on a page showing where access will be sent, and
# only registered clients are known.  Unset: behaviour is as before.
TOTP_SECRET_FILE = os.environ.get("OAUTH_TOTP_SECRET_FILE", "")

TOTP_STEP        = 30
TOTP_MAX_FAILS   = 5
TOTP_LOCK_TIME   = 900    # 15 min
MAX_CLIENTS      = 200


def startup_check():
    missing = [v for v in ("OAUTH_CLIENT_SECRET", "OAUTH_PASSWORD")
               if not os.environ.get(v)]
    if missing:
        sys.exit(f"FATAL: OAuth env vars not set: {', '.join(missing)}\n"
                 f"Source ~/.oauth_env before starting the server.")
    if TOTP_SECRET_FILE:
        try:
            usable = len(_totp_key()) >= 16
        except (OSError, ValueError):
            usable = False
        if not usable:
            sys.exit("FATAL: OAUTH_TOTP_SECRET_FILE is unreadable or not a base32 key")


# ---------------------------------------------------------------------------
# Password  (pbkdf2:<salt_hex>:<hash_hex>)
# ---------------------------------------------------------------------------

def make_password_hash(password: Optional[str] = None) -> str:
    """Generate a storable password hash.  Prompts if password not given."""
    if password is None:
        import getpass
        password = getpass.getpass("Password: ")
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
    return f"pbkdf2:{salt.hex()}:{h.hex()}"


def _verify_hash(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, stored_hex = stored.split(":", 2)
    except ValueError:
        return False
    if scheme != "pbkdf2":
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), 260_000
    ).hex()
    return hmac.compare_digest(candidate, stored_hex)

def _check_password(password: str) -> bool:
    if not password:
        return False
    if PASSWORD_HASH and _verify_hash(password, PASSWORD_HASH):
        return True
    if PASSWORD_HASH2 and _verify_hash(password, PASSWORD_HASH2):
        return True
    return False


# ---------------------------------------------------------------------------
# TOTP  (RFC 6238: SHA-1, 6 digits, 30 s)
# ---------------------------------------------------------------------------

def _totp_secret() -> str:
    return "".join(Path(TOTP_SECRET_FILE).read_text().split()).upper()


def _totp_key() -> bytes:
    secret = _totp_secret()
    return base64.b32decode(secret + "=" * (-len(secret) % 8))


def totp_at(key: bytes, step: int) -> str:
    mac = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = int.from_bytes(mac[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def _check_totp(entered: str) -> str:
    """Return "" if the code is good (and use it up), else why not."""
    store = _get_store()
    state = store.totp_state()
    now = time.time()
    if state.get("locked_until", 0) > now:
        return "Too many wrong codes. Try again in 15 minutes."
    entered = "".join(entered.split())
    key = _totp_key()
    current = int(now // TOTP_STEP)
    for step in (current - 1, current, current + 1):
        if step > state.get("last_step", 0) and hmac.compare_digest(
                totp_at(key, step).encode(), entered.encode()):
            store.save_totp_state({"last_step": step})
            return ""
    state["failures"] = state.get("failures", 0) + 1
    if state["failures"] >= TOTP_MAX_FAILS:
        state.update(failures=0, locked_until=now + TOTP_LOCK_TIME)
    store.save_totp_state(state)
    return "Wrong or already used code."


def _redirect_ok(uri: str) -> bool:
    """A well-formed https address (or http on this machine).  Any host."""
    if not (uri.isascii() and uri.isprintable()) or " " in uri or "\\" in uri:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or "@" in parts.netloc or not parts.hostname:
        return False
    return parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))


# ---------------------------------------------------------------------------
# PKCE  (S256 only)
# ---------------------------------------------------------------------------

def _pkce_ok(verifier: str, challenge: str) -> bool:
    digest = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


# ---------------------------------------------------------------------------
# Token store  (JSON file — low concurrency, single user)
# ---------------------------------------------------------------------------

class _TokenStore:
    def __init__(self, path: str):
        self._path = Path(path)
        self._data: dict = {"codes": {}, "tokens": {}}
        self._load()

    def _load(self):
        try:
            self._data = json.loads(self._path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self._data = {"codes": {}, "tokens": {}, "clients": {}}
        self._data.setdefault("codes", {})
        self._data.setdefault("tokens", {})
        self._data.setdefault("clients", {})

    def _save(self):
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2))
        tmp.replace(self._path)

    def _clean(self):
        now = time.time()
        self._data["codes"]  = {k: v for k, v in self._data["codes"].items()
                                 if v["exp"] > now}
        self._data["tokens"] = {k: v for k, v in self._data["tokens"].items()
                                 if v["exp"] > now}

    def save_code(self, code: str, client_id: str, redirect_uri: str,
                  challenge: str, method: str):
        self._clean()
        self._data["codes"][code] = {
            "client_id": client_id, "redirect_uri": redirect_uri,
            "challenge": challenge, "method": method,
            "exp": time.time() + CODE_TTL,
        }
        self._save()

    def consume_code(self, code: str) -> Optional[dict]:
        self._clean()
        entry = self._data["codes"].pop(code, None)
        if entry:
            self._save()
        return entry  # None if not found / expired

    def save_token(self, token: str, ttl: Optional[int] = None):
        self._clean()
        self._data["tokens"][token] = {"exp": time.time() + (ttl or TOKEN_TTL)}
        self._save()

    def save_client(self, client_id: str, client_secret: str, auth_method: str,
                    redirect_uris: Optional[list] = None):
        entry = {
            "client_secret": client_secret,
            "token_endpoint_auth_method": auth_method,
            "issued_at": int(time.time()),
        }
        if redirect_uris:
            entry["redirect_uris"] = redirect_uris
        self._data.setdefault("clients", {})[client_id] = entry
        self._save()

    def client_count(self) -> int:
        return len(self._data.get("clients", {}))

    def approved_before(self, redirect_uri: str) -> bool:
        return redirect_uri in self._data.get("approved", [])

    def remember_approval(self, redirect_uri: str):
        approved = self._data.setdefault("approved", [])
        if redirect_uri not in approved:
            approved.append(redirect_uri)
            self._save()

    def forget_all(self):
        """Disconnect every application and clear the TOTP history."""
        self._data = {"codes": {}, "tokens": {}, "clients": {}}
        self._save()

    def totp_state(self) -> dict:
        return dict(self._data.get("totp", {}))

    def save_totp_state(self, state: dict):
        self._data["totp"] = state
        self._save()

    def get_client(self, client_id: str) -> Optional[dict]:
        return self._data.get("clients", {}).get(client_id)

    def is_valid(self, token: str) -> bool:
        entry = self._data.get("tokens", {}).get(token)
        return bool(entry and entry["exp"] > time.time())

    def revoke(self, token: str):
        self._data["tokens"].pop(token, None)
        self._save()


_store: Optional[_TokenStore] = None


def _get_store() -> _TokenStore:
    global _store
    if _store is None:
        _store = _TokenStore(TOKEN_FILE)
    return _store


def validate_token(token: Optional[str]) -> bool:
    if not token:
        return False
    return _get_store().is_valid(token)


def issue_token(ttl: Optional[int] = None) -> str:
    """Mint and persist a new opaque bearer token in the shared store.

    ttl is the lifetime in seconds; None uses the default TOKEN_TTL (30 days).
    Reused by the notes_web session-cookie login, which passes a short ttl so a
    browser cookie is not a month-long credential."""
    token = secrets.token_urlsafe(32)
    _get_store().save_token(token, ttl=ttl)
    return token


def revoke_token(token: Optional[str]) -> None:
    if token:
        _get_store().revoke(token)


# ---------------------------------------------------------------------------
# Pure ASGI bearer-token middleware  (BaseHTTPMiddleware buffers and breaks SSE)
# ---------------------------------------------------------------------------

class BearerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            auth = headers.get(b"authorization", b"").decode()
            token = auth[7:] if auth.lower().startswith("bearer ") else None
            if validate_token(token):
                await self.app(scope, receive, send)
                return
            # Reject with 401
            resource_metadata = (
                f'Bearer realm="gdata", '
                f'resource_metadata="{ISSUER}/.well-known/oauth-protected-resource/mcp"'
            ).encode()
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    [b"www-authenticate", resource_metadata],
                    [b"content-type", b"text/plain"],
                ],
            })
            await send({"type": "http.response.body", "body": b"Unauthorized"})
            return
        # Pass lifespan / websocket through unchanged
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# OAuth routes (mount on the FastAPI REST app)
# ---------------------------------------------------------------------------

router = APIRouter()

_AUTHORIZE_FORM = """\
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Authorise {store_label} access</title>
  <style>
    body {{ font-family: sans-serif; max-width: 360px; margin: 5em auto;
            padding: 1.5em; border: 1px solid #ddd; border-radius: 8px; }}
    h2   {{ margin-top: 0; }}
    input[type=text], input[type=password] {{
      width: 100%; padding: .5em; margin: .4em 0 1em;
      box-sizing: border-box; border: 1px solid #ccc;
      border-radius: 4px; font-size: 1em;
    }}
    input[type=text][readonly] {{ background: #f5f5f5; color: #666; }}
    button {{
      width: 100%; padding: .7em; background: #0a84ff; color: #fff;
      border: none; border-radius: 4px; cursor: pointer; font-size: 1em;
    }}
    .err {{ color: #c00; margin-bottom: .8em; }}
  </style>
</head>
<body>
  <h2>Authorise {store_label} access</h2>
  {error}
  <form method="post">
    <input type="hidden" name="client_id"             value="{client_id}">
    <input type="hidden" name="redirect_uri"          value="{redirect_uri}">
    <input type="hidden" name="state"                 value="{state}">
    <input type="hidden" name="code_challenge"        value="{code_challenge}">
    <input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
    <input type="text"     name="username" value="{store_label}" readonly>
    <input type="password" name="password" placeholder="Password" autofocus>
    <button type="submit">Allow access</button>
  </form>
</body>
</html>"""


def _render_form(client_id, redirect_uri, state,
                 code_challenge, code_challenge_method, error=""):
    return _AUTHORIZE_FORM.format(
        client_id=client_id, redirect_uri=redirect_uri, state=state,
        code_challenge=code_challenge, code_challenge_method=code_challenge_method,
        store_label=_STORE_LABEL,
        error=f'<p class="err">{error}</p>' if error else "",
    )


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/{path:path}")
async def protected_resource_metadata(path: str = ""):
    return {
        "resource":              f"{ISSUER}/mcp/",
        "authorization_servers": [ISSUER],
    }


@router.get("/.well-known/oauth-authorization-server")
async def oauth_metadata():
    return {
        "issuer":                                ISSUER,
        "authorization_endpoint":                AUTHORIZATION_ENDPOINT,
        "token_endpoint":                        f"{ISSUER}/oauth/token",
        "revocation_endpoint":                   f"{ISSUER}/oauth/revoke",
        "response_types_supported":              ["code"],
        "grant_types_supported":                 ["authorization_code"],
        "code_challenge_methods_supported":      ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
        "registration_endpoint":                 f"{ISSUER}/oauth/register",
    }


def _client_known(client_id: str) -> bool:
    # Accept: hardcoded CLIENT_ID, registered clients, or (not in strict mode)
    # any codex-* (ChatGPT)
    return (client_id == CLIENT_ID or
            _get_store().get_client(client_id) is not None or
            (not TOTP_SECRET_FILE and client_id.startswith("codex-")))


def _client_auth_ok(client_id: str, client_secret: Optional[str]) -> bool:
    if client_id == CLIENT_ID:
        return hmac.compare_digest(client_secret or "", CLIENT_SECRET)
    # For codex-* clients (ChatGPT), check store or allow "none" auth
    client = _get_store().get_client(client_id)
    if not client:
        # If not registered, assume codex-* clients use "none" (no secret required)
        return not TOTP_SECRET_FILE and client_id.startswith("codex-")
    method = client.get("token_endpoint_auth_method", "client_secret_post")
    if method == "none":
        return True
    return hmac.compare_digest(client_secret or "", client.get("client_secret", ""))


@router.post("/oauth/register")
async def register_client(request: Request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not all(isinstance(uri, str) for uri in redirect_uris):
        raise HTTPException(400, "redirect_uris must be a list of strings")
    auth_method = body.get("token_endpoint_auth_method", "client_secret_post")
    if auth_method not in ("client_secret_post", "none"):
        auth_method = "client_secret_post"
    if TOTP_SECRET_FILE:
        if not redirect_uris or not all(map(_redirect_ok, redirect_uris)):
            raise HTTPException(400, "redirect_uri not allowed")
        if _get_store().client_count() >= MAX_CLIENTS:
            raise HTTPException(429, "too many registered clients")
    client_id = "codex-" + secrets.token_urlsafe(18)
    client_secret = "" if auth_method == "none" else secrets.token_urlsafe(32)
    _get_store().save_client(client_id, client_secret, auth_method, redirect_uris)
    response = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
    }
    if client_secret:
        response["client_secret"] = client_secret
        response["client_secret_expires_at"] = 0
    return response


_PAGE = """\
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    body {{ font-family: sans-serif; max-width: 360px; margin: 3em auto; padding: 1em; }}
    input[type=text] {{ width: 100%; box-sizing: border-box; padding: .5em; font-size: 1.4em; }}
    button {{ width: 100%; margin-top: 1em; padding: .7em; font-size: 1em; }}
    code {{ word-break: break-all; }}
    .err {{ color: #c00; }}
  </style>
</head>
<body>
<h2>{title}</h2>
{body}
</body>
</html>"""

_CODE_BOX = ('<input type="text" name="totp" inputmode="numeric" autocomplete="one-time-code" '
             'pattern="[0-9 ]*" maxlength="7" placeholder="6-digit code" required autofocus>')


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        _PAGE.format(title=html.escape(title), body=body),
        status_code=status_code,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                 "Content-Security-Policy": "frame-ancestors 'none'",
                 "Referrer-Policy": "no-referrer"},
    )


def _check_request(client_id, redirect_uri, code_challenge, code_challenge_method):
    """Strict-mode checks, made both when showing and when accepting the form."""
    if not _client_known(client_id):
        raise HTTPException(400, "unknown client_id")
    if not _redirect_ok(redirect_uri):
        raise HTTPException(400, "redirect_uri not allowed")
    registered = (_get_store().get_client(client_id) or {}).get("redirect_uris")
    if registered and redirect_uri not in registered:
        raise HTTPException(400, "redirect_uri not registered for this client")
    if code_challenge_method != "S256" or not code_challenge:
        raise HTTPException(400, "S256 code_challenge required")


def _approve_page(params: dict, error: str = "", status_code: int = 200) -> HTMLResponse:
    hidden = "".join(
        f'<input type="hidden" name="{name}" value="{html.escape(value)}">'
        for name, value in params.items())
    body = (
        (f'<p class="err">{html.escape(error)}</p>' if error else "")
        + f'<p>An application is asking for access to <b>{html.escape(_STORE_LABEL)}</b>.</p>'
        + f'<p>Access will be sent to:</p><p style="font-size:1.6em"><b>'
        + f'{html.escape(urlsplit(params["redirect_uri"]).netloc)}</b></p>'
        + f'<p><code>{html.escape(params["redirect_uri"])}</code></p>'
        + ('<p>You have approved this address before.</p>'
           if _get_store().approved_before(params["redirect_uri"])
           else '<p class="err"><b>New address: not approved before.</b></p>')
        + '<p>Only continue if you have just connected it yourself.</p>'
        + f'<form method="post">{hidden}{_CODE_BOX}<button type="submit">Allow access</button></form>'
    )
    return _page("Authorise access", body, status_code)


def _enrolled_marker() -> Path:
    return Path(TOTP_SECRET_FILE + ".enrolled")


def _enrol_page(error: str = "", status_code: int = 200) -> HTMLResponse:
    secret = _totp_secret()
    account = quote(f"{_STORE_LABEL} ({ISSUER.split('//')[-1].split('/')[0]})")
    uri = f"otpauth://totp/{account}?" + urlencode({"secret": secret, "issuer": "Critchley"})
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    body = (
        (f'<p class="err">{html.escape(error)}</p>' if error else "")
        + f'<p><a href="{html.escape(uri)}">Add to your authenticator</a></p>'
        + f'<p>or type this key into it (time based):<br><code>{grouped}</code></p>'
        + '<p>Then enter the code it shows. This page closes for good once a code is accepted.</p>'
        + f'<form method="post">{_CODE_BOX}<button type="submit">Confirm</button></form>'
    )
    return _page("Set up the code", body, status_code)


def _new_totp_key():
    path = Path(TOTP_SECRET_FILE)
    tmp = path.with_name(path.name + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(base64.b32encode(os.urandom(20)).decode() + "\n")
    tmp.replace(path)


def _reset_page(error: str = "", status_code: int = 200) -> HTMLResponse:
    """Shown once enrolled.  Never includes the key."""
    body = (
        (f'<p class="err">{html.escape(error)}</p>' if error else "")
        + '<p>The code is already set up.</p>'
        + '<p>Resetting makes a new key and disconnects every application. '
        + 'Enter your current code to do it.</p>'
        + f'<form method="post" action="enrol/reset">{_CODE_BOX}'
        + '<button type="submit">Reset key</button></form>'
    )
    return _page("Reset the code", body, status_code)


# The enrolment routes sit under /oauth/authorize so that the web server's
# authentication of that path covers them.
@router.get("/oauth/authorize/enrol", response_class=HTMLResponse)
async def enrol_get():
    if not TOTP_SECRET_FILE:
        raise HTTPException(404)
    if _enrolled_marker().exists():
        return _reset_page()
    return _enrol_page()


# The current code is needed as well as the web server's password: otherwise the
# password alone could replace the key, and the code would protect nothing.  With
# the authenticator lost, delete the key file on the server instead.
@router.post("/oauth/authorize/enrol/reset", response_class=HTMLResponse)
async def enrol_reset(totp: str = Form("")):
    if not TOTP_SECRET_FILE or not _enrolled_marker().exists():
        raise HTTPException(404)
    error = _check_totp(totp)
    if error:
        return _reset_page(error, 401)
    _new_totp_key()
    _get_store().forget_all()
    _enrolled_marker().unlink()
    return RedirectResponse("../enrol", status_code=303)


@router.post("/oauth/authorize/enrol", response_class=HTMLResponse)
async def enrol_post(totp: str = Form("")):
    if not TOTP_SECRET_FILE or _enrolled_marker().exists():
        raise HTTPException(404)
    error = _check_totp(totp)
    if error:
        return _enrol_page(error, 401)
    _enrolled_marker().touch(mode=0o600)
    return _page("Done", "<p>The code is set up. Go back to the application and connect.</p>")


@router.get("/oauth/authorize", response_class=HTMLResponse)
async def authorize_get(
    client_id: str,
    redirect_uri: str,
    state: str = "",
    response_type: str = "code",
    code_challenge: str = "",
    code_challenge_method: str = "S256",
):
    if not _client_known(client_id):
        raise HTTPException(400, "unknown client_id")
    if response_type != "code":
        raise HTTPException(400, "only response_type=code supported")
    if code_challenge_method != "S256":
        raise HTTPException(400, "only S256 code_challenge_method supported")
    if not code_challenge:
        raise HTTPException(400, "code_challenge required")

    if TOTP_SECRET_FILE:
        _check_request(client_id, redirect_uri, code_challenge, code_challenge_method)
        return _approve_page({
            "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
        })

    # Apache protects this endpoint with the WebDAV Basic Auth credentials.
    # Once that succeeds, issue the normal short-lived, one-use PKCE code
    # without asking for a second application password.
    code = secrets.token_urlsafe(32)
    _get_store().save_code(code, client_id, redirect_uri,
                           code_challenge, code_challenge_method)
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(
        f"{redirect_uri}{sep}code={code}&state={state}",
        status_code=302,
    )


@router.post("/oauth/authorize", response_class=HTMLResponse)
async def authorize_post(
    client_id:             str = Form(...),
    redirect_uri:          str = Form(...),
    state:                 str = Form(""),
    code_challenge:        str = Form(""),
    code_challenge_method: str = Form("S256"),
    password:              str = Form(""),
    totp:                  str = Form(""),
):
    if TOTP_SECRET_FILE:
        _check_request(client_id, redirect_uri, code_challenge, code_challenge_method)
        error = _check_totp(totp)
        if error:
            return _approve_page({
                "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
            }, error, 401)
        _get_store().remember_approval(redirect_uri)
        # An accepted code proves the key is in an authenticator, so there is
        # no reason to go on showing it.
        _enrolled_marker().touch(mode=0o600)
        code = secrets.token_urlsafe(32)
        _get_store().save_code(code, client_id, redirect_uri,
                               code_challenge, code_challenge_method)
        sep = "&" if "?" in redirect_uri else "?"
        query = urlencode({"code": code, "state": state})
        return RedirectResponse(f"{redirect_uri}{sep}{query}", status_code=303)
    if not _client_known(client_id):
        raise HTTPException(400, "unknown client_id")
    if not _check_password(password):
        return HTMLResponse(
            _render_form(client_id, redirect_uri, state,
                         code_challenge, code_challenge_method,
                         "Incorrect password"),
            status_code=401,
        )
    code = secrets.token_urlsafe(32)
    _get_store().save_code(code, client_id, redirect_uri,
                           code_challenge, code_challenge_method)
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(
        f"{redirect_uri}{sep}code={code}&state={state}",
        status_code=302,
    )


@router.post("/oauth/token")
async def token_endpoint(
    grant_type:    str = Form(...),
    code:          str = Form(None),
    redirect_uri:  str = Form(None),
    client_id:     str = Form(None),
    client_secret: str = Form(None),
    code_verifier: str = Form(None),
):
    if grant_type != "authorization_code":
        raise HTTPException(400, "unsupported_grant_type")
    if not _client_auth_ok(client_id or "", client_secret):
        raise HTTPException(401, "invalid_client")
    entry = _get_store().consume_code(code or "")
    if not entry:
        raise HTTPException(400, "invalid_grant")
    if entry["redirect_uri"] != redirect_uri:
        raise HTTPException(400, "redirect_uri_mismatch")
    if entry["challenge"] and not _pkce_ok(code_verifier or "", entry["challenge"]):
        raise HTTPException(400, "invalid_grant")
    token = secrets.token_urlsafe(32)
    _get_store().save_token(token)
    return {
        "access_token": token,
        "token_type":   "Bearer",
        "expires_in":   TOKEN_TTL,
    }


@router.post("/oauth/revoke")
async def revoke(token: str = Form(...)):
    _get_store().revoke(token)
    return {}  # RFC 7009: always 200
