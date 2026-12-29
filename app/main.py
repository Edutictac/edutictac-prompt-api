from __future__ import annotations

import json
import logging
import os
import secrets

import httpx
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse, unquote

from edutictac_community.db import connect
from edutictac_community.oidc import OIDCClient
from edutictac_community.session import SignedSession
from fastapi import Cookie, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

DB_PATH = os.environ.get("PROMPT_DB_PATH", "data/prompts.sqlite3")
APP_URL = os.environ.get("PROMPT_APP_URL", "http://localhost:5173").rstrip("/")
API_URL = os.environ.get("PROMPT_API_URL", "http://localhost:8012").rstrip("/")
SESSION_COOKIE = "edutictac_prompt_session"
STATE_COOKIE = "edutictac_prompt_oidc_state"
FORCE_LOGIN_COOKIE = "edutictac_prompt_force_login"
COOKIE_SECURE = os.environ.get("PROMPT_COOKIE_SECURE", "1") != "0"
DEV_USER = os.environ.get("PROMPT_DEV_USER", "").strip()
CENTRAL_URL = os.environ.get("PROMPT_CENTRAL_SESSION_URL", "").rstrip("/")
CENTRAL_APP_TOKEN = os.environ.get("PROMPT_APP_TOKEN", "")
try:
    CENTRAL_TIMEOUT = float(os.environ.get("PROMPT_CENTRAL_TIMEOUT_SECONDS", "3"))
except ValueError:
    CENTRAL_TIMEOUT = 3.0
CENTRAL_ENABLED = bool(CENTRAL_URL and CENTRAL_APP_TOKEN)

db_path = Path(DB_PATH)
db_path.parent.mkdir(parents=True, exist_ok=True)
session = SignedSession(
    os.environ.get("PROMPT_SESSION_SECRET", ""), SESSION_COOKIE,
    cookie_secure=COOKIE_SECURE,
)
oidc = OIDCClient(
    os.environ.get("OIDC_CLIENT_ID", ""),
    os.environ.get("OIDC_CLIENT_SECRET", ""),
    os.environ.get("OIDC_ISSUER", ""),
    os.environ.get("OIDC_REDIRECT_URI", f"{API_URL}/api/auth/callback"),
    scope=os.environ.get("OIDC_SCOPE", "openid profile email"),
    session_secret=os.environ.get("PROMPT_SESSION_SECRET", ""),
    state_cookie_name=STATE_COOKIE,
    user_agent="EduTicTac-Prompt-API/0.1",
)

# Compte que la pàgina creu que té oberta la sessió (codificat amb encodeURIComponent).
ACCOUNT_HEADER = "X-Prompt-Account"

