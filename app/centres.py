"""Banc de prompts del centre.

Cada docent s'unix al seu centre amb el codi oficial de Conselleria (8 xifres:
03 Alacant, 12 Castelló, 46 València). Només funcionen els centres de la llista
tancada que hi ha en `PROMPT_CENTRES_FILE` (JSON en el servidor, fora del repo).
Compartir guarda una còpia del prompt: editar l'original no canvia el banc.
Els comptes d'alumnat (`student:`) no hi tenen accés.

Moderació des del servidor: `python -m app.centres list 03009993` i
`python -m app.centres delete <id>`.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, Response

CODE_RE = re.compile(r"^(03|12|46)\d{6}$")
MAX_BODY = 120_000
MAX_SHARED_PER_AUTHOR = 200
TEXT_LIMITS = {"title": 200, "prompt": 60_000, "notes": 2_000, "templateId": 120, "language": 20, "categoryName": 120}
LANGUAGES = {"es", "ca", "ca-valencia", "en"}


def centres_file() -> Path:
    return Path(os.environ.get("PROMPT_CENTRES_FILE", "data/centres.json"))


def load_centres(path: Path | None = None) -> dict[str, dict[str, str]]:
    """Llista tancada de centres; si el fitxer no existix, el banc queda desactivat."""
    path = path or centres_file()
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    centres: dict[str, dict[str, str]] = {}
    for item in items if isinstance(items, list) else []:
        code = str(item.get("code", "")).strip() if isinstance(item, dict) else ""
        if CODE_RE.match(code) and item.get("name"):
            centres[code] = {"code": code, "name": str(item["name"]), "locality": str(item.get("locality", ""))}
    return centres


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS centre_members (
        owner_id TEXT PRIMARY KEY,
        centre_code TEXT NOT NULL,
        joined_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS centre_prompts (
        id TEXT PRIMARY KEY,
        centre_code TEXT NOT NULL,
        author_id TEXT NOT NULL,
        author_name TEXT NOT NULL,
        source_id TEXT NOT NULL,
        shared_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (centre_code, author_id, source_id)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS centre_prompts_centre ON centre_prompts(centre_code, shared_at)")
    conn.commit()


def clean_prompt(payload: Any) -> dict[str, Any]:
    """Accepta només els camps útils per a reutilitzar el prompt; descarta la resta."""
    if not isinstance(payload, dict):
        raise ValueError("invalid prompt")
    clean: dict[str, Any] = {}
    for name, limit in TEXT_LIMITS.items():
        value = payload.get(name)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"invalid {name}")
        clean[name] = value
    if not clean.get("title", "").strip() or not clean.get("prompt", "").strip():
        raise ValueError("title and prompt required")
    if clean.get("language", "es") not in LANGUAGES:
        raise ValueError("invalid language")
    clean.setdefault("language", "es")
    tags = payload.get("tags", [])
    if not isinstance(tags, list) or len(tags) > 20 or any(not isinstance(tag, str) or len(tag) > 60 for tag in tags):
        raise ValueError("invalid tags")
    clean["tags"] = tags
    values = payload.get("values")
    if values is not None:
        if not isinstance(values, dict) or len(values) > 80 or any(
            not isinstance(k, str) or len(k) > 80 or not isinstance(v, str) or len(v) > 20_000 for k, v in values.items()
        ):
            raise ValueError("invalid values")
        clean["values"] = values
    return clean


def install_centres(app, connect, db_path, current_user, origins, now):
    with connect(str(db_path)) as conn:
        init_tables(conn)

    def teacher(request: Request) -> dict[str, str]:
        user = current_user(request)
        if user["sub"].startswith("student:"):
            raise HTTPException(status_code=403, detail="teachers only")
        return user

    def writer(request: Request) -> dict[str, str]:
        user = teacher(request)
        if request.headers.get("origin") not in origins:
            raise HTTPException(status_code=403, detail="origin required")
        return user

    async def read_json(request: Request) -> Any:
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(status_code=415, detail="json required")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                raise HTTPException(status_code=413, detail="request too large")
        try:
            return json.loads(body)
        except (ValueError, UnicodeError):
            raise HTTPException(status_code=400, detail="invalid json") from None

    def membership(conn, user) -> dict[str, str] | None:
        row = conn.execute("SELECT centre_code FROM centre_members WHERE owner_id = ?", (user["sub"],)).fetchone()
        return load_centres().get(row[0]) if row else None

    def require_centre(conn, user) -> dict[str, str]:
        centre = membership(conn, user)
        if not centre:
            raise HTTPException(status_code=409, detail="no centre")
        return centre

    def entry(row, user) -> dict[str, Any]:
        return {
            **json.loads(row["payload"]),
            "id": row["id"],
            "sourceId": row["source_id"],
            "authorName": row["author_name"],
            "sharedAt": row["shared_at"],
            "mine": row["author_id"] == user["sub"],
        }

    @app.get("/api/centre")
    def get_centre(request: Request) -> dict[str, Any]:
        user = teacher(request)
        with connect(str(db_path)) as conn:
            return {"available": bool(load_centres()), "centre": membership(conn, user)}

    @app.get("/api/centre/lookup")
    def lookup_centre(request: Request, code: str = "") -> dict[str, str]:
        teacher(request)
        code = code.strip()
        if not CODE_RE.match(code):
            raise HTTPException(status_code=400, detail="invalid code")
        centre = load_centres().get(code)
        if not centre:
            raise HTTPException(status_code=404, detail="centre without bank")
        return centre

    @app.put("/api/centre")
    async def join_centre(request: Request) -> dict[str, Any]:
        user = writer(request)
        payload = await read_json(request)
        code = str(payload.get("code", "")).strip() if isinstance(payload, dict) else ""
        if not CODE_RE.match(code):
            raise HTTPException(status_code=400, detail="invalid code")
        centre = load_centres().get(code)
        if not centre:
            raise HTTPException(status_code=404, detail="centre without bank")
        with connect(str(db_path)) as conn:
            conn.execute(
                "INSERT INTO centre_members(owner_id,centre_code,joined_at) VALUES(?,?,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET centre_code=excluded.centre_code, joined_at=excluded.joined_at",
                (user["sub"], code, now()),
            )
            conn.commit()
        return {"centre": centre}

    @app.delete("/api/centre", status_code=204)
    def leave_centre(request: Request):
        user = writer(request)
        with connect(str(db_path)) as conn:
            conn.execute("DELETE FROM centre_members WHERE owner_id = ?", (user["sub"],))
            conn.commit()
        return Response(status_code=204)

    @app.get("/api/centre/prompts")
    def list_centre_prompts(request: Request) -> dict[str, Any]:
        user = teacher(request)
        with connect(str(db_path)) as conn:
            centre = require_centre(conn, user)
            rows = conn.execute(
                "SELECT * FROM centre_prompts WHERE centre_code = ? ORDER BY shared_at DESC", (centre["code"],)
            ).fetchall()
        return {"centre": centre, "prompts": [entry(row, user) for row in rows]}

    @app.put("/api/centre/prompts/{source_id}")
    async def share_prompt(source_id: str, request: Request) -> dict[str, Any]:
        user = writer(request)
        if not source_id or len(source_id) > 120:
            raise HTTPException(status_code=400, detail="invalid id")
        payload = await read_json(request)
        try:
            clean = clean_prompt(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        anonymous = bool(payload.get("anonymous")) if isinstance(payload, dict) else False
        author_name = "" if anonymous else (user.get("name") or "")[:120]
        with connect(str(db_path)) as conn:
            centre = require_centre(conn, user)
            existing = conn.execute(
                "SELECT id FROM centre_prompts WHERE centre_code = ? AND author_id = ? AND source_id = ?",
                (centre["code"], user["sub"], source_id),
            ).fetchone()
            if not existing:
                count = conn.execute("SELECT COUNT(*) FROM centre_prompts WHERE author_id = ?", (user["sub"],)).fetchone()[0]
                if count >= MAX_SHARED_PER_AUTHOR:
                    raise HTTPException(status_code=429, detail="too many shared prompts")
            entry_id = existing[0] if existing else str(uuid.uuid4())
            conn.execute(
                "INSERT INTO centre_prompts(id,centre_code,author_id,author_name,source_id,shared_at,payload) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET author_name=excluded.author_name, shared_at=excluded.shared_at, payload=excluded.payload",
                (entry_id, centre["code"], user["sub"], author_name, source_id, now(), json.dumps(clean, ensure_ascii=False)),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM centre_prompts WHERE id = ?", (entry_id,)).fetchone()
        return entry(row, user)

    @app.delete("/api/centre/prompts/{entry_id}", status_code=204)
    def unshare_prompt(entry_id: str, request: Request):
        user = writer(request)
        with connect(str(db_path)) as conn:
            deleted = conn.execute(
                "DELETE FROM centre_prompts WHERE id = ? AND author_id = ?", (entry_id, user["sub"])
            ).rowcount
            conn.commit()
        if not deleted:
            raise HTTPException(status_code=404, detail="not found")
        return Response(status_code=204)


def _cli(argv: list[str]) -> int:
    """Moderació: llistar el banc d'un centre o esborrar-ne una entrada."""
    from edutictac_community.db import connect

    db = os.environ.get("PROMPT_DB_PATH", "data/prompts.sqlite3")
    if len(argv) == 2 and argv[0] == "list":
        with connect(db) as conn:
            for row in conn.execute(
                "SELECT id, shared_at, author_name, payload FROM centre_prompts WHERE centre_code = ? ORDER BY shared_at", (argv[1],)
            ):
                print(row["id"], row["shared_at"][:10], row["author_name"] or "(anònim)", json.loads(row["payload"])["title"], sep="\t")
        return 0
    if len(argv) == 2 and argv[0] == "delete":
        with connect(db) as conn:
            deleted = conn.execute("DELETE FROM centre_prompts WHERE id = ?", (argv[1],)).rowcount
            conn.commit()
        print("esborrat" if deleted else "no existix")
        return 0 if deleted else 1
    print("Ús: python -m app.centres list <codi> | delete <id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
