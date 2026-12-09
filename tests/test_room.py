"""Orchestrator behaviour, exercised with offline mock members."""

import asyncio
from pathlib import Path

import pytest

import collab.providers as providers
from room.orchestrator import Room
from room.workspace import WorkspaceError


def make_room(tmp_path: Path, members: str, room: str = "") -> Room:
    cfg = tmp_path / "room.toml"
    cfg.write_text(f"[room]\nsummarizer = \"a\"\n{room}\n{members}", encoding="utf-8")
    return Room(cfg, tmp_path / "data")


def member(name: str, **kw) -> str:
    lines = [f'[[member]]\nname = "{name}"\nkind = "mock"']
    for k, v in kw.items():
        lines.append(f"{k} = {v!r}" if not isinstance(v, bool) else f"{k} = {str(v).lower()}")
    return "\n".join(lines).replace("'", '"') + "\n"


async def run(room: Room, content: str, mode: str, **kw):
    room.workspace.ensure_project("p")
    s = room.store.add_session("t", "p", list(room.members))
    r = room.runner(s["id"])
    r.post(content, mode, **kw)
    await r.task
    return r, room.store.events(s["id"])


def kinds(events):
    return [(e["sender"], e["event_type"]) for e in events]


def test_mentions_resolve_ids_display_names_and_aliases(tmp_path):
    room = make_room(tmp_path, member("claude") + '[[member]]\nname = "gemini"\nkind = "mock"\n'
                     'display = "哈基米"\naliases = ["Gemini"]\n')
    assert room.find_mentions("@哈基米你怎么看？还有 @Claude，请审查") == ["gemini", "claude"]
    assert room.find_mentions("@GEMINI ok", exclude="gemini") == []
    assert room.find_mentions("@all 看一下", exclude="claude") == ["gemini"]


def test_chat_routes_to_mentioned_member_then_follows_model_mentions(tmp_path):
    room = make_room(tmp_path, member("a", mention="b") + member("b", mention="c") + member("c"))
    _, events = asyncio.run(run(room, "@a 请开始", "chat"))
    assert [s for s, t in kinds(events) if t == "message"] == ["PI", "a", "b", "c"]


def test_chat_without_mention_asks_everyone_once(tmp_path):
    room = make_room(tmp_path, member("a") + member("b") + member("c"))
    _, events = asyncio.run(run(room, "大家好", "chat"))
    assert [s for s, t in kinds(events) if t == "message"] == ["PI", "a", "b", "c"]


def test_discussion_ends_when_everyone_is_done_and_writes_unapproved_minutes(tmp_path):
    room = make_room(tmp_path, member("a", done_after=2) + member("b", done_after=1) + member("c", done_after=2))
    _, events = asyncio.run(run(room, "讨论求解器", "discuss"))
    assert kinds(events)[-2:] == [("a", "minutes"), ("system", "discussion_completed")]
    assert "budget_exceeded" not in [t for _, t in kinds(events)]
    minutes = next((room.workspace.root / "meetings").glob("*-s_*.md")).read_text(encoding="utf-8")
    assert "未经 PI 批准" in minutes
    decisions = room.workspace.read("p", "DECISIONS.md")
    assert "mock" not in decisions  # a summary never becomes an approved decision on its own


def test_budget_stops_a_discussion_that_never_converges(tmp_path):
    room = make_room(tmp_path, member("a", done_after=99) + member("b", done_after=99))
    _, events = asyncio.run(run(room, "讨论", "discuss", max_turns=4))
    spoken = [e for e in events if e["sender_kind"] == "model" and e["event_type"] == "message"]
    assert len(spoken) == 4
    assert "budget_exceeded" in [t for _, t in kinds(events)]


def test_loop_guard_lets_a_third_member_in(tmp_path):
    room = make_room(tmp_path, member("a", mention="b", done_after=99) +
                     member("b", mention="a", done_after=99) + member("c", done_after=99))
    _, events = asyncio.run(run(room, "讨论", "discuss", max_turns=6))
    assert "loop_guard" in [t for _, t in kinds(events)]
    assert "c" in [s for s, t in kinds(events) if t == "message"]


def test_blind_review_hides_other_reviews_until_cross_phase(tmp_path, monkeypatch):
    seen = []
    real = providers.call_mock

    def spy(cfg, system, user, on_delta):
        seen.append((cfg["name"], user))
        return real(cfg, system, user, on_delta)

    monkeypatch.setitem(providers.ADAPTERS, "mock", spy)
    room = make_room(tmp_path, member("a") + member("b") + member("c"))
    _, events = asyncio.run(run(room, "请审查这份方案", "review"))
    blind = [u for _, u in seen[:3]]
    assert all("[mock:" not in u and "请审查这份方案" in u for u in blind)
    cross = [u for _, u in seen[3:6]]
    assert all(u.count("（盲审意见）") == 3 for u in cross)
    types = [t for _, t in kinds(events)]
    assert types.count("review_submitted") == 3 and types[-1] == "discussion_completed"


