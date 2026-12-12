import json

import pytest

from cockpit import config


def write(folder, name, data):
    text = data if isinstance(data, str) else json.dumps(data)
    (folder / name).write_bytes(text.encode("utf-8"))


@pytest.fixture
def cfg_dir(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    write(folder, "backends.json", {
        "order": ["a", "b", "c"],
        "backends": {
            "a": {"enabled": True, "paid": False, "kind": "http", "model": "m-a", "daily_requests": 20},
            "b": {"enabled": True, "paid": True, "kind": "http", "model": "m-b"},
            "c": {"enabled": False, "paid": False, "kind": "http", "model": "m-c"},
        },
    })
    return folder


def test_default_alone(cfg_dir):
    cfg = config.load_config(cfg_dir)
    assert cfg["order"] == ["a", "b", "c"]
    assert cfg["backends"]["a"]["daily_requests"] == 20


def test_local_overrides_field_without_losing_others(cfg_dir):
    write(cfg_dir, "local.json", {"backends": {"a": {"daily_requests": 5, "enabled": False}}})
    a = config.load_config(cfg_dir)["backends"]["a"]
    assert a["daily_requests"] == 5 and a["enabled"] is False
    assert a["model"] == "m-a" and a["kind"] == "http" and a["paid"] is False


def test_local_does_not_touch_other_backends(cfg_dir):
    write(cfg_dir, "local.json", {"backends": {"a": {"model": "novo"}}})
    cfg = config.load_config(cfg_dir)
    assert cfg["backends"]["b"] == {"enabled": True, "paid": True, "kind": "http", "model": "m-b"}


def test_local_order_replaces_whole_order(cfg_dir):
    write(cfg_dir, "local.json", {"order": ["c", "a"]})
    assert config.load_config(cfg_dir)["order"] == ["c", "a"]


def test_local_can_add_backend(cfg_dir):
    write(cfg_dir, "local.json", {
        "order": ["a", "z"],
        "backends": {"z": {"enabled": True, "paid": False, "kind": "http", "model": "mz"}},
    })
    cfg = config.load_config(cfg_dir)
    assert cfg["backends"]["z"]["model"] == "mz" and cfg["order"] == ["a", "z"]


def test_missing_local_is_only_default(cfg_dir):
    assert not (cfg_dir / "local.json").exists()
    assert config.load_config(cfg_dir)["backends"]["c"]["enabled"] is False


def test_merge_does_not_mutate_inputs(cfg_dir):
    default = json.loads((cfg_dir / "backends.json").read_text(encoding="utf-8"))
    snapshot = json.dumps(default, sort_keys=True)
    config.merge_config(default, {"backends": {"a": {"model": "x"}}, "order": ["a"]})
    assert json.dumps(default, sort_keys=True) == snapshot


def test_invalid_local_json_names_the_file(cfg_dir):
    write(cfg_dir, "local.json", "{ nao e json")
    with pytest.raises(config.ConfigError) as err:
        config.load_config(cfg_dir)
    assert "local.json" in str(err.value) and "JSON inválido" in str(err.value)


def test_invalid_default_json_names_the_file(cfg_dir):
    write(cfg_dir, "backends.json", "[1, 2")
    with pytest.raises(config.ConfigError) as err:
        config.load_config(cfg_dir)
    assert "backends.json" in str(err.value)


def test_missing_default_names_the_file(tmp_path):
    with pytest.raises(config.ConfigError) as err:
        config.load_config(tmp_path)
    assert "backends.json" in str(err.value)


def test_utf8_bom_accepted(cfg_dir):
    (cfg_dir / "local.json").write_bytes(b"\xef\xbb\xbf" + json.dumps({"order": ["a"]}).encode())
    assert config.load_config(cfg_dir)["order"] == ["a"]


@pytest.mark.parametrize("local, fragment", [
    ({"order": "a"}, "'order'"),
    ({"backends": {"a": {"enabled": "sim"}}}, "'enabled'"),
    ({"backends": {"a": {"daily_tokens": "muito"}}}, "'daily_tokens'"),
    ({"backends": {"a": {"kind": "ftp"}}}, "'kind'"),
    ({"backends": {"a": "x"}}, "backend 'a'"),
    ({"order": ["a", "fantasma"]}, "fantasma"),
])
def test_invalid_shape_names_file_and_field(cfg_dir, local, fragment):
    write(cfg_dir, "local.json", local)
    with pytest.raises(config.ConfigError) as err:
        config.load_config(cfg_dir)
    assert "local.json" in str(err.value) and fragment in str(err.value)


def test_shipped_default_is_valid_and_has_six_http_backends_and_two_cli():
    cfg = config.load_config()
    assert cfg["order"] == ["gemini", "nvidia", "groq", "openrouter", "anthropic", "api"]
    # claude_code (2.1) e codex (2.2) são de CLI e ficam FORA da `order`: só entram se o chat os escolhe;
    # claude_code_fcc e fcc (2.3, modelos grátis via FCC) também
    assert set(cfg["backends"]) == set(cfg["order"]) | {"claude_code", "codex", "claude_code_fcc", "fcc"}
    for cli in ("claude_code", "codex"):
        assert cfg["backends"][cli]["kind"] == "cli"
        assert cfg["backends"][cli]["paid"] is False
    http = {i: b for i, b in cfg["backends"].items()
            if i not in ("claude_code", "codex", "claude_code_fcc")}
    assert all(b["kind"] == "http" for b in http.values())
    assert {i for i, b in cfg["backends"].items() if b["paid"]} == {"anthropic", "api"}
    assert cfg["backends"]["groq"]["max_request_tokens"] == 8000
    for bid, backend in http.items():
        assert "Users" not in backend.get("key_file", "")
        if bid != "fcc":  # o chat do FCC é um proxy local: sem chave
            assert backend["key_file"].startswith("~/")


def test_max_open_chats_defaults_to_5_and_local_overrides(cfg_dir):
    assert config.load_config(cfg_dir)["max_open_chats"] == 5
    write(cfg_dir, "local.json", {"max_open_chats": 3})
    assert config.load_config(cfg_dir)["max_open_chats"] == 3
    write(cfg_dir, "local.json", {"max_open_chats": 20})
    assert config.load_config(cfg_dir)["max_open_chats"] == 20
    assert config.merge_config({"order": [], "backends": {}}, {"max_open_chats": 2})["max_open_chats"] == 2


@pytest.mark.parametrize("value", [0, 21, -1, True, "5", 2.5, None])
def test_max_open_chats_invalid_names_file_and_field(cfg_dir, value):
    write(cfg_dir, "local.json", {"max_open_chats": value})
    with pytest.raises(config.ConfigError) as err:
        config.load_config(cfg_dir)
    assert "local.json" in str(err.value) and "'max_open_chats'" in str(err.value)
