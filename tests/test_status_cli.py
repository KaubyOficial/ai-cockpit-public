"""Story 3.3 (integração): `python -m cockpit status` com leitores falsos."""
import json
import sqlite3
import time

import pytest

from cockpit import quota, quota_codex
from cockpit import config as cfgmod
from cockpit.__main__ import main


def make_state(folder):
    folder.mkdir()
    con = sqlite3.connect(folder / "runtime.sqlite3")
    con.execute("CREATE TABLE cooldown(provider TEXT PRIMARY KEY, until REAL)")
    con.execute("""CREATE TABLE token_ledger(id INTEGER PRIMARY KEY, day TEXT NOT NULL, token_group TEXT NOT NULL,
                   model TEXT NOT NULL, reserved INTEGER NOT NULL, actual INTEGER, input_tokens INTEGER,
                   output_tokens INTEGER)""")
    con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual) VALUES(?,?,?,?,?)",
                (time.strftime("%Y-%m-%d", time.gmtime()), "gemini", "m", 100, 90))
    con.commit()
    con.close()


@pytest.fixture(autouse=True)
def fake_readers(tmp_path, home, monkeypatch):
    make_state(tmp_path / "state")
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, c in cfgmod.load_config()["backends"].items():
        if "key_file" in c:
            (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())
    now = time.time()
    monkeypatch.setattr(quota.quota_claude, "read", lambda **kw: {
        "id": "claude_code", "state": "ok", "source": "medido", "read_at": now,
        "windows": [{"name": "5h", "used_pct": 12.0, "resets_at": now + 3600}]})
    monkeypatch.setattr(quota.quota_codex, "read", lambda **kw: {
        "id": "codex", "state": "ok", "source": "medido", "read_at": now,
        "windows": [{"name": "5h", "used_pct": 0.0, "resets_at": now + 3600},
                    {"name": "7d", "used_pct": 75.0, "resets_at": now + 86400}]})


def expected_ids():
    config = cfgmod.load_config()
    return list(config["order"]) + [b for b in config["backends"] if b not in config["order"]]


def test_status_texto(capsys):
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    lines = out.rstrip("\n").split("\n")
    assert lines[0].split()[:5] == ["backend", "estado", "usado", "renova", "obs"]
    assert [ln.split()[0] for ln in lines[2:]] == expected_ids()
    assert "5h 0% · 7d 75%" in out and "5h 12%" in out
    assert "(Brasília, UTC−03:00)" in out or "(UTC" in out
    assert "proxy FCC sem contador de cota" in out
    assert "90/200.000 tok" in out


def test_status_json(capsys):
    assert main(["status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [e["id"] for e in data] == expected_ids()
    assert all({"id", "state", "source", "read_at"} <= set(e) for e in data)
    assert {e["id"]: e["state"] for e in data}["anthropic"] == "paid_off"


def test_status_paid_liga_os_pagos(capsys):
    assert main(["status", "--json", "--paid"]) == 0
    data = {e["id"]: e for e in json.loads(capsys.readouterr().out)}
    assert data["anthropic"]["state"] != "paid_off" and data["api"]["state"] != "paid_off"


def test_status_refresh_limpa_o_cache_do_codex(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(quota_codex, "reset_cache", lambda: calls.append(1))
    assert main(["status", "--refresh"]) == 0
    assert calls == [1]
    capsys.readouterr()
    assert main(["status"]) == 0
    assert calls == [1]


def test_status_nao_escreve_no_estado(tmp_path):
    db = tmp_path / "state" / "runtime.sqlite3"
    before = db.read_bytes()
    main(["status"])
    assert db.read_bytes() == before
    assert sorted(p.name for p in db.parent.iterdir()) == ["runtime.sqlite3"]