def test_failing_member_is_reported_and_dropped_while_others_continue(tmp_path):
    room = make_room(tmp_path, member("a", done_after=3) + member("bad", fail=True) + member("c", done_after=3))
    _, events = asyncio.run(run(room, "讨论", "discuss"))
    failed = [e for e in events if e["event_type"] == "member_failed"]
    assert len(failed) == 2 and all(e["metadata"]["member"] == "bad" for e in failed)
    assert kinds(events)[-1] == ("system", "discussion_completed")


def test_proposal_needs_pi_approval_and_cannot_escape_the_project(tmp_path):
    good = "建议\n```proposal file=OPEN_QUESTIONS.md\n恢复概率取多少？\n```"
    bad = "```proposal file=../../USER_PROFILE.md\n覆盖\n```"
    room = make_room(tmp_path, member("a", always=good) + member("b", always=bad))
    r, events = asyncio.run(run(room, "@a @b 提议", "chat"))
    proposals = [e for e in events if e["event_type"] == "revision_proposed"]
    assert len(proposals) == 1 and proposals[0]["sender"] == "a"
    assert "revision_rejected" in [t for _, t in kinds(events)]
    assert "恢复概率" not in room.workspace.read("p", "OPEN_QUESTIONS.md")

    r.decide(proposals[0]["event_id"], approve=True)
    text = room.workspace.read("p", "OPEN_QUESTIONS.md")
    assert "恢复概率取多少？" in text and "提出者 a" in text
    with pytest.raises(WorkspaceError):
        r.decide(proposals[0]["event_id"], approve=True)  # already handled
    assert "PI 简介" in (room.workspace.root / "USER_PROFILE.md").read_text(encoding="utf-8")


def test_duplicate_reply_is_dropped(tmp_path):
    room = make_room(tmp_path, member("a", always="同一句话，没有新内容。") + member("b", done_after=1))
    _, events = asyncio.run(run(room, "讨论", "discuss", max_turns=6))
    assert [t for s, t in kinds(events) if s == "a"].count("message") == 1
    assert "duplicate_dropped" in [t for _, t in kinds(events)]


def test_stop_ends_the_run_without_minutes(tmp_path):
    room = make_room(tmp_path, member("a", done_after=99, delay=0.05) + member("b", done_after=99, delay=0.05))

    async def go():
        room.workspace.ensure_project("p")
        s = room.store.add_session("t", "p", list(room.members))
        r = room.runner(s["id"])
        r.post("讨论", "discuss")
        await asyncio.sleep(0.2)
        r.control("stop")
        await asyncio.wait_for(r.task, timeout=5)
        return r, room.store.events(s["id"])

    r, events = asyncio.run(go())
    types = [t for _, t in kinds(events)]
    assert r.state == "idle" and "discussion_stopped" in types and "minutes" not in types


def test_pi_interjection_is_seen_and_its_mention_jumps_the_queue(tmp_path):
    room = make_room(tmp_path, member("a", done_after=99, delay=0.02) +
                     member("b", done_after=99, delay=0.02) + member("c", done_after=99, delay=0.02))

    async def go():
        room.workspace.ensure_project("p")
        s = room.store.add_session("t", "p", list(room.members))
        r = room.runner(s["id"])
        r.post("讨论", "discuss", max_turns=3)
        await asyncio.sleep(0.05)          # a is speaking
        r.post("@c 先说说你的看法", "chat")  # interjection, not a new job
        await r.task
        return room.store.events(s["id"])

    events = asyncio.run(go())
    speakers = [s for s, t in kinds(events) if t == "message" and s != "PI"]
    assert speakers[:2] == ["a", "c"]


def test_pause_holds_the_next_turn_until_resume(tmp_path):
    room = make_room(tmp_path, member("a", done_after=99, delay=0.01) + member("b", done_after=99, delay=0.01))

    async def go():
        room.workspace.ensure_project("p")
        s = room.store.add_session("t", "p", list(room.members))
        r = room.runner(s["id"])
        r.post("讨论", "discuss", max_turns=4)
        await asyncio.sleep(0.02)
        r.control("pause")
        await asyncio.sleep(0.6)
        held = len([e for e in room.store.events(s["id"]) if e["sender_kind"] == "model"])
        state = r.state
        r.control("resume")
        await r.task
        total = len([e for e in room.store.events(s["id"]) if e["sender_kind"] == "model" and e["event_type"] == "message"])
        return held, state, total

    held, state, total = asyncio.run(go())
    assert state == "paused" and held <= 1 and total == 4


def test_cli_member_can_take_the_prompt_as_an_argument():
    import shlex, sys
    from collab.providers import ReviewError, call
    echo = shlex.quote(sys.executable) + " -c \"import sys; print(sys.argv[1][-4:], sys.stdin.read() == '')\""
    r = call({"name": "x", "kind": "cli", "command": echo, "prompt": "arg"}, "系统", "你好 & echo")
    assert r.text.strip() == "echo True"
    silent = shlex.quote(sys.executable) + " -c pass"
    with pytest.raises(ReviewError, match="没有输出"):
        call({"name": "x", "kind": "cli", "command": silent, "prompt": "arg"}, "s", "u")
