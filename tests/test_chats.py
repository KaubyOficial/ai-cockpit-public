import json
import os
import threading
import time

import pytest

from cockpit import chats, paths


def mk(**kw):
    return chats.new_chat("gemini", "gemini-2.5-flash", **kw)


def add(chat_id, role="user", content="oi"):
    return chats.append_message(chat_id, role, content, backend="gemini",
                                model="gemini-2.5-flash")


def leftovers():
    return [p.name for p in paths.chats_dir().iterdir() if p.suffix != ".json"]


def test_new_chat_defaults_and_file():
    chat = mk()
    assert chats.ID_RE.fullmatch(chat["id"])
    assert chat["mode"] == "read" and chat["paid"] is False
    assert chat["pane"] is None and chat["project_dir"] is None
    assert chat["cli_session"] == {} and chat["messages"] == [] and chat["events"] == []
    assert chat["title"] is None and chat["created"] and chat["updated"]
    on_disk = json.loads((paths.chats_dir() / (chat["id"] + ".json")).read_bytes())
    assert on_disk == chat
    for key in ("id", "pane", "created", "backend", "model", "project_dir",
                "mode", "messages", "cli_session", "events"):
        assert key in on_disk


def test_new_chat_validation():
    with pytest.raises(ValueError):
        mk(mode="write")
    with pytest.raises(ValueError):
        mk(pane=4)
    with pytest.raises(ValueError):
        mk(pane=True)
    with pytest.raises(ValueError):
        mk(paid="sim")


@pytest.mark.parametrize("bad", ["../x", "a/b", "a\\b", "", "..", "x.json",
                                 "a b", "ok\n", None, 5, "x" * 81])
def test_malicious_ids_rejected(bad):
    for call in (chats.load, chats.delete,
                 lambda i: chats.rename(i, "t"),
                 lambda i: add(i),
                 lambda i: chats.set_fields(i, paid=True)):
        with pytest.raises(ValueError):
            call(bad)
    with pytest.raises(ValueError):
        chats.save({"id": bad})


def test_missing_id_raises_not_found():
    for call in (chats.load, chats.delete, lambda i: chats.rename(i, "t"),
                 add, lambda i: chats.add_event(i, "error", from_="a", to=None, reason="r"),
                 lambda i: chats.set_fields(i, paid=True)):
        with pytest.raises(chats.ChatNotFound):
            call("nao-existe")


def test_append_two_messages_keep_order_after_reopen():
    chat = mk()
    add(chat["id"], "user", "primeira")
    chats.append_message(chat["id"], "assistant", "segunda", backend="groq",
                         model="m", tokens={"input": 3, "output": 4})
    again = chats.load(chat["id"])
    assert [m["content"] for m in again["messages"]] == ["primeira", "segunda"]
    assert again["messages"][1]["tokens"] == {"input": 3, "output": 4}
    assert again["messages"][0]["tokens"] is None
    assert again["messages"][1]["backend"] == "groq"
    assert set(again["messages"][0]) == {"role", "content", "backend", "model",
                                         "ts", "tokens"}
    assert chats.history(again) == [
        {"role": "user", "content": "primeira"},
        {"role": "assistant", "content": "segunda"},
    ]


def test_append_validation():
    chat = mk()
    with pytest.raises(ValueError):
        chats.append_message(chat["id"], "bot", "x", backend="a", model="b")
    with pytest.raises(ValueError):
        chats.append_message(chat["id"], "user", 5, backend="a", model="b")
    with pytest.raises(ValueError):
        chats.append_message(chat["id"], "user", "x", backend="a", model="b",
                             tokens={"input": 1})
    assert chats.load(chat["id"])["messages"] == []


def test_accents_roundtrip_and_stored_unescaped():
    chat = mk()
    text = "Straße, ação, Köln, ä ç ß — „Zitat“"
    add(chat["id"], "user", text)
    assert chats.load(chat["id"])["messages"][0]["content"] == text
    raw = (paths.chats_dir() / (chat["id"] + ".json")).read_bytes().decode("utf-8")
    assert text in raw  # ensure_ascii=False


def test_ten_threads_append_none_lost():
    chat = mk()
    errors = []

    def worker(n):
        try:
            add(chat["id"], "user", f"msg {n}")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    got = sorted(m["content"] for m in chats.load(chat["id"])["messages"])
    assert got == sorted(f"msg {n}" for n in range(10))
    assert leftovers() == []


