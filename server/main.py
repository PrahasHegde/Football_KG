"""
Football KG web application.

    uvicorn server.main:app --reload          # API on http://localhost:8000
    (cd web && npm run dev)                    # UI with hot reload on http://localhost:5173

After `npm run build` in web/, the API also serves the built UI at http://localhost:8000.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import mimetypes
import threading
import os
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

from .agent import MODEL, Agent  # noqa: E402  (reads env vars at import)
from .media import CONTACT, OFFLINE, Media  # noqa: E402
from .store import LABELS, Store  # noqa: E402

# Vercel (and other function hosts) freeze the process between requests and run many short-lived copies:
# background warm-ups there would only slow the first request down, and the CDN does the caching instead.
SERVERLESS = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))

store = Store()
agent = Agent(store)
media = Media(store.q("SELECT team_id AS id, name, matches FROM teams"))
# Resolve every team's flag + crest in the background (one-off; cached in app_data/media.sqlite).
media.clubs = store.q("SELECT club_id AS id, tm_club_id AS tm, name FROM clubs")
if OFFLINE:
    # no network: serve whatever is cached, never wait for a warm-up that can't happen
    media._teams_ready.set()
    media._clubs_ready.set()
else:
    threading.Thread(target=media.warm_all, daemon=True).start()  # teams, then club logos (serial)
    # Pre-fetch top scorers at low priority so famous players already have photos (fewer when we're on
    # Wikimedia's slow anonymous tier, so the warm-up doesn't delay what you actually look at).
    if not SERVERLESS:
        media.enqueue(store.q("SELECT player_id AS id, name, team FROM players ORDER BY goals DESC LIMIT ?",
                              [300 if CONTACT else 40]), priority=5)

app = FastAPI(title="Football KG", version="1.0.0")


# Big, unchanging responses are encoded and gzipped once and then served as bytes (see _send). On a 0.1-CPU host,
# re-serialising a 240 KB view cost ~0.5 s per request.
PRECOMPRESSED = ("/assets/", "/api/overview", "/api/clubs/universe", "/api/clubs/pipeline", "/api/discover",
                 "/api/media/teams", "/api/media/clubs")


class _GZip(GZipMiddleware):
    """Compress the remaining JSON on the fly, but never the chat's SSE stream (older Starlette versions buffer
    it, holding back the agent's answer until it ends) nor what is already gzipped."""

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] == "http" and (scope["path"].startswith("/api/chat")
                                        or scope["path"].startswith(PRECOMPRESSED)):
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


app.add_middleware(_GZip, minimum_size=1024, compresslevel=6)


# Browsers revalidate (a cheap 304 until the next deploy); shared caches such as Vercel's CDN may keep the
# response, so after the first visitor it is served from the edge without running Python. Deploys purge it.
PER_DEPLOY = "public, max-age=0, must-revalidate, s-maxage=31536000"


# Answers that depend only on the (read-only) DB: cacheable by the CDN until the next deploy. Not the quiz
# (random), media lookups (they improve as photos are found) or anything that isn't a GET.
CDN_CACHEABLE = ("/api/meta", "/api/search", "/api/entity/", "/api/expand/", "/api/h2h", "/api/compare/",
                 "/api/path")


class _CacheHeaders:
    """Pure ASGI (no buffering, so the chat stream passes straight through)."""

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or scope["method"] != "GET" or not scope["path"].startswith(CDN_CACHEABLE):
            return await self.app(scope, receive, send)

        async def send_with_cache(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start" and message["status"] == 200:
                headers = list(message.get("headers", []))
                if not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", PER_DEPLOY.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cache)


app.add_middleware(_CacheHeaders)


class _Blob:
    """A response body kept both plain and gzipped, with an ETag so revisits get a body-less 304."""
    __slots__ = ("raw", "gz", "etag", "media_type")

    def __init__(self, raw: bytes, media_type: str = "application/json") -> None:
        self.raw, self.gz, self.media_type = raw, gzip.compress(raw, 9), media_type
        self.etag = '"' + hashlib.blake2b(raw, digest_size=12).hexdigest() + '"'


def _json_blob(data: object) -> _Blob:
    return _Blob(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str).encode())


def _send(request: Request, blob: _Blob, cache: str = PER_DEPLOY) -> Response:
    headers = {"ETag": blob.etag, "Cache-Control": cache, "Vary": "Accept-Encoding"}
    if blob.etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(blob.gz, media_type=blob.media_type, headers={**headers, "Content-Encoding": "gzip"})
    return Response(blob.raw, media_type=blob.media_type, headers=headers)


