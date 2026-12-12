import io

import pytest

from cockpit import backends, chats
from cockpit import config as cfgmod
from cockpit.__main__ import main
from cockpit.backends import Unavailable


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, c in cfgmod.load_config()["backends"].items():
        if "key_file" not in c:
            continue  # backend de CLI: login de assinatura, sem arquivo de chave
        (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())


class Fake(backends.Backend):
    def __init__(self, backend_id, cfg_):
        super().__init__(backend_id, cfg_)
        self.script = None
        self.calls = []

    def send(self, chat, text, system=None):
        self.calls.append(backends.history_of(chat, text))
        if isinstance(self.script, BaseException):
            raise self.script
        answer = self.script if self.script is not None else f"resposta {len(self.calls)} de {self.id}"
        yield {"type": "delta", "text": answer}
        yield {"type": "done", "text": answer, "model": f"m-{self.id}",
               "usage": {"input_tokens": 3, "output_tokens": 1}, "backend": self.id}


@pytest.fixture
def fakes(monkeypatch, all_keys):
    table = {bid: Fake(bid, c) for bid, c in cfgmod.load_config()["backends"].items()}
    monkeypatch.setattr(backends, "load_backends", lambda config: table)
    return table


def chat_id_of(out):
    lines = [ln for ln in out.splitlines() if ln.startswith("chat: ")]
    assert len(lines) == 1, out
    return lines[0][6:]


def test_chat_new_prints_answer_and_chat_id(fakes, capsys):
    assert main(["chat", "--backend", "gemini", "oi"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "resposta 1 de gemini"
    cid = chat_id_of(out)
    chat = chats.load(cid)
    assert (chat["backend"], chat["paid"]) == ("gemini", False)
    assert [m["content"] for m in chat["messages"]] == ["oi", "resposta 1 de gemini"]


def test_chat_continues_with_history(fakes, capsys):
    main(["chat", "--backend", "gemini", "um"])
    cid = chat_id_of(capsys.readouterr().out)
    assert main(["chat", "--chat", cid, "dois"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "resposta 2 de gemini" and chat_id_of(out) == cid
    assert [m["content"] for m in fakes["gemini"].calls[1]] == ["um", "resposta 1 de gemini", "dois"]
    assert len(chats.load(cid)["messages"]) == 4


def test_chat_pago_flag_and_updating_an_existing_chat(fakes, capsys):
    main(["chat", "--backend", "gemini", "--pago", "oi"])
    cid = chat_id_of(capsys.readouterr().out)
    assert chats.load(cid)["paid"] is True
    main(["chat", "--backend", "gemini", "oi"])
    cid2 = chat_id_of(capsys.readouterr().out)
    assert chats.load(cid2)["paid"] is False
    assert main(["chat", "--chat", cid2, "--backend", "groq", "--pago", "troca"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "resposta 1 de groq"
    chat = chats.load(cid2)
    assert (chat["backend"], chat["paid"], chat["model"]) == ("groq", True, fakes["groq"].model)


def test_chat_switch_banner_on_stdout(fakes, capsys):
    fakes["gemini"].script = Unavailable("quota")
    assert main(["chat", "--backend", "gemini", "oi"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "[trocou de gemini para nvidia: quota]"
    assert out.splitlines()[1] == "resposta 1 de nvidia"


def test_chat_error_goes_to_stderr_with_exit_1_and_chat_id(fakes, capsys):
    for fake in fakes.values():
        fake.script = Unavailable("quota")
    assert main(["chat", "--backend", "gemini", "oi"]) == 1
    captured = capsys.readouterr()
    assert "erro: todas as rotas indisponíveis" in captured.err
    assert "erro:" not in captured.out and chat_id_of(captured.out)


def test_chat_config_error_in_backend_does_not_switch(fakes, capsys):
    fakes["gemini"].script = RuntimeError("modelo inexistente")
    assert main(["chat", "--backend", "gemini", "oi"]) == 1
    assert "erro: gemini: modelo inexistente" in capsys.readouterr().err
    assert fakes["nvidia"].calls == []


def test_chat_usage_errors(fakes, capsys):
    assert main(["chat", "oi"]) == 2
    assert "falta --backend" in capsys.readouterr().err
    assert main(["chat", "--backend", "nada", "oi"]) == 2
    assert "backend desconhecido: nada" in capsys.readouterr().err
    assert main(["chat", "--chat", "nao-existe", "oi"]) == 2
    assert "não existe" in capsys.readouterr().err
    assert main(["chat", "--chat", "a b", "oi"]) == 2
    assert not list(chats.list_chats())


def test_chat_empty_message_is_error(fakes, capsys):
    assert main(["chat", "--backend", "gemini", ""]) == 1
    assert "mensagem vazia" in capsys.readouterr().err


def test_chat_interactive_until_sair(fakes, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("primeira\n\nsegunda\n/sair\nnunca\n"))
    assert main(["chat", "--backend", "gemini"]) == 0
    out = capsys.readouterr().out
    cid = chat_id_of(out)
    assert "resposta 1 de gemini" in out and "resposta 2 de gemini" in out
    assert [m["content"] for m in chats.load(cid)["messages"] if m["role"] == "user"] == [
        "primeira", "segunda"]


def test_chat_interactive_ends_on_eof(fakes, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("so uma"))
    assert main(["chat", "--backend", "gemini"]) == 0
    assert "resposta 1 de gemini" in capsys.readouterr().out


def test_chat_unicode_message_roundtrip(fakes, capsys):
    main(["chat", "--backend", "gemini", "olá, ação — ü"])
    cid = chat_id_of(capsys.readouterr().out)
    assert chats.load(cid)["messages"][0]["content"] == "olá, ação — ü"


def test_doctor_still_works(capsys, all_keys):
    assert main(["doctor"]) == 0
    assert '"gemini"' in capsys.readouterr().out
