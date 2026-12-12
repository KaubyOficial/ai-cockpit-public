"""Story 3.1: saldo de grátis e pagas (cockpit/quota.py), com ledger falso."""
import calendar
import sqlite3
import time

import pytest

from cockpit import backends, keys, quota

SCHEMA = [
    "CREATE TABLE cooldown(provider TEXT PRIMARY KEY, until REAL)",
    """CREATE TABLE token_ledger(id INTEGER PRIMARY KEY, day TEXT NOT NULL, token_group TEXT NOT NULL,
       model TEXT NOT NULL, reserved INTEGER NOT NULL, actual INTEGER, input_tokens INTEGER,
       output_tokens INTEGER)""",
    "CREATE TABLE extra_usage(id INTEGER PRIMARY KEY, day TEXT, provider TEXT, reserved INTEGER, actual INTEGER)",
]

# 2026-11-10 23:59:00 UTC e 2026-11-11 00:01:00 UTC
BEFORE_MIDNIGHT = calendar.timegm((2026, 11, 10, 23, 59, 0))
AFTER_MIDNIGHT = calendar.timegm((2026, 11, 11, 0, 1, 0))
MIDNIGHT = calendar.timegm((2026, 11, 11, 0, 0, 0))


@pytest.fixture
def db(tmp_path):
    con = sqlite3.connect(tmp_path / "runtime.sqlite3")
    for sql in SCHEMA:
        con.execute(sql)
    con.commit()
    yield con
    con.close()


def add_ledger(con, day, group, reserved, actual=None, model="m"):
    con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual) VALUES(?,?,?,?,?)",
                (day, group, model, reserved, actual))
    con.commit()


def put_key(home, name):
    folder = home / ".secrets"
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.key").write_bytes(b"k" * 20)


def cfg(**extra):
    base = {"enabled": True, "paid": False, "kind": "http", "model": "x"}
    base.update(extra)
    return base


# ----------------------------------------------------------------------------- fmt_local

def test_fmt_local_brasilia_hoje_e_outro_dia(monkeypatch):
    stamps = {
        1: time.struct_time((2026, 11, 10, 14, 5, 0, 1, 314, 0, "-03", -10800)),
        2: time.struct_time((2026, 11, 10, 8, 0, 0, 1, 314, 0, "-03", -10800)),
        3: time.struct_time((2026, 11, 12, 9, 7, 0, 3, 316, 0, "-03", -10800)),
    }
    monkeypatch.setattr(quota.time, "localtime", lambda e=None: stamps[e])
    assert quota.fmt_local(1, now=2) == "14:05 (Brasília, UTC−03:00)"
    assert quota.fmt_local(3, now=2) == "12/11 09:07 (Brasília, UTC−03:00)"


def test_fmt_local_outro_offset_sem_brasilia(monkeypatch):
    def local(epoch=None):
        return time.struct_time((2026, 11, 10, 14, 5, 0, 1, 314, 0, "CET", 3600))
    monkeypatch.setattr(quota.time, "localtime", local)
    assert quota.fmt_local(1, now=1) == "14:05 (UTC+01:00)"

    def local_half(epoch=None):
        return time.struct_time((2026, 11, 10, 14, 5, 0, 1, 314, 0, "IST", -12600))
    monkeypatch.setattr(quota.time, "localtime", local_half)
    assert quota.fmt_local(1, now=1) == "14:05 (UTC−03:30)"


def test_fmt_local_real_tem_fuso_escrito():
    text = quota.fmt_local(time.time())
    assert text.endswith(")") and "UTC" in text


# ----------------------------------------------------------------------------- somas

def test_soma_do_dia_ledger_mais_extra_usage(db, home):
    put_key(home, "gemini")
    add_ledger(db, "2026-11-10", "gemini", 1000, actual=300)
    add_ledger(db, "2026-11-10", "gemini", 500)  # reserva sem acerto conta pelo reservado
    add_ledger(db, "2026-11-10", "groq", 9999, actual=9999)  # outro grupo
    db.execute("INSERT INTO extra_usage(day,provider,reserved,actual) VALUES('2026-11-10','gemini',700,200)")
    db.execute("INSERT INTO extra_usage(day,provider,reserved,actual) VALUES('2026-11-10','groq',50,50)")
    db.commit()
    entry = quota.ledger_status("gemini", cfg(daily_tokens=2000, daily_requests=20),
                                con=db, now=BEFORE_MIDNIGHT)
    assert entry["state"] == "ok" and entry["source"] == "local"
    assert entry["used_tokens_today"] == 300 + 500 + 200
    assert entry["used_requests_today"] == 3
    assert entry["limit_tokens_today"] == 2000 and entry["limit_requests_today"] == 20
    assert entry["used_pct"] == pytest.approx(50.0)  # tokens 1000/2000 vence pedidos 3/20
    assert entry["resets_at"] == MIDNIGHT
    assert entry["read_at"] == BEFORE_MIDNIGHT