def test_threads_readers_and_writers_together():
    chat = mk()
    errors = []

    def writer():
        try:
            for _ in range(5):
                add(chat["id"])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        try:
            for _ in range(10):
                chats.load(chat["id"])
                chats.list_chats()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=f) for f in (writer, writer, reader, reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(chats.load(chat["id"])["messages"]) == 10


def test_replace_interrupted_keeps_old_file_and_no_tmp(monkeypatch):
    chat = mk()
    add(chat["id"], "user", "antigo")
    path = paths.chats_dir() / (chat["id"] + ".json")
    before = path.read_bytes()

    def boom(src, dst):
        raise OSError("disco cheio simulado")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            add(chat["id"], "user", "novo")
    assert path.read_bytes() == before
    assert json.loads(before.decode("utf-8"))["messages"][0]["content"] == "antigo"
    assert leftovers() == []
    assert [m["content"] for m in chats.load(chat["id"])["messages"]] == ["antigo"]


def test_write_interrupted_midway_keeps_old_file_and_no_tmp(monkeypatch):
    chat = mk()
    path = paths.chats_dir() / (chat["id"] + ".json")
    before = path.read_bytes()

    def boom(fd):
        raise OSError("falha no fsync simulada")

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", boom)
        with pytest.raises(OSError):
            chats.rename(chat["id"], "Outro")
    assert path.read_bytes() == before
    assert leftovers() == []


def test_interrupted_first_write_leaves_nothing(monkeypatch):
    monkeypatch.setattr(os, "replace", lambda s, d: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(OSError):
        mk()
    assert list(paths.chats_dir().iterdir()) == []


def test_replace_retries_on_permission_error(monkeypatch):
    chat = mk()
    real = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("em uso")
        return real(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, "replace", flaky)
        chats.rename(chat["id"], "Depois da espera")
    assert calls["n"] == 3
    assert chats.load(chat["id"])["title"] == "Depois da espera"
    assert leftovers() == []


def test_list_skips_corrupt_and_foreign_files(caplog):
    a = mk()
    b = mk()
    (paths.chats_dir() / "quebrado.json").write_bytes(b'{"id": "quebrado", ')
    (paths.chats_dir() / "lixo.json").write_bytes(b"\xff\xfe\x00")
    (paths.chats_dir() / "lista.json").write_bytes(b"[1, 2]")
    (paths.chats_dir() / "nome com espaco.json").write_bytes(b"{}")
    (paths.chats_dir() / "outro-id.json").write_bytes(
        json.dumps({"id": "diferente", "messages": [], "events": []}).encode())
    listed = chats.list_chats()
    assert {s["id"] for s in listed} == {a["id"], b["id"]}
    with pytest.raises(chats.ChatCorrupt):
        chats.load("quebrado")
    with pytest.raises(chats.ChatCorrupt):
        chats.load("lixo")
    with pytest.raises(chats.ChatCorrupt):
        chats.load("lista")
    with pytest.raises(chats.ChatCorrupt):
        chats.load("outro-id")


def test_corrupt_warning_logged_without_content(tmp_path):
    from cockpit import logsetup
    logsetup.setup_logging()
    mk()
    (paths.chats_dir() / "quebrado.json").write_bytes(b'{"id": "quebrado", ')
    chats.list_chats()
    text = logsetup.log_path().read_text(encoding="utf-8")
    assert "quebrado" in text and "WARNING" in text


def test_log_has_no_message_content():
    from cockpit import logsetup
    logsetup.setup_logging()
    chat = mk()
    add(chat["id"], "user", "SEGREDO-NO-CONTEUDO")
    text = logsetup.log_path().read_text(encoding="utf-8")
    assert chat["id"] in text
    assert "SEGREDO-NO-CONTEUDO" not in text


def test_list_empty_when_no_folder():
    assert chats.list_chats() == []


def test_list_sorted_most_recent_first_and_summary_shape():
    first = mk(pane=1)
    time.sleep(0.01)
    second = mk(pane=2)
    time.sleep(0.01)
    add(first["id"], "user", "mexi no primeiro")
    listed = chats.list_chats()
    assert [s["id"] for s in listed] == [first["id"], second["id"]]
    assert set(listed[0]) == {"id", "title", "backend", "updated", "pane",
                              "n_messages"}
    assert listed[0]["n_messages"] == 1 and listed[0]["pane"] == 1
    assert listed[0]["backend"] == "gemini"


def test_title_default_derived_and_rename():
    chat = mk()
    assert chats.list_chats()[0]["title"] == "Novo chat"
    add(chat["id"], "assistant", "ola")
    assert chats.list_chats()[0]["title"] == "Novo chat"
    add(chat["id"], "user", "  Como   funciona\no fallback?  ")
    assert chats.list_chats()[0]["title"] == "Como funciona o fallback?"
    chats.append_message(chat["id"], "user", "x" * 300, backend="a", model="b")
    renamed = chats.rename(chat["id"], "  Meu   título ä  ")
    assert renamed["title"] == "Meu título ä"
    assert chats.list_chats()[0]["title"] == "Meu título ä"
    assert chats.load(chat["id"])["title"] == "Meu título ä"
    with pytest.raises(ValueError):
        chats.rename(chat["id"], "   ")
    with pytest.raises(ValueError):
        chats.rename(chat["id"], "t" * 201)


def test_derived_title_truncates():
    chat = mk()
    add(chat["id"], "user", "y" * 300)
    title = chats.list_chats()[0]["title"]
    assert len(title) == chats.DERIVED_TITLE_MAX and title.endswith("…")


def test_delete_removes_file_and_second_delete_not_found():
    chat = mk()
    chats.delete(chat["id"])
    assert not (paths.chats_dir() / (chat["id"] + ".json")).exists()
    assert chats.list_chats() == []
    with pytest.raises(chats.ChatNotFound):
        chats.delete(chat["id"])
    with pytest.raises(chats.ChatNotFound):
        chats.load(chat["id"])


def test_add_event():
    chat = mk()
    updated = chats.add_event(chat["id"], "fallback", from_="gemini", to="groq",
                              reason="429")
    ev = chats.load(chat["id"])["events"][0]
    assert updated["events"] == [ev]
    assert set(ev) == {"ts", "type", "from", "to", "reason"}
    assert (ev["type"], ev["from"], ev["to"], ev["reason"]) == (
        "fallback", "gemini", "groq", "429")
    chats.add_event(chat["id"], "error", from_="groq", to=None, reason="fim")
    with pytest.raises(ValueError):
        chats.add_event(chat["id"], "info", from_="a", to="b", reason="r")
    assert len(chats.load(chat["id"])["events"]) == 2


def test_set_fields_allowed_and_rejected():
    chat = mk()
    out = chats.set_fields(chat["id"], backend="groq", model="llama", paid=True,
                           mode="edit", pane=3, project_dir="C:/proj",
                           title="T", cli_session={"claude": "abc"})
    again = chats.load(chat["id"])
    assert again == out
    assert (again["backend"], again["model"], again["paid"], again["mode"],
            again["pane"], again["project_dir"], again["title"],
            again["cli_session"]) == ("groq", "llama", True, "edit", 3,
                                      "C:/proj", "T", {"claude": "abc"})
    chats.set_fields(chat["id"], pane=None, project_dir=None)
    assert chats.load(chat["id"])["pane"] is None
    for bad in ({"messages": []}, {"id": "x"}, {"events": []}, {"created": "x"}):
        with pytest.raises(ValueError):
            chats.set_fields(chat["id"], **bad)
    for bad in ({"mode": "write"}, {"pane": 0}, {"pane": "1"}, {"paid": 1},
                {"backend": ""}, {"cli_session": {"gemini": "x"}},
                {"cli_session": "x"}, {"project_dir": 3}):
        with pytest.raises(ValueError):
            chats.set_fields(chat["id"], **bad)
    assert chats.load(chat["id"])["mode"] == "edit"


def test_save_roundtrip_updates_timestamp():
    chat = mk()
    old = chat["updated"]
    time.sleep(0.01)
    chat["mode"] = "edit"
    saved = chats.save(chat)
    assert saved["updated"] > old
    assert chats.load(chat["id"])["mode"] == "edit"


def test_no_key_in_file(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSECRET123456789")
    chat = mk()
    add(chat["id"])
    raw = (paths.chats_dir() / (chat["id"] + ".json")).read_text(encoding="utf-8")
    assert "AIzaSECRET123456789" not in raw


def test_ids_unique():
    ids = {mk()["id"] for _ in range(20)}
    assert len(ids) == 20
