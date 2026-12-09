"""HTTP + SSE front door. Listens on loopback only; remote access goes through `tailscale serve`."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from .orchestrator import Room
from .workspace import WorkspaceError

ROOT = Path(__file__).resolve().parent.parent
room = Room(Path(os.environ.get("ROOM_CONFIG", ROOT / "room.toml")),
            Path(os.environ.get("ROOM_DATA", ROOT / "data")))
app = FastAPI(title="S.H.E.N.R.E.N. Research Room")

ALLOWED = {u.lower() for u in room.cfg.get("remote", {}).get("allowed_users", [])}
PROXY_HEADERS = ("tailscale-user-login", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")


def viewer(request: Request) -> str | None:
    """Who is asking. The server listens on loopback only, so a request either
    comes straight from this machine ("local") or through `tailscale serve`,
    which adds forwarding headers and the caller's verified Tailscale login.
    Returns None when a proxied request is not from an allowed user."""
    if not any(h in request.headers for h in PROXY_HEADERS):
        return "local"
    login = request.headers.get("tailscale-user-login", "").lower()
    return login if login in ALLOWED else None


@app.middleware("http")
async def gate(request: Request, call_next):
    if viewer(request) is None:
        login = request.headers.get("tailscale-user-login") or "未知身份（可能是带标签的设备）"
        return JSONResponse({"detail": f"{login} 不在 room.toml 的 [remote] allowed_users 里"}, status_code=403)
    return await call_next(request)


class NewSession(BaseModel):
    title: str
    project: str
    members: list[str] | None = None


class Message(BaseModel):
    content: str
    mode: str = "chat"
    max_turns: int | None = None
    max_tokens: int | None = None


class Control(BaseModel):
    action: str


class Members(BaseModel):
    members: list[str]


class Decision(BaseModel):
    approve: bool


def runner(sid: str):
    try:
        return room.runner(sid)
    except KeyError:
        raise HTTPException(404, "会话不存在")


@app.get("/")
def index():
    return FileResponse(ROOT / "room" / "static" / "index.html")


@app.get("/api/state")
def state(request: Request):
    return {"viewer": viewer(request), "members": [room.public_member(m) for m in room.members.values()],
            "sessions": room.store.sessions(), "projects": room.workspace.projects(),
            "defaults": {k: room.cfg["room"][k] for k in ("max_turns", "max_tokens")},
            "language": room.cfg["room"]["language"]}


@app.post("/api/sessions")
def new_session(body: NewSession):
    try:
        room.workspace.ensure_project(body.project)
    except WorkspaceError as e:
        raise HTTPException(400, str(e))
    members = [n for n in (body.members or list(room.members)) if n in room.members]
    return room.store.add_session(body.title.strip() or "未命名讨论", body.project, members)


@app.get("/api/sessions/{sid}")
def session(sid: str):
    r = runner(sid)
    return {"session": r.session, "events": room.store.events(sid), "status": r.status()}


@app.put("/api/sessions/{sid}/members")
def set_members(sid: str, body: Members):
    runner(sid)
    room.store.set_members(sid, [n for n in body.members if n in room.members])
    return room.store.session(sid)


@app.post("/api/sessions/{sid}/message")
async def message(sid: str, body: Message):
    r = runner(sid)
    if body.mode not in ("chat", "review", "discuss"):
        raise HTTPException(400, "mode 必须是 chat / review / discuss")
    if not body.content.strip():
        raise HTTPException(400, "消息为空")
    if not r.active():
        raise HTTPException(400, "这个会话没有启用任何 AI 成员")
    return r.post(body.content.strip(), body.mode, body.max_turns, body.max_tokens)


@app.post("/api/sessions/{sid}/control")
async def control(sid: str, body: Control):
    if body.action not in ("pause", "resume", "stop"):
        raise HTTPException(400, "action 必须是 pause / resume / stop")
    r = runner(sid)
    r.control(body.action)
    return r.status()


@app.post("/api/sessions/{sid}/proposals/{event_id}")
async def decide(sid: str, event_id: str, body: Decision):
    try:
        return runner(sid).decide(event_id, body.approve)
    except WorkspaceError as e:
        raise HTTPException(400, str(e))


@app.get("/api/projects/{project}/files")
def files(project: str):
    try:
        return room.workspace.files(project)
    except WorkspaceError as e:
        raise HTTPException(400, str(e))


@app.get("/api/projects/{project}/file")
def file(project: str, path: str):
    try:
        return {"path": path, "content": room.workspace.read(project, path)}
    except WorkspaceError as e:
        raise HTTPException(404, str(e))


@app.get("/api/sessions/{sid}/stream")
async def stream(sid: str):
    r = runner(sid)
    q: asyncio.Queue = asyncio.Queue()
    r.subs.add(q)

    async def gen():
        try:
            yield f"data: {json.dumps(r.status(), ensure_ascii=False)}\n\n"
            while True:
                try:
                    obj = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            r.subs.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