def test_used_pct_vem_dos_pedidos_quando_maior(db, home):
    put_key(home, "gemini")
    for _ in range(10):
        add_ledger(db, "2026-11-10", "gemini", 10, actual=10)
    entry = quota.ledger_status("gemini", cfg(daily_tokens=100000, daily_requests=20), con=db,
                                now=BEFORE_MIDNIGHT)
    assert entry["used_pct"] == pytest.approx(50.0)


def test_sem_teto_nao_tem_used_pct(db, home):
    put_key(home, "openrouter")
    add_ledger(db, "2026-11-10", "openrouter", 10, actual=10)
    entry = quota.ledger_status("openrouter", cfg(), con=db, now=BEFORE_MIDNIGHT)
    assert "used_pct" not in entry and entry["limit_tokens_today"] is None
    assert entry["used_tokens_today"] == 10
    assert entry["note"] == "teto não publicado"


def test_virada_do_dia_utc(db, home):
    put_key(home, "gemini")
    add_ledger(db, "2026-11-10", "gemini", 400, actual=400)
    before = quota.ledger_status("gemini", cfg(daily_tokens=1000), con=db, now=BEFORE_MIDNIGHT)
    after = quota.ledger_status("gemini", cfg(daily_tokens=1000), con=db, now=AFTER_MIDNIGHT)
    assert before["used_tokens_today"] == 400 and before["resets_at"] == MIDNIGHT
    assert after["used_tokens_today"] == 0 and after["used_requests_today"] == 0
    assert after["source"] == "local"  # zero medido, não inventado
    assert after["resets_at"] == MIDNIGHT + 86400


def test_dia_utc_igual_ao_da_camada(monkeypatch):
    assert quota.utc_day(BEFORE_MIDNIGHT) == "2026-11-10"
    assert quota.utc_day(AFTER_MIDNIGHT) == "2026-11-11"
    assert quota.utc_day(time.time()) == backends.runtime._day()


# ----------------------------------------------------------------------------- estados

def test_cooldown_com_hora_e_fuso(db, home):
    put_key(home, "groq")
    until = BEFORE_MIDNIGHT + 300
    db.execute("INSERT INTO cooldown VALUES('groq',?)", (until,))
    db.commit()
    entry = quota.ledger_status("groq", cfg(daily_tokens=1000), con=db, now=BEFORE_MIDNIGHT)
    assert entry["state"] == "cooldown" and entry["cooldown_until"] == until
    assert entry["note"].startswith("volta ") and "UTC" in entry["note"]
    assert quota.fmt_local(until, BEFORE_MIDNIGHT) in entry["note"]
    assert entry["used_tokens_today"] == 0  # números aparecem também em cooldown


def test_cooldown_vencido_nao_conta(db, home):
    put_key(home, "groq")
    db.execute("INSERT INTO cooldown VALUES('groq',?)", (BEFORE_MIDNIGHT - 1,))
    db.commit()
    assert quota.ledger_status("groq", cfg(), con=db, now=BEFORE_MIDNIGHT)["state"] == "ok"


def test_no_key(db):
    entry = quota.ledger_status("gemini", cfg(daily_tokens=1000), con=db, now=BEFORE_MIDNIGHT)
    assert entry["state"] == "no_key" and entry["used_tokens_today"] == 0


def test_off(db, home):
    put_key(home, "gemini")
    entry = quota.ledger_status("gemini", cfg(enabled=False), con=db, now=BEFORE_MIDNIGHT)
    assert entry["state"] == "off"


def test_paid_off_e_paid_on_com_gasto_visivel(db, home):
    put_key(home, "anthropic")
    add_ledger(db, "2026-11-10", "anthropic", 100, actual=80)
    off = quota.ledger_status("anthropic", cfg(paid=True), con=db, now=BEFORE_MIDNIGHT)
    on = quota.ledger_status("anthropic", cfg(paid=True), con=db, now=BEFORE_MIDNIGHT, paid=True)
    assert off["state"] == "paid_off" and on["state"] == "ok"
    assert off["used_tokens_today"] == on["used_tokens_today"] == 80
    assert "used_pct" not in on and on["limit_tokens_today"] is None
    assert "sem teto" in on["note"]


