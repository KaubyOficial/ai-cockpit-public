import json
import logging

import pytest

from cockpit import keys, logsetup, paths

FAKE = "sk-test-XYZ123SECRET"
FAKE_ENV = "sk-env-ABC987SECRET"


def put_key(home, name, content):
    folder = home / ".secrets"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def test_default_path_is_secrets_dir(home):
    put_key(home, "gemini.key", FAKE + "\n")
    assert keys.read_key("gemini") == FAKE
    assert keys.key_status("gemini") == {"configured": True, "source": "file"}


def test_explicit_key_file_with_tilde(home):
    put_key(home, "outro.key", FAKE)
    assert keys.read_key("groq", "~/.secrets/outro.key") == FAKE


def test_file_wins_over_env(home, monkeypatch):
    put_key(home, "groq.key", FAKE)
    monkeypatch.setenv("GROQ_API_KEY", FAKE_ENV)
    assert keys.read_key("groq") == FAKE
    assert keys.key_status("groq")["source"] == "file"


def test_missing_file_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "  " + FAKE_ENV + " \n")
    assert keys.read_key("groq") == FAKE_ENV
    assert keys.key_status("groq") == {"configured": True, "source": "env"}


def test_empty_file_falls_back_to_env(home, monkeypatch):
    put_key(home, "groq.key", "  \n")
    monkeypatch.setenv("GROQ_API_KEY", FAKE_ENV)
    assert keys.read_key("groq") == FAKE_ENV


@pytest.mark.parametrize("backend, env", [
    ("api", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"),
    ("openrouter", "OPENROUTER_API_KEY"), ("nvidia", "NVIDIA_API_KEY"),
])
def test_env_names(backend, env, monkeypatch):
    assert keys.env_var_name(backend) == env
    monkeypatch.setenv(env, FAKE_ENV)
    assert keys.read_key(backend) == FAKE_ENV


def test_nothing_configured_is_not_an_error():
    assert keys.read_key("gemini") is None
    assert keys.key_status("gemini") == {"configured": False, "source": None}


def test_unreadable_path_is_not_configured(home):
    (home / ".secrets" / "gemini.key").mkdir(parents=True)  # pasta no lugar do arquivo
    assert keys.key_status("gemini") == {"configured": False, "source": None}


def test_internal_space_is_invalid(home):
    put_key(home, "groq.key", "sk-abc def-123456")
    assert keys.read_key("groq") is None
    assert keys.key_status("groq")["configured"] is False


def test_invalid_file_falls_to_env(home, monkeypatch):
    put_key(home, "groq.key", "sk-abc def-123456")
    monkeypatch.setenv("GROQ_API_KEY", FAKE_ENV)
    assert keys.key_status("groq") == {"configured": True, "source": "env"}


def test_internal_space_in_env_is_invalid(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "sk-abc def-123456")
    assert keys.key_status("groq")["configured"] is False


def test_bom_removed(home):
    put_key(home, "gemini.key", b"\xef\xbb\xbf" + FAKE.encode() + b"\r\n")
    assert keys.read_key("gemini") == FAKE


def test_non_utf8_file_is_not_configured(home):
    put_key(home, "gemini.key", b"\xff\xfe\x00\x80bad")
    assert keys.key_status("gemini")["configured"] is False


def test_describe_key_uses_config_key_file(home):
    put_key(home, "custom.key", FAKE)
    status = keys.describe_key("gemini", {"key_file": "~/.secrets/custom.key"})
    assert status == {"configured": True, "source": "file"}
    assert set(status) == {"configured", "source"}


def test_status_never_contains_key(home):
    put_key(home, "gemini.key", FAKE)
    assert FAKE not in json.dumps(keys.key_status("gemini"))
    assert FAKE not in json.dumps(keys.describe_key("gemini", {}))


def test_key_never_reaches_log_or_responses(home):
    """Lê a chave, pede status, loga de tudo; a chave não pode aparecer em lugar nenhum."""
    put_key(home, "gemini.key", FAKE + "\n")
    responses = []
    key = keys.read_key("gemini")
    assert key == FAKE  # única função que devolve a chave
    responses.append(keys.key_status("gemini"))
    responses.append(keys.describe_key("gemini", {"key_file": "~/.secrets/gemini.key"}))
    responses.append(keys.key_status("naoexiste"))

    logger = logsetup.setup_logging()
    logger.info("chamando provedor com %s", key)
    logger.info("chave literal %s e dict %r", key, {"k": key})
    logger.warning("header Authorization: Bearer " + key)
    try:
        raise RuntimeError("falhou com a chave " + key)
    except RuntimeError:
        logger.exception("erro ao chamar")
    logging.getLogger("cockpit.sub").info("filho: %s", key)
    logsetup.shutdown_logging()

    log_text = logsetup.log_path().read_bytes().decode("utf-8")
    assert "chamando provedor" in log_text and "erro ao chamar" in log_text
    assert FAKE not in log_text
    assert "XYZ123SECRET" not in log_text
    assert FAKE not in json.dumps(responses)


def test_register_secret_masks_in_log():
    other = "token-not-read-by-reader-99"
    keys.register_secret(other)
    logger = logsetup.setup_logging()
    logger.info("valor %s", other)
    logsetup.shutdown_logging()
    text = logsetup.log_path().read_bytes().decode("utf-8")
    assert other not in text and "***" in text


def test_mask_secrets_ignores_short_values():
    keys.register_secret("abc")
    assert keys.mask_secrets("abc def") == "abc def"


def test_paths_do_not_leak_key_in_errors(monkeypatch):
    # erro de pasta do pacote compartilhado não envolve chave nenhuma
    with pytest.raises(paths.AiFallbackNotFound) as err:
        paths.find_ai_fallback(start="/")
    assert "packages" in str(err.value)