app = FastAPI(title="EduTicTac Prompt API", version="0.3.0")
logger = logging.getLogger("edutictac.prompt.auth")
origins = [x.strip().rstrip("/") for x in os.environ.get("PROMPT_CORS_ORIGINS", APP_URL).split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "PUT", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", ACCOUNT_HEADER],
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db() -> None:
    with connect(str(db_path)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS prompts (
                owner_id TEXT NOT NULL,
                prompt_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (owner_id, prompt_id)
            )"""
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS user_preferences (
            owner_id TEXT PRIMARY KEY,
            default_output_format TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            owner_id TEXT NOT NULL,
            name TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (owner_id, name)
        )""")
        # Migración aditiva: el formato guardado por versiones anteriores pasa a
        # la tabla genérica sin borrar la tabla antigua (permite volver atrás).
        conn.execute("""INSERT OR IGNORE INTO user_settings(owner_id, name, value)
            SELECT owner_id, 'defaultOutputFormat', default_output_format FROM user_preferences""")
        conn.commit()


init_db()


def resolve_central_identity(
    request: Request, client: httpx.Client | None = None
) -> tuple[str, dict[str, str] | None]:
    """Return ("user", user), ("anonymous", None) or ("error", None) from Commons.

    The central cookie is forwarded to the id-api internal endpoint; the app token
    is only sent server-to-server and never exposed to the browser.
    """
    if not CENTRAL_ENABLED:
        return "disabled", None
    cookie = request.headers.get("cookie", "")
    if not cookie:
        return "anonymous", None
    headers = {"Authorization": f"Bearer {CENTRAL_APP_TOKEN}", "Cookie": cookie}
    try:
        if client is None:
            with httpx.Client(timeout=CENTRAL_TIMEOUT) as own:
                response = own.get(f"{CENTRAL_URL}/api/internal/session/resolve", headers=headers)
        else:
            response = client.get(f"{CENTRAL_URL}/api/internal/session/resolve", headers=headers)
        if response.status_code != 200:
            logger.warning("central session resolve status=%s", response.status_code)
            return "error", None
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("central session resolve failed (%s)", type(exc).__name__)
        return "error", None
    if data.get("kind") == "oidc" and data.get("sub"):
        return "user", {"sub": str(data["sub"]), "name": str(data.get("display_name") or ""), "email": ""}
    if data.get("kind") == "student" and data.get("id"):
        return "user", {"sub": f"student:{data['id']}", "name": str(data.get("public_code") or ""), "email": ""}
    return "anonymous", None


def current_user(request: Request) -> dict[str, str]:
    """Return the session user, rejecting requests prepared for another account.

    The browser session is shared by all tabs, so it may have changed since the page
    loaded. Clients that do not send the header keep working as before.
    """
    user = session_user(request)
    expected = request.headers.get(ACCOUNT_HEADER)
    if expected is not None and unquote(expected) != user["sub"]:
        raise HTTPException(status_code=412, detail="account changed")
    return user


def session_user(request: Request) -> dict[str, str]:
    if DEV_USER:
        return {"sub": DEV_USER, "name": "Development user", "email": ""}
    if CENTRAL_ENABLED:
        status, user = resolve_central_identity(request)
        if status == "user" and user:
            return user
        if status == "anonymous":
            raise HTTPException(status_code=401, detail="authentication required")
        # Only infrastructure errors fall back to the local session.
    value = session.decode(request.cookies.get(SESSION_COOKIE))
    if not value or not value.get("sub"):
        raise HTTPException(status_code=401, detail="authentication required")
    return {"sub": str(value["sub"]), "name": str(value.get("name", "")), "email": str(value.get("email", ""))}


def safe_return_url(value: str) -> str:
    """Only return to the app or to another address allowed to call this API."""
    parsed = urlparse(value or APP_URL)
    app = urlparse(APP_URL)
    if f"{parsed.scheme}://{parsed.netloc}" not in {f"{app.scheme}://{app.netloc}", *origins}:
        return APP_URL
    return value


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/auth/login")
def auth_login(request: Request, next_url: str = Query("", alias="next")) -> Response:
    if not oidc.enabled():
        raise HTTPException(status_code=503, detail="oidc not configured")
    url, state = oidc.build_login_url()
    force_login = bool(request.cookies.get(FORCE_LOGIN_COOKIE))
    if force_login:
        # Tras «Salir»: obliga al proveedor a pedir credenciales o elegir cuenta
        # en lugar de reutilizar la sesión (y la cuenta de Google) anterior.
        parts = urlparse(url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "prompt"]
        query.append(("prompt", "login select_account"))
        url = urlunparse(parts._replace(query=urlencode(query)))
    response = RedirectResponse(url)
    if force_login:
        response.delete_cookie(FORCE_LOGIN_COOKIE, path="/api/auth")
    response.set_cookie(STATE_COOKIE, state, httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/api/auth", max_age=600)
    response.set_cookie("edutictac_prompt_next", safe_return_url(next_url), httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/", max_age=600)
    return response


@app.get("/api/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = "") -> Response:
    if not code or not state:
        raise HTTPException(status_code=400, detail="missing code or state")
    try:
        state_cookie = request.cookies.get(STATE_COOKIE)
        decoded_state = oidc._decode(state_cookie)
        logger.info("OIDC callback state cookie present=%s matches=%s", bool(state_cookie), bool(decoded_state and decoded_state.get("state") == state))
        info = oidc.handle_callback(state, code, state_cookie)
    except Exception as exc:
        # Log only the exception class: never log authorization codes, tokens or cookies.
        reason = getattr(exc, "error", None) or (str(exc) if isinstance(exc, ValueError) else "oauth error")
        logger.warning("OIDC callback failed (%s): %s", type(exc).__name__, reason[:80])
        raise HTTPException(status_code=400, detail="oidc callback failed") from exc
    response = RedirectResponse(safe_return_url(request.cookies.get("edutictac_prompt_next", APP_URL)))
    session.set_cookie(response, {"sub": info["sub"], "name": info.get("name", ""), "email": info.get("email", "")}, max_age=60 * 60 * 24 * 30)
    response.delete_cookie(STATE_COOKIE, path="/api/auth")
    response.delete_cookie("edutictac_prompt_next", path="/")
    return response


@app.get("/api/auth/logout")
def auth_logout(request: Request, next_url: str = Query("", alias="next")) -> Response:
    response = RedirectResponse(safe_return_url(next_url))
    session.delete_cookie(response)
    if CENTRAL_ENABLED and request.headers.get("cookie"):
        # Cierra también la sesión central de EduTicTac (si no, la cuenta anterior
        # se reutiliza al volver a entrar) y reenvía al navegador el borrado de sus cookies.
        try:
            with httpx.Client(timeout=CENTRAL_TIMEOUT) as client:
                central = client.post(
                    f"{CENTRAL_URL}/api/auth/session/logout",
                    headers={"Cookie": request.headers["cookie"], "Origin": urlparse(APP_URL)._replace(path="").geturl()},
                )
            if central.status_code == 200:
                for value in central.headers.get_list("set-cookie"):
                    response.headers.append("set-cookie", value)
            else:
                logger.warning("central logout status=%s", central.status_code)
        except httpx.HTTPError as exc:
            logger.warning("central logout failed (%s)", type(exc).__name__)
    response.set_cookie(FORCE_LOGIN_COOKIE, "1", httponly=True, secure=COOKIE_SECURE, samesite="lax", path="/api/auth", max_age=3600)
    return response


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    if DEV_USER:
        return {"authenticated": True, "user": current_user(request), "central": CENTRAL_ENABLED}
    if CENTRAL_ENABLED:
        status, user = resolve_central_identity(request)
        if status == "user" and user:
            return {"authenticated": True, "user": user, "central": True}
        if status == "anonymous":
            # Commons is the source of truth: an anonymous central session must not
            # resurrect an older local Prompt session.
            return {"authenticated": False, "user": None, "central": True}
        # Infrastructure error: fall back to the local session below.
    value = session.decode(request.cookies.get(SESSION_COOKIE))
    if not value or not value.get("sub"):
        return {"authenticated": False, "user": None, "central": CENTRAL_ENABLED}
    return {"authenticated": True, "user": {"sub": value["sub"], "name": value.get("name", ""), "email": value.get("email", "")}, "central": CENTRAL_ENABLED}


PREFERENCE_CHOICES: dict[str, set[str] | None] = {
    "defaultOutputFormat": None,
    "defaultCurriculum": None,
    "preferredAi": None,
    "visibleAiButtons": None,
    "language": {"es", "ca", "ca-valencia", "en"},
    "theme": {"system", "light", "dark"},
}


def valid_preference(name: str, value: Any) -> bool:
    if not isinstance(value, str) or len(value) > (512 if name == "visibleAiButtons" else 80) or any(ord(char) < 32 for char in value):
        return False
    if name == "visibleAiButtons":
        if value == "":
            return True
        try:
            items = json.loads(value)
        except (ValueError, TypeError):
            return False
        allowed = {"ChatGPT", "Claude", "Copilot", "Gemini", "Perplexity", "Grok", "Le Chat", "Qwen", "Kimi", "DeepSeek", "Copilot personal", "Canva"}
        return isinstance(items, list) and all(isinstance(item, str) and item in allowed for item in items) and len(items) == len(set(items))
    choices = PREFERENCE_CHOICES[name]
    return choices is None or value in choices


@app.get("/api/preferences")
def get_preferences(request: Request) -> dict[str, str | None]:
    user = current_user(request)
    with connect(str(db_path)) as conn:
        rows = conn.execute("SELECT name, value FROM user_settings WHERE owner_id = ?", (user["sub"],)).fetchall()
    stored = {name: value for name, value in rows if name in PREFERENCE_CHOICES}
    return {name: stored.get(name) for name in PREFERENCE_CHOICES}


@app.put("/api/preferences")
async def save_preferences(request: Request) -> dict[str, str]:
    """Guarda solo las preferencias recibidas; las demás no cambian."""
    user = current_user(request)
    if request.headers.get("origin") not in origins:
        raise HTTPException(status_code=403, detail="origin required")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="json required")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 2048:
            raise HTTPException(status_code=413, detail="request too large")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=400, detail="invalid preferences") from None
    if not isinstance(payload, dict) or not payload or not set(payload) <= set(PREFERENCE_CHOICES):
        raise HTTPException(status_code=400, detail="invalid preferences")
    for name, value in payload.items():
        if not valid_preference(name, value):
            raise HTTPException(status_code=400, detail=f"invalid {name}")
    with connect(str(db_path)) as conn:
        conn.executemany(
            "INSERT INTO user_settings(owner_id,name,value) VALUES(?,?,?) ON CONFLICT(owner_id,name) DO UPDATE SET value=excluded.value",
            [(user["sub"], name, value) for name, value in payload.items()],
        )
        if "defaultOutputFormat" in payload:
            # Se mantiene también la tabla anterior por si hay que volver a la versión previa.
            conn.execute(
                "INSERT INTO user_preferences(owner_id,default_output_format) VALUES(?,?) ON CONFLICT(owner_id) DO UPDATE SET default_output_format=excluded.default_output_format",
                (user["sub"], payload["defaultOutputFormat"]),
            )
        conn.commit()
    return dict(payload)


@app.get("/api/prompts")
def list_prompts(request: Request, since: str = "") -> dict[str, list[dict[str, Any]]]:
    user = current_user(request)
    with connect(str(db_path)) as conn:
        rows = conn.execute("SELECT payload FROM prompts WHERE owner_id = ? AND updated_at > ? ORDER BY updated_at", (user["sub"], since)).fetchall()
    return {"prompts": [json.loads(row[0]) for row in rows]}


@app.put("/api/prompts/{prompt_id}")
async def save_prompt(prompt_id: str, request: Request) -> dict[str, Any]:
    user = current_user(request)
    payload = await request.json()
    if not isinstance(payload, dict) or payload.get("id") != prompt_id or not payload.get("title") or not payload.get("prompt"):
        raise HTTPException(status_code=400, detail="invalid prompt")
    payload = {**payload, "id": prompt_id, "ownerId": user["sub"], "remoteId": prompt_id, "syncStatus": "synced", "lastSyncedAt": now()}
    updated_at = str(payload.get("updatedAt") or now())
    with connect(str(db_path)) as conn:
        conn.execute("INSERT INTO prompts(owner_id,prompt_id,updated_at,payload) VALUES(?,?,?,?) ON CONFLICT(owner_id,prompt_id) DO UPDATE SET updated_at=excluded.updated_at,payload=excluded.payload", (user["sub"], prompt_id, updated_at, json.dumps(payload, ensure_ascii=False)))
        conn.commit()
    return payload


@app.delete("/api/prompts/{prompt_id}", status_code=204)
def delete_prompt(prompt_id: str, request: Request) -> Response:
    user = current_user(request)
    with connect(str(db_path)) as conn:
        conn.execute("DELETE FROM prompts WHERE owner_id = ? AND prompt_id = ?", (user["sub"], prompt_id))
        conn.commit()
    return Response(status_code=204)


from app.skills import install_skills
install_skills(app, connect, db_path, current_user, origins, now)

from app.centres import install_centres
install_centres(app, connect, db_path, current_user, origins, now)
