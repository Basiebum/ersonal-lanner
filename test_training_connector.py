import json

import pytest

import training_connector as tc
from app import app

KEY = "k" * 40


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("CONNECTOR_KEY", KEY)
    monkeypatch.setenv("INTERVALS_API_KEY", "test")
    return app.test_client()


def rpc(client, method, params=None, key=KEY):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {key}"},
    )


def call(client, name, **args):
    r = rpc(client, "tools/call", {"name": name, "arguments": args}).json["result"]
    text = r["content"][0]["text"]
    return text if r["isError"] else json.loads(text)


def test_website_still_works(client):
    assert client.get("/").status_code == 200


@pytest.mark.parametrize("key", ["", "wrong", "é"])
def test_wrong_key_is_refused(client, key):
    assert rpc(client, "tools/list", key=key).status_code == 401


@pytest.mark.parametrize("server_key", ["", "short"])
def test_closed_without_strong_server_key(client, monkeypatch, server_key):
    monkeypatch.setenv("CONNECTOR_KEY", server_key)
    assert rpc(client, "tools/list", key=server_key).status_code == 401


def test_duplicates_and_strava_stubs(client, monkeypatch):
    rows = [
        {"id": "i1", "type": "VirtualRide", "start_date_local": "2026-12-20T18:00:00", "elapsed_time": 3600},
        {"id": "i2", "type": "Ride", "start_date_local": "2026-12-20T18:01:00", "elapsed_time": 3500},
        {"id": "i3", "type": "Run", "start_date_local": "2026-12-20T19:05:00", "elapsed_time": 1800},
        {"id": "4", "start_date_local": "2026-12-21T10:00:00"},
    ]
    monkeypatch.setattr(tc, "intervals_get", lambda *a, **k: rows)
    out = call(client, "list_activities")
    dup = {a["id"]: a.get("possible_duplicate_of") for a in out["activities"]}
    assert dup == {"i1": None, "i2": "i1", "i3": None}
    assert out["hidden"].startswith("1 ")


def test_bad_input(client):
    assert "must look like" in call(client, "get_activity", activity_id="../athlete/0")
    assert "must be a date" in call(client, "get_wellness", oldest="yesterday")
    assert "not be after" in call(client, "get_planned", oldest="2026-12-02", newest="2026-12-01")
