"""Story 3.2 — leitura REAL do saldo do Claude (1 mensagem mínima à assinatura, modelo haiku).
Story 10.6 — leitura REAL por `claude -p "/usage"` (US$ 0, 0 turnos), no fim do arquivo.

Só roda com `COCKPIT_REAL=1`. Manda "Reply with exactly OK." ao `claude_code` numa pasta
temporária (modo só ler), confere que `data/claude-rate-limits.json` foi gravado e que
`quota_claude.read()` devolve `source: "medido"` com `used_pct` entre 0 e 100.
"""
import json
import time

import pytest

from cockpit import cli_backends, procs, quota_claude
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


def test_real_message_records_and_reads_the_balance(tmp_path, monkeypatch, capsys):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()["backends"]["claude_code"]
    cfg["model"] = "haiku"
    cfg["timeout_seconds"] = 240
    backend = cli_backends.make("claude_code", cfg)
    assert backend.available() == (True, "")
    project = tmp_path / "projeto"
    project.mkdir()
    chat = {"id": "real-quota", "project_dir": str(project), "mode": "read", "cli_session": {}}
    before = time.time()
    try:
        events = list(backend.send(chat, "Reply with exactly OK."))
    finally:
        procs.kill_all()
    assert events[-1]["type"] == "done"

    path = quota_claude.file_path()
    assert path.is_file(), "o arquivo de saldo não foi gravado"
    raw = json.loads(path.read_bytes().decode("utf-8"))
    out = quota_claude.read()
    with capsys.disabled():
        print("\nARQUIVO:", json.dumps(raw, ensure_ascii=False))
        print("LIDO:", json.dumps(out, ensure_ascii=False))
    assert raw["read_at"] >= int(before) - 1
    assert out["id"] == "claude_code" and out["source"] == "medido"
    assert 0 <= out["used_pct"] <= 100
    assert all(0 <= w["used_pct"] <= 100 for w in out["windows"])


def test_real_usage_read_is_free_parsed_and_leaves_no_ai_memory_session(tmp_path, monkeypatch, capsys):
    """`claude -p "/usage"` de verdade pelo `UsageReader`: custo 0, 0 turnos, % da semana lido,
    arquivo gravado com `source: "usage"` e nenhuma sessão do ai-memory na pasta usada. Para
    comparar com o `/usage` do Claude Code interativo, veja o número impresso."""
    import os
    import sqlite3
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    data = tmp_path / "usage-real-data"
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(data))
    cfg = cfgmod.load_config()["backends"]["claude_code"]
    backend = cli_backends.make("claude_code", cfg)
    assert backend.available() == (True, "")
    reader = quota_claude.UsageReader()
    try:
        assert reader.maybe_refresh(backend, explicit=True) is True
        assert reader.reading is True
        assert reader.maybe_refresh(backend, explicit=True) is False  # nunca duas ao mesmo tempo
        assert reader.wait(120), "o /usage passou de 120 s"
    finally:
        procs.kill_all()
    assert reader.failure is None, reader.failure
    assert procs.running() == []
    assert reader.last_info["cost_usd"] == 0
    raw = json.loads(quota_claude.file_path().read_bytes().decode("utf-8"))
    assert raw["source"] == "usage" and 0 <= raw["windows"]["seven_day"]["utilization"] <= 1
    out = quota_claude.read()
    with capsys.disabled():
        print("ARQUIVO:", json.dumps(raw, ensure_ascii=False))
        print("LIDO:", json.dumps(out, ensure_ascii=False))
        print("CUSTO:", reader.last_info)
    assert out["source"] == "medido" and out["read_source"] == "usage" and out["reading"] is False
    assert 0 <= out["used_pct"] <= 100 and out["read_label"].startswith("lido do /usage ")

    db = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ai-memory", "db", "memory.sqlite")
    if os.path.isfile(db):
        time.sleep(3)
        con = sqlite3.connect(f"file:{db.replace(chr(92), '/')}?mode=ro", uri=True, timeout=5)
        try:
            n = con.execute("select count(*) from sessions where cwd like ?", ("%" + data.name + "%",)).fetchone()[0]
        finally:
            con.close()
        assert n == 0, "o /usage criou sessão no ai-memory"
