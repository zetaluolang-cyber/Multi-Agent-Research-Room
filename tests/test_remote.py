"""Remote access gate: local requests pass, proxied ones need an allowed Tailscale login."""

import importlib

import pytest
from fastapi.testclient import TestClient

SERVE = {"x-forwarded-for": "100.64.0.7", "x-forwarded-proto": "https", "x-forwarded-host": "box.tail1234.ts.net"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    def make(allowed: str):
        cfg = tmp_path / "room.toml"
        cfg.write_text(f'[[member]]\nname = "a"\nkind = "mock"\n[remote]\nallowed_users = {allowed}\n', encoding="utf-8")
        monkeypatch.setenv("ROOM_CONFIG", str(cfg))
        monkeypatch.setenv("ROOM_DATA", str(tmp_path / "data"))
        import room.server
        return TestClient(importlib.reload(room.server).app)
    return make


def test_local_request_is_allowed_without_any_allowlist(client):
    r = client("[]").get("/api/state")
    assert r.status_code == 200 and r.json()["viewer"] == "local"


def test_proxied_request_is_refused_when_allowlist_is_empty(client):
    r = client("[]").get("/api/state", headers={**SERVE, "tailscale-user-login": "me@example.com"})
    assert r.status_code == 403


def test_allowed_tailscale_user_gets_in_case_insensitively(client):
    r = client('["Me@Example.com"]').get("/api/state", headers={**SERVE, "tailscale-user-login": "me@example.com"})
    assert r.status_code == 200 and r.json()["viewer"] == "me@example.com"


def test_other_tailnet_user_and_tagged_device_are_refused_everywhere(client):
    c = client('["me@example.com"]')
    other = {**SERVE, "tailscale-user-login": "guest@example.com"}
    for path in ("/", "/api/state", "/api/sessions/s_x/stream"):
        assert c.get(path, headers=other).status_code == 403
        assert c.get(path, headers=SERVE).status_code == 403  # tagged device: no login header
    assert c.post("/api/sessions", json={"title": "t", "project": "p"}, headers=other).status_code == 403
