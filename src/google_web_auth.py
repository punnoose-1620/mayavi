"""Browser OAuth for chat. Tokens and OAuth state never go to an agent."""

import hashlib
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import config
import google_backend

CALLBACK = "/auth/google/callback"
COOKIE = "mayavi_google_session"
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_TTL = 15 * 60


def redirect_uri():
    raw = config.GOOGLE_OAUTH_REDIRECT_URI
    try:
        uri = urlsplit(raw)
        if (uri.hostname and not uri.username and not uri.password and not uri.query and not uri.fragment
                and uri.path == CALLBACK and uri.port != 0
                and (uri.scheme == "https" or (uri.scheme == "http" and uri.hostname in {"localhost", "127.0.0.1", "::1"}))):
            return raw
    except ValueError:
        pass
    return ""


def origin():
    uri = urlsplit(redirect_uri())
    return f"{uri.scheme}://{uri.netloc}" if uri.netloc else ""


def browser_session(header):
    for pair in (header or "").split(";"):
        name, _, value = pair.strip().partition("=")
        if name == COOKIE and _NONCE.fullmatch(value):
            return value
    return ""


def session_cookie(session):
    secure = "; Secure" if redirect_uri().startswith("https://") else ""
    return f"{COOKIE}={session}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000{secure}"


def token_path(session):
    return config.TOKEN_DIR / ("google-web-" + hashlib.sha256(session.encode()).hexdigest() + ".json")


def _digest(body):
    payload = {key: value for key, value in body.items() if key != "google_auth_request"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


@dataclass
class Pending:
    device: str
    session: str
    digest: str
    expires: float
    state: str
    flow: object
    status: str = "pending"


class Requests:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = {}

    def _prune(self):
        now = time.monotonic()
        for key in list(self.requests):
            if self.requests[key].expires <= now:
                del self.requests[key]

    def begin(self, device, session, body):
        from google_auth_oauthlib.flow import Flow

        flow = Flow.from_client_config(
            {"web": {**google_backend._client_config()["installed"], "redirect_uris": [redirect_uri()]}},
            scopes=google_backend.SCOPES, redirect_uri=redirect_uri(), autogenerate_code_verifier=True,
        )
        options = {"access_type": "offline", "prompt": "consent"}
        if config.GOOGLE_LOGIN_HINT:
            options["login_hint"] = config.GOOGLE_LOGIN_HINT
        url, state = flow.authorization_url(**options)
        ticket = secrets.token_urlsafe(32)
        with self.lock:
            self._prune()
            if len(self.requests) >= 128:
                raise ValueError("Too many pending authorizations")
            self.requests[ticket] = Pending(device, session, _digest(body), time.monotonic() + _TTL, state, flow)
        return ticket, url

    def complete(self, session, device, state, code):
        if not session or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", state):
            return "invalid"
        with self.lock:
            self._prune()
            request = next((r for r in self.requests.values()
                            if r.session == session and r.device == device and secrets.compare_digest(r.state, state)), None)
            if request is None or request.status != "pending":
                return "invalid"
            request.status = "connecting"
        result = "denied"
        try:
            if code:
                request.flow.fetch_token(code=code, timeout=15)
                creds = request.flow.credentials
                scopes = set(creds.granted_scopes or creds.scopes or ())
                email = google_backend._account_email(creds)
                if (set(google_backend.SCOPES) <= scopes and creds.refresh_token and email
                        and (not config.GOOGLE_LOGIN_HINT or email.casefold() == config.GOOGLE_LOGIN_HINT.casefold())):
                    google_backend.save_credentials(token_path(session), creds)
                    result = "authorized"
                else:
                    result = "failed"
        except Exception:
            result = "failed"
        finally:
            with self.lock:
                request.status = result
        return result

    def status(self, ticket, device, session, *, body=None, claim=False):
        with self.lock:
            self._prune()
            request = self.requests.get(ticket)
            if (request is None or request.device != device or request.session != session
                    or (body is not None and request.digest != _digest(body))):
                return "invalid"
            status = request.status
            if claim and status == "authorized":
                request.status = "used"
            return status