# The DB is read-only, so the big home views only ever need computing once per process.
_overview = lru_cache(maxsize=32)(lambda *args: _json_blob(store.overview(*args)))
_club_universe = lru_cache(maxsize=1)(lambda: _json_blob(store.club_universe()))
_pipeline = lru_cache(maxsize=1)(lambda: _json_blob(store.pipeline()))
_discover = lru_cache(maxsize=1)(lambda: _json_blob(store.discover))
_media_lists: dict[str, _Blob] = {}   # team/club image maps, frozen once their warm-up has finished
_NOT_READY = {"teams": _json_blob({"ready": False, "teams": {}}), "clubs": _json_blob({"ready": False, "clubs": {}})}
NO_STORE = "no-store"   # for "not ready yet" answers, which must never be cached


def _media_list(kind: str) -> _Blob:
    if kind not in _media_lists:
        ready = (media._teams_ready if kind == "teams" else media._clubs_ready).is_set()
        if not ready:
            return _NOT_READY[kind]
        images = media.team_images() if kind == "teams" else media.club_images()
        _media_lists[kind] = _json_blob({"ready": True, kind: images})
    return _media_lists[kind]


def _prewarm() -> None:
    """Compute what the first page load asks for before anyone asks (slow hosts have a fraction of a CPU)."""
    try:
        store.meta  # noqa: B018 - cached_property
        _overview(200, None, None, None, 3)
        _media_list("teams")
        _club_universe()
        _pipeline()
        _media_list("clubs")
        _discover()
        store.find_path("T:brazil", "T:india")  # builds the path-finding arrays (~0.5 s of CPU)
    except Exception:  # noqa: BLE001 - only a warm-up; requests compute on demand
        logging.getLogger(__name__).exception("pre-warm failed")


# ---------------------------------------------------------------- media (Wikidata / Wikipedia)
@app.get("/api/media/teams")
def media_teams(request: Request) -> Response:
    """Flag + crest URLs for every team; `ready` is false while the first-ever lookup is running."""
    blob = _media_list("teams")
    return _send(request, blob, NO_STORE if blob is _NOT_READY["teams"] else PER_DEPLOY)


class IdsRequest(BaseModel):
    ids: list[str] = Field(..., max_length=60)


@app.get("/api/media/clubs")
def media_clubs(request: Request) -> Response:
    blob = _media_list("clubs")
    return _send(request, blob, NO_STORE if blob is _NOT_READY["clubs"] else PER_DEPLOY)


@app.post("/api/media/players")
def media_players(req: IdsRequest) -> dict:
    """Photos for players on the canvas: cached ones now, the rest queued (`pending`) for a re-poll."""
    rows = store.players_info([i for i in req.ids if i.startswith("P:")])
    return media.players(rows)


@app.get("/api/media/entity/{node_id:path}")
def media_entity(node_id: str) -> dict:
    """Rich media for the Inspector: player bio + clubs, or team flag + crest + summary."""
    n = store.node(node_id)
    if n is None:
        raise HTTPException(404, f"No entity {node_id}")
    if n["label"] == "Player":
        info = store.players_info([node_id])
        if info:
            return {"player": Media.player_public(media.player(node_id, info[0]["name"], info[0]["team"]))}
    if n["label"] == "Team":
        return {"team": media.team_detail(node_id, n["name"])}
    return {}


@app.get("/api/img", include_in_schema=False)
def image(u: str) -> FileResponse:
    """Same-origin, disk-cached proxy for Wikimedia images (keeps the canvas exportable)."""
    path = media.image_file(u)
    if path is None:
        raise HTTPException(404, "Image unavailable")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=2592000, s-maxage=2592000, immutable"})


# ---------------------------------------------------------------- graph API
@app.get("/api/meta")
def meta() -> dict:
    return {
        **store.meta,
        "agent": {"model": MODEL, "provider": "Groq", "api_key_set": bool(os.getenv("GROQ_API_KEY"))},
    }


@app.get("/api/search")
def search(q: str = Query(..., min_length=1), label: str | None = None, limit: int = Query(12, le=50)) -> list[dict]:
    if label and label not in LABELS:
        raise HTTPException(400, f"label must be one of {LABELS}")
    return store.search(q, label, limit)


@app.get("/api/entity/{node_id:path}")
def entity(node_id: str) -> dict:
    e = store.entity(node_id)
    if e is None:
        raise HTTPException(404, f"No entity {node_id}")
    return e


@app.get("/api/expand/{node_id:path}")
def expand(node_id: str, limit: int = Query(12, ge=1, le=200), type: str | None = None,
           direction: str | None = Query(None, pattern="^(in|out)$")) -> dict:
    if store.node(node_id) is None:
        raise HTTPException(404, f"No entity {node_id}")
    return store.expand(node_id, limit, type, direction)