def test_precedencia(db, home):
    put_key(home, "anthropic")
    db.execute("INSERT INTO cooldown VALUES('anthropic',?)", (BEFORE_MIDNIGHT + 60,))
    db.commit()
    paid = cfg(paid=True)
    # cooldown > paid_off
    assert quota.ledger_status("anthropic", paid, con=db, now=BEFORE_MIDNIGHT)["state"] == "cooldown"
    # no_key > cooldown
    db.execute("INSERT INTO cooldown VALUES('gemini',?)", (BEFORE_MIDNIGHT + 60,))
    db.commit()
    assert quota.ledger_status("gemini", cfg(), con=db, now=BEFORE_MIDNIGHT)["state"] == "no_key"
    # off > no_key
    assert quota.ledger_status("gemini", cfg(enabled=False), con=db, now=BEFORE_MIDNIGHT)["state"] == "off"
    # no_key > paid_off
    assert quota.ledger_status("api", cfg(paid=True, model="gpt-5.6-terra"), con=db,
                               now=BEFORE_MIDNIGHT)["state"] == "no_key"


# ----------------------------------------------------------------------------- rotas

def test_api_usa_o_grupo_do_modelo_e_diz_que_e_compartilhado(db, home):
    put_key(home, "api")
    add_ledger(db, "2026-11-10", "group1", 1_000_000, actual=1_050_000, model="gpt-5.6-luna")
    add_ledger(db, "2026-11-10", "group2", 5, actual=5, model="gpt-5.6-sol")
    entry = quota.ledger_status("api", cfg(paid=True, model="gpt-5.6-terra"), con=db,
                                now=BEFORE_MIDNIGHT, paid=True)
    assert entry["used_tokens_today"] == 1_050_000
    assert entry["limit_tokens_today"] == 2_100_000
    assert entry["used_pct"] == pytest.approx(50.0)
    assert "group1" in entry["note"] and "compartilhado" in entry["note"]


def test_api_modelo_sem_grupo_e_desconhecido(db, home):
    put_key(home, "api")
    entry = quota.ledger_status("api", cfg(paid=True, model="modelo-que-nao-existe"), con=db,
                                now=BEFORE_MIDNIGHT, paid=True)
    assert entry["source"] == "desconhecido" and "used_tokens_today" not in entry
    assert "desconhecido" in entry["note"]


def test_fcc_usa_ledger_da_rota_fcc_sem_chave(db):
    add_ledger(db, "2026-11-10", "fcc", 40, actual=30)
    entry = quota.ledger_status("fcc", cfg(base_url="http://127.0.0.1:8082/v1"), con=db,
                                now=BEFORE_MIDNIGHT)
    assert entry["state"] == "ok" and entry["used_tokens_today"] == 30


# ----------------------------------------------------------------------------- ausências

def test_sem_arquivo_do_ledger_e_desconhecido(tmp_path, monkeypatch, home):
    put_key(home, "gemini")
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "nao-existe"))
    entry = quota.ledger_status("gemini", cfg(daily_tokens=1000), now=BEFORE_MIDNIGHT)
    assert entry["state"] == "ok" and entry["source"] == "desconhecido"
    assert "used_tokens_today" not in entry and "used_pct" not in entry
    assert not (tmp_path / "nao-existe").exists()  # nunca cria nada


def test_sem_tabela_token_ledger_e_desconhecido(tmp_path, home):
    put_key(home, "gemini")
    con = sqlite3.connect(tmp_path / "vazio.sqlite3")
    entry = quota.ledger_status("gemini", cfg(), con=con, now=BEFORE_MIDNIGHT)
    con.close()
    assert entry["source"] == "desconhecido" and "ledger sem tabela" in entry["note"]


def test_sem_extra_usage_ou_cooldown_so_soma_o_ledger(tmp_path, home):
    put_key(home, "gemini")
    con = sqlite3.connect(tmp_path / "parcial.sqlite3")
    con.execute(SCHEMA[1])
    con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual) "
                "VALUES('2026-11-10','gemini','m',9,7)")
    con.commit()
    entry = quota.ledger_status("gemini", cfg(), con=con, now=BEFORE_MIDNIGHT)
    con.close()
    assert entry["source"] == "local" and entry["used_tokens_today"] == 7 and entry["state"] == "ok"


def test_abre_so_leitura_e_nao_escreve(tmp_path, monkeypatch, home):
    put_key(home, "gemini")
    path = tmp_path / "state" / "runtime.sqlite3"
    path.parent.mkdir()
    con = sqlite3.connect(path)
    for sql in SCHEMA:
        con.execute(sql)
    con.commit()
    con.close()
    before = path.read_bytes()
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(path.parent))
    ro = quota.open_readonly()
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO cooldown VALUES('x',1)")
    ro.close()
    entry = quota.ledger_status("gemini", cfg(), now=BEFORE_MIDNIGHT)
    assert entry["source"] == "local"
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["runtime.sqlite3"]