class SubgraphRequest(BaseModel):
    ids: list[str] = Field(..., max_length=500)


@app.post("/api/subgraph")
def subgraph(req: SubgraphRequest) -> dict:
    return store.subgraph(req.ids)


@app.get("/api/overview")
def overview(request: Request, top: int = Query(200, ge=10, le=337), min_meetings: int | None = Query(None, ge=1),
             start: int | None = Query(None, ge=1872, le=2100), end: int | None = Query(None, ge=1872, le=2100),
             backbone: int = Query(3, ge=0, le=8)) -> Response:
    return _send(request, _overview(top, min_meetings, start, end, backbone))


@app.get("/api/clubs/universe")
def club_universe(request: Request) -> Response:
    return _send(request, _club_universe())


@app.get("/api/clubs/pipeline")
def club_pipeline(request: Request) -> Response:
    return _send(request, _pipeline())


@app.get("/api/h2h")
def h2h(a: str, b: str) -> dict:
    res = store.h2h(a, b)
    if res is None:
        raise HTTPException(404, "Both ids must be teams")
    return {**res, "graph": store.h2h_graph(a, b)}


@app.get("/api/compare/players")
def compare_players(a: str, b: str) -> dict:
    res = store.compare_players(a, b)
    if res is None:
        raise HTTPException(404, "Both ids must be players")
    return res


@app.get("/api/quiz/new")
def quiz_new(level: str = Query("easy", pattern="^(easy|medium|hard)$")) -> dict:
    return store.quiz_new(level)


class GuessRequest(BaseModel):
    token: str = Field(..., max_length=40)
    guess: str | None = Field(None, max_length=200)
    reveal: bool = False


@app.post("/api/quiz/guess")
def quiz_guess(req: GuessRequest) -> dict:
    res = store.quiz_guess(req.token, req.guess, req.reveal)
    if res is None:
        raise HTTPException(404, "Unknown or finished quiz")
    return res


@app.get("/api/discover")
def discover(request: Request) -> Response:
    return _send(request, _discover())


@app.get("/api/path")
def path(src: str, dst: str, via_teams: bool = True) -> dict:
    return store.find_path(src, dst, via_teams)


# ---------------------------------------------------------------- agent API
class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    conversation_id: str | None = None
    history: list[dict] | None = Field(None, max_length=400)   # from the previous "history" event


def _sse(events: Iterator[dict]) -> Iterator[str]:
    for ev in events:
        yield f"data: {json.dumps(ev, default=str, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
def chat(req: ChatRequest) -> StreamingResponse:
    return StreamingResponse(
        _sse(agent.chat(req.conversation_id, req.message, req.history)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.delete("/api/chat/{conversation_id}")
def reset_chat(conversation_id: str) -> dict:
    agent.reset(conversation_id)
    return {"ok": True}


# ---------------------------------------------------------------- built frontend
# Local/Docker: the Vite build. Vercel: the CDN serves public/ (copied there by scripts/vercel_build.py) before
# the function is asked, so this is only the fallback for "/" and unknown paths.
DIST = ROOT / "web" / "dist" if (ROOT / "web" / "dist").exists() else ROOT / "public"
if DIST.exists():
    _assets: dict[str, _Blob] = {}
    # explicit: on Windows, mimetypes reads the registry and may call .js "text/plain"
    ASSET_TYPES = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".json": "application/json"}

    @app.get("/assets/{name}", include_in_schema=False)
    def asset(name: str, request: Request) -> Response:
        """Hashed Vite bundles: gzipped once, then kept by browsers for good (the name changes with the content)."""
        if name not in _assets:
            f = DIST / "assets" / name
            if "/" in name or "\\" in name or not f.is_file():
                raise HTTPException(404)
            _assets[name] = _Blob(f.read_bytes(), ASSET_TYPES.get(f.suffix) or mimetypes.guess_type(name)[0]
                                  or "application/octet-stream")
        return _send(request, _assets[name], cache="public, max-age=31536000, immutable")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> FileResponse:
        candidate = DIST / full_path
        if full_path and candidate.is_file() and DIST in candidate.resolve().parents:
            return FileResponse(candidate)
        return FileResponse(DIST / "index.html")


# Last, so every endpoint function the warm-up calls is defined. Off under pytest/CI (FKG_OFFLINE) to keep tests quick.
if not OFFLINE and not SERVERLESS:
    threading.Thread(target=_prewarm, daemon=True, name="prewarm").start()