# ----------------------------------------------------------------------------- lista

def test_http_statuses_so_http_na_ordem_da_config(db, home):
    put_key(home, "gemini")
    config = {"order": ["groq", "gemini", "claude_code"], "backends": {}}
    loaded = {
        "claude_code": backends.make_backend("claude_code", {"kind": "cli", "enabled": True}),
        "gemini": backends.make_backend("gemini", cfg()),
        "groq": backends.make_backend("groq", cfg()),
        "fcc": backends.make_backend("fcc", cfg()),
    }
    got = quota.http_statuses(config, loaded, con=db, now=BEFORE_MIDNIGHT)
    assert [e["id"] for e in got] == ["groq", "gemini", "fcc"]
    assert [e["state"] for e in got] == ["no_key", "ok", "ok"]


def test_http_statuses_paid_liga_os_pagos(db, home):
    put_key(home, "anthropic")
    config = {"order": ["anthropic"], "backends": {}}
    loaded = {"anthropic": backends.make_backend("anthropic", cfg(paid=True))}
    assert quota.http_statuses(config, loaded, con=db, now=BEFORE_MIDNIGHT)[0]["state"] == "paid_off"
    assert quota.http_statuses(config, loaded, paid=True, con=db, now=BEFORE_MIDNIGHT)[0]["state"] == "ok"


def test_ledger_status_recusa_cli(db):
    with pytest.raises(ValueError):
        quota.ledger_status("claude_code", {"kind": "cli", "enabled": True}, con=db, now=BEFORE_MIDNIGHT)


def test_nenhuma_chave_vaza_na_saida(db, home):
    put_key(home, "gemini")
    secret = keys.read_key("gemini", None)
    assert secret
    assert secret not in repr(quota.ledger_status("gemini", cfg(), con=db, now=BEFORE_MIDNIGHT))


# ----------------------------------------------------------------------------- status_all

def _config(order):
    return {"order": order, "backends": {}}


def _pack(**kinds):
    """{id: Backend}; os CLI ganham um executável falso (achado)."""
    from cockpit import cli_backends
    out = {bid: backends.make_backend(bid, c) for bid, c in kinds.items()}
    for backend in out.values():
        if isinstance(backend, cli_backends.CliBackend):
            backend.executable = lambda: ["fake"]
    return out


def _readers(monkeypatch, claude=None, codex=None):
    claude = claude or (lambda now: {"id": "claude_code", "state": "ok", "source": "medido", "read_at": now,
                                      "windows": [{"name": "5h", "used_pct": 12.0, "resets_at": now + 60}]})
    codex = codex or (lambda now: {"id": "codex", "state": "ok", "source": "medido", "read_at": now,
                                    "windows": [{"name": "5h", "used_pct": 0.0, "resets_at": now + 60}]})
    monkeypatch.setitem(quota._SUBSCRIPTION, "claude_code", claude)
    monkeypatch.setitem(quota._SUBSCRIPTION, "codex", codex)


def _all_cfgs():
    return dict(
        codex={"kind": "cli", "enabled": True}, gemini=cfg(), claude_code_fcc={"kind": "cli", "enabled": True},
        claude_code={"kind": "cli", "enabled": True}, fcc=cfg(), anthropic=cfg(paid=True))


def test_status_all_ordem_e_inclui_cli(db, home, monkeypatch):
    put_key(home, "gemini")
    _readers(monkeypatch)
    pack = _pack(**_all_cfgs())
    got = quota.status_all(_config(["gemini", "claude_code"]), pack, con=db, now=BEFORE_MIDNIGHT)
    assert [e["id"] for e in got] == ["gemini", "claude_code", "codex", "claude_code_fcc", "fcc", "anthropic"]
    by = {e["id"]: e for e in got}
    assert by["claude_code"]["source"] == "medido" and by["codex"]["windows"][0]["used_pct"] == 0.0
    assert by["claude_code_fcc"]["source"] == "desconhecido"
    assert by["claude_code_fcc"]["note"] == "proxy FCC sem contador de cota"
    assert "used_pct" not in by["claude_code_fcc"]


def test_status_all_precedencia_cli(db, monkeypatch):
    _readers(monkeypatch)
    pack = _pack(**_all_cfgs())
    until = BEFORE_MIDNIGHT + 600
    for row in ("claude", "codex", "claude_fcc"):  # cooldown_id de cada CLI
        db.execute("INSERT INTO cooldown VALUES(?,?)", (row, until))
    db.commit()
    got = {e["id"]: e for e in quota.status_all(_config([]), pack, con=db, now=BEFORE_MIDNIGHT)}
    for bid in ("claude_code", "codex", "claude_code_fcc"):
        assert got[bid]["state"] == "cooldown" and got[bid]["cooldown_until"] == until
        assert got[bid]["note"].startswith("volta ")
        assert quota.fmt_local(until, BEFORE_MIDNIGHT) in got[bid]["note"]
    assert got["codex"]["windows"]  # a leitura continua por baixo
    # no_key (executável sumiu) > cooldown
    pack["codex"].executable = lambda: None
    pack["codex"].missing_reason = lambda: "codex não encontrado"
    got = {e["id"]: e for e in quota.status_all(_config([]), pack, con=db, now=BEFORE_MIDNIGHT)}
    assert got["codex"]["state"] == "no_key" and got["codex"]["note"] == "codex não encontrado"
    assert "windows" not in got["codex"]
    # off > no_key
    pack["codex"].cfg["enabled"] = False
    got = {e["id"]: e for e in quota.status_all(_config([]), pack, con=db, now=BEFORE_MIDNIGHT)}
    assert got["codex"]["state"] == "off"


def test_status_all_cooldown_do_proprio_leitor_e_mantido(monkeypatch):
    _readers(monkeypatch, claude=lambda now: {"id": "claude_code", "state": "cooldown", "source": "medido",
                                              "read_at": now, "windows": []})
    pack = _pack(claude_code={"kind": "cli", "enabled": True})
    con = sqlite3.connect(":memory:")
    got = quota.status_all(_config([]), pack, con=con, now=BEFORE_MIDNIGHT)
    con.close()
    assert got[0]["state"] == "cooldown"


def test_status_all_leitor_que_estoura_nao_derruba(db, home, monkeypatch):
    put_key(home, "gemini")

    def boom(now):
        raise RuntimeError("segredo-no-texto")
    _readers(monkeypatch, claude=boom)
    got = {e["id"]: e for e in quota.status_all(_config([]), _pack(**_all_cfgs()), con=db, now=BEFORE_MIDNIGHT)}
    assert got["claude_code"]["source"] == "desconhecido"
    assert got["claude_code"]["note"] == "leitura falhou (RuntimeError)"
    assert "segredo" not in repr(got["claude_code"])
    assert got["codex"]["source"] == "medido" and got["gemini"]["source"] == "local"


def test_status_all_off_nao_chama_o_leitor(db, monkeypatch):
    calls = []
    _readers(monkeypatch, codex=lambda now: calls.append(1))
    pack = _pack(codex={"kind": "cli", "enabled": False})
    assert quota.status_all(_config([]), pack, con=db, now=BEFORE_MIDNIGHT)[0]["state"] == "off"
    assert calls == []


def test_format_used_e_tabela():
    assert quota.format_used({"source": "medido", "windows": [
        {"name": "5h", "used_pct": 0.0}, {"name": "7d", "used_pct": 75.0}]}) == "5h 0% \u00b7 7d 75%"
    assert quota.format_used({"source": "local", "used_tokens_today": 9811, "limit_tokens_today": 200000,
                              "used_requests_today": 9, "limit_requests_today": 20,
                              "used_pct": 45.0}) == "9.811/200.000 tok \u00b7 9/20 ped (45%)"
    assert quota.format_used({"source": "local", "used_tokens_today": 154, "used_requests_today": 3,
                              "limit_tokens_today": None,
                              "limit_requests_today": None}) == "154 tok \u00b7 3 ped \u00b7 sem teto"
    assert quota.format_used({"source": "desconhecido"}) == "desconhecido"
    hhmm = time.strftime("%H:%M", time.localtime(BEFORE_MIDNIGHT))
    assert quota.format_used({"source": "desconhecido", "windows": [],
                              "read_at": BEFORE_MIDNIGHT}) == f"desconhecido (\u00faltima leitura {hhmm})"
    assert quota.format_used({"source": "desconhecido", "read_at": BEFORE_MIDNIGHT}) == "desconhecido"
    table = quota.format_table([{"id": "a", "state": "ok", "source": "desconhecido"},
                                {"id": "bbbb", "state": "off", "source": "desconhecido", "note": "x"}])
    lines = table.split("\n")
    assert lines[0].split() == ["backend", "estado", "usado", "renova", "obs"]
    assert lines[0].index("estado") == lines[2].index("ok") == lines[3].index("off")
