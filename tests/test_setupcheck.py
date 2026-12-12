"""Story 6.1: `doctor --setup` (lista ✔/✘ com a ação) e `setup.ps1`.

Nada aqui toca a pasta real `packages\\ai_fallback`: usa pastas temporárias e cópias do repo.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cockpit import paths, setupcheck
from cockpit.__main__ import main
from cockpit.config import load_config

REPO = Path(__file__).resolve().parent.parent
SECRET = "sk-test-SEGREDO-123456789"


def make_package(root, with_chat_route=True, with_runtime=True):
    """<root>/packages/ai_fallback mínimo; devolve a pasta."""
    folder = root / "packages" / "ai_fallback"
    folder.mkdir(parents=True)
    if with_runtime:
        (folder / "runtime.py").write_bytes(b"def codex_exe():\n    return 'codex-do-pacote'\n")
    body = "def chat_route(provider, messages):\n    return None\n" if with_chat_route else "def chat():\n    pass\n"
    (folder / "chat.py").write_bytes(body.encode("utf-8"))
    return folder


def by_label(checks, prefix):
    found = [c for c in checks if c.label.startswith(prefix)]
    assert len(found) == 1, [c.label for c in checks]
    return found[0]


@pytest.fixture
def config():
    return load_config()


@pytest.fixture
def secrets_dir():
    folder = Path.home() / ".secrets"
    folder.mkdir()
    return folder


# ---------------------------------------------------------------- ai_fallback

def test_ai_fallback_missing_is_fail_with_action(tmp_path):
    check, folder = setupcheck.check_ai_fallback(tmp_path / "ai-cockpit")
    assert folder is None
    assert check.state == setupcheck.FAIL
    assert check.action == paths.AI_FALLBACK_ACTION
    assert "git checkout" in check.action and "pendrive" not in check.action


def test_ai_fallback_too_old_is_fail_and_says_to_regenerate_zip(tmp_path):
    make_package(tmp_path, with_chat_route=False)
    check, folder = setupcheck.check_ai_fallback(tmp_path / "ai-cockpit")
    assert folder is not None
    assert check.state == setupcheck.FAIL
    assert "chat_route" in check.detail and check.action == paths.AI_FALLBACK_ACTION


def test_ai_fallback_current_is_ok(tmp_path):
    make_package(tmp_path)
    check, folder = setupcheck.check_ai_fallback(tmp_path / "ai-cockpit")
    assert check.state == setupcheck.OK and folder.name == "ai_fallback"


def test_codex_uses_package_runtime_when_present(tmp_path):
    folder = make_package(tmp_path)
    found = {"codex-do-pacote": "x"}
    check = setupcheck.check_codex(folder, which=lambda name: found.get(name))
    assert check.state == setupcheck.OK and check.detail == "codex-do-pacote"


def test_codex_mirror_order_and_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_FALLBACK_CODEX_EXE", raising=False)
    store = tmp_path / "WindowsApps"
    for version in ("26.9.1.0", "26.10.0.0"):
        exe = store / f"OpenAI.Codex_{version}_x64__abc" / "app" / "resources" / "codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
    assert "26.10.0.0" in setupcheck._codex_exe_mirror(lambda n: None, store)
    assert setupcheck._codex_exe_mirror(lambda n: "C:/bin/codex.cmd", store) == "C:/bin/codex.cmd"
    assert setupcheck._codex_exe_mirror(lambda n: None, tmp_path / "nada") == "codex"
    monkeypatch.setattr(setupcheck, "WINDOWSAPPS", tmp_path / "nada")
    missing = setupcheck.check_codex(None, which=lambda name: None)
    assert missing.state == setupcheck.FAIL and "Codex" in missing.action


def test_edge_present_is_ok_missing_is_optional_not_fail():
    found = setupcheck.check_edge(lambda: "C:/Edge/msedge.exe")
    assert found.state == setupcheck.OK and "msedge.exe" in found.detail
    missing = setupcheck.check_edge(lambda: None)
    assert missing.state == setupcheck.OPTIONAL          # sem Edge o cockpit cai no navegador: não é ✘
    assert "navegador padrão" in missing.detail and "Edge" in missing.action


def test_run_checks_lists_the_edge_line(config, tmp_path, secrets_dir, monkeypatch):
    all_present(monkeypatch, tmp_path, secrets_dir)
    monkeypatch.setattr(setupcheck.janela, "find_edge", lambda: None)
    checks = setupcheck.run_checks(root=tmp_path / "pc" / "ai-cockpit", config=config,
                                   which=lambda n: "C:/bin/" + n, version=(3, 14, 3))
    assert by_label(checks, "Microsoft Edge").state == setupcheck.OPTIONAL
    assert "Microsoft Edge" in setupcheck.format_checklist(checks, config)


def test_python_and_claude(tmp_path):
    assert setupcheck.check_python((3, 14, 3)).state == setupcheck.OK
    bad = setupcheck.check_python((3, 12, 1))
    assert bad.state == setupcheck.FAIL and "3.14" in bad.action
    assert setupcheck.check_claude(lambda n: "C:/x/claude.exe").state == setupcheck.OK
    assert setupcheck.check_claude(lambda n: None).state == setupcheck.FAIL


# ---------------------------------------------------------------- chaves

def test_keys_present_by_file_and_env_never_show_value(config, secrets_dir, monkeypatch):
    (secrets_dir / "gemini.key").write_bytes(SECRET.encode())
    monkeypatch.setenv("GROQ_API_KEY", SECRET + "-env")
    checks = setupcheck.check_keys(config)
    gemini = by_label(checks, "Chave gemini.key")
    assert gemini.state == setupcheck.OK and "arquivo" in gemini.detail
    # groq.key não existe em disco: vale a variável, e o texto diz a origem
    groq = by_label(checks, "Chave groq.key")
    assert groq.state == setupcheck.OK and "GROQ_API_KEY" in groq.detail
    text = setupcheck.format_checklist(checks, config)
    assert SECRET not in text and SECRET[:6] not in text.replace("sk-test", "")


def test_missing_free_key_is_fail_paid_is_optional(config, secrets_dir):
    checks = setupcheck.check_keys(config)
    openrouter = by_label(checks, "Chave openrouter.key")
    assert openrouter.state == setupcheck.FAIL
    assert str(secrets_dir / "openrouter.key") in openrouter.action and "grave a chave" in openrouter.action
    assert "Drive" in openrouter.action
    for name in ("anthropic-fallback.key", "openai-fallback.key"):
        assert by_label(checks, f"Chave {name}").state == setupcheck.OPTIONAL
    # a chave do NVIDIA é compartilhada pelo backend e pelo claude_code_fcc: 1 linha só
    assert by_label(checks, "Chave nvidia.key").detail.count("claude_code_fcc") == 1


def test_key_list_and_disabled_backend(config, secrets_dir):
    required, optional = setupcheck.key_list(config)
    assert set(required) == {"gemini.key", "nvidia.key", "groq.key", "openrouter.key"}
    assert set(optional) == {"anthropic-fallback.key", "openai-fallback.key"}
    config["backends"]["openrouter"]["enabled"] = False
    assert "openrouter.key" in setupcheck.key_list(config)[1]
    assert by_label(setupcheck.check_keys(config), "Chave openrouter.key").state == setupcheck.OPTIONAL


# ---------------------------------------------------------------- FCC / memória

def test_fcc_missing_action_depends_on_uv(monkeypatch):
    monkeypatch.setattr(setupcheck.fcc, "executable", lambda: None)
    monkeypatch.setattr(setupcheck, "find_uv", lambda which=None: None)
    no_uv = setupcheck.check_fcc()
    assert no_uv.state == setupcheck.FAIL and "instale o uv" in no_uv.action
    assert setupcheck.FCC_VERSION in no_uv.action
    monkeypatch.setattr(setupcheck, "find_uv", lambda which=None: "C:/uv.exe")
    with_uv = setupcheck.check_fcc()
    assert with_uv.state == setupcheck.FAIL and "setup.ps1" in with_uv.action
    assert "uv tool install --python 3.14" in with_uv.action


def test_fcc_present_reports_version(monkeypatch):
    monkeypatch.setattr(setupcheck.fcc, "executable", lambda: ["C:/fcc-server.exe"])

    class Done:
        returncode, stdout = 0, "free-claude-code 6.19.3\n"

    check = setupcheck.check_fcc(run=lambda *a, **k: Done())
    assert check.state == setupcheck.OK and check.detail == "free-claude-code 6.19.3"


def test_memory_missing_then_present_and_hooks_info(config, tmp_path, monkeypatch):
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    config["memory"]["exe"] = str(local / "ai-memory.exe")
    server, hooks = setupcheck.check_memory(config)
    assert server.state == setupcheck.FAIL and "setup.ps1" in server.action
    assert hooks.state == setupcheck.INFO and "install-hooks --agent claude-code --apply --capture-mode allowlist" in hooks.action
    assert "install-hooks --agent codex --apply --capture-mode allowlist" in hooks.action
    config["memory"]["enabled"] = False
    assert setupcheck.check_memory(config)[0].state == setupcheck.OPTIONAL
    config["memory"]["enabled"] = True
    (local / "ai-memory" / "auth-tokens").mkdir(parents=True)
    (local / "ai-memory" / "auth-tokens" / "default").write_bytes(b"tok")
    (local / "ai-memory" / "config.toml").write_bytes(b"")
    (local / "ai-memory.exe").write_bytes(b"")
    monkeypatch.setattr(setupcheck, "_version_line", lambda argv, run=None: "ai-memory 3.4.4")
    claude = Path.home() / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_bytes(b'{"hooks": "ai-memory hook"}')
    server, hooks = setupcheck.check_memory(config)
    assert server.state == setupcheck.OK
    assert hooks.state == setupcheck.INFO and "Claude Code" in hooks.detail and not hooks.action


# ---------------------------------------------------------------- lista inteira / CLI

def all_present(monkeypatch, tmp_path, secrets_dir):
    make_package(tmp_path / "pc")
    monkeypatch.setattr(setupcheck.fcc, "executable", lambda: ["C:/fcc-server.exe"])
    monkeypatch.setattr(setupcheck, "_version_line", lambda argv, run=None: "1.0")
    for name in ("gemini", "nvidia", "groq", "openrouter"):
        (secrets_dir / f"{name}.key").write_bytes(SECRET.encode())
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    (local / "ai-memory" / "auth-tokens").mkdir(parents=True)
    (local / "ai-memory" / "auth-tokens" / "default").write_bytes(b"t")
    (local / "ai-memory" / "config.toml").write_bytes(b"")
    (local / "Programs" / "ai-memory").mkdir(parents=True)
    (local / "Programs" / "ai-memory" / "ai-memory.exe").write_bytes(b"")


def test_run_checks_all_ok_exit_zero(config, tmp_path, secrets_dir, monkeypatch, capsys):
    all_present(monkeypatch, tmp_path, secrets_dir)
    root = tmp_path / "pc" / "ai-cockpit"
    checks = setupcheck.run_checks(root=root, config=config, which=lambda n: "C:/bin/" + n,
                                   version=(3, 14, 3))
    assert [c.label for c in checks if c.state == setupcheck.FAIL] == []
    monkeypatch.setattr(setupcheck, "run_checks", lambda **k: checks)
    assert setupcheck.main(["--setup"]) == 0
    out = capsys.readouterr().out
    assert "tudo o que é obrigatório está no lugar" in out and SECRET not in out


def test_cli_doctor_setup_lists_fail_and_exit_one(monkeypatch, capsys):
    monkeypatch.setattr(setupcheck.shutil, "which", lambda n: None)
    monkeypatch.setattr(setupcheck.fcc, "executable", lambda: None)
    code = main(["doctor", "--setup"])
    out = capsys.readouterr().out
    assert code == 1
    assert "\u2718 Chave gemini.key" in out and "\u2718 Claude Code" in out
    assert "obrigatório(s) faltando" in out


def test_setup_flag_rejects_other_arguments():
    with pytest.raises(SystemExit) as exc:
        setupcheck.main(["--setup", "--probe", "all"])
    assert exc.value.code == 2


def test_existing_doctor_json_unchanged(capsys):
    assert main(["doctor"]) == 0
    assert "gemini" in json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------- processo de verdade

def copy_repo(dest):
    """Cópia do repo sem .git/data, sem packages irmã (a pasta `dest` fica isolada)."""
    target = dest / "ai-cockpit"
    target.mkdir(parents=True)
    shutil.copytree(REPO / "cockpit", target / "cockpit", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "config", target / "config")
    return target


def run_cli(repo, *args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", LOCALAPPDATA=str(repo.parent / "local"))
    return subprocess.run([sys.executable, "-m", "cockpit", *args], cwd=repo, env=env,
                          capture_output=True, timeout=120)


def test_process_without_ai_fallback_prints_fail_not_traceback(tmp_path):
    repo = copy_repo(tmp_path / "sem-pacote")
    done = run_cli(repo, "doctor", "--setup")
    out = done.stdout.decode("utf-8")
    assert done.returncode == 1
    assert "\u2718 packages\\ai_fallback" in out and "git checkout" in out and "pendrive" not in out
    assert "Traceback" not in done.stderr.decode("utf-8", "replace")
    # os outros subcomandos dão erro curto com a pista, não traceback
    other = run_cli(repo, "status")
    assert other.returncode == 1 and b"doctor --setup" in other.stderr and b"Traceback" not in other.stderr


def test_process_with_old_ai_fallback_prints_too_old(tmp_path):
    base = tmp_path / "velho"
    repo = copy_repo(base)
    make_package(base, with_chat_route=False)
    out = run_cli(repo, "doctor", "--setup").stdout.decode("utf-8")
    assert "\u2718 packages\\ai_fallback" in out and "sem chat_route" in out and "git checkout" in out


def test_setupcheck_import_does_not_load_ai_fallback():
    code = "import sys, cockpit.setupcheck; sys.exit(1 if 'ai_fallback' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code], cwd=REPO, timeout=60).returncode == 0


# ---------------------------------------------------------------- setup.ps1

def script_text():
    raw = (REPO / "setup.ps1").read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf", "setup.ps1 precisa de BOM UTF-8 (PowerShell 5.1)"
    return raw[3:].decode("utf-8")


def test_setup_ps1_is_bom_and_ps51_safe():
    text = script_text()
    code = re.sub(r"<#.*?#>", "", text, flags=re.S)
    code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("#"))
    code = re.sub(r"'[^'\n]*'|\"[^\"\n]*\"", "''", code)  # ignora o texto de mensagens
    for forbidden in ("&&", "||", "??", "?."):
        assert forbidden not in code, forbidden
    assert not re.search(r"\s\?\s", code)  # ternário `?:`
    assert "pip install" not in text and "ai-memory setup" not in code
    assert "install-hooks" not in code and "update-shell" not in text


def test_setup_ps1_fcc_version_matches_module():
    match = re.search(r"\$FccVersion = '([^']+)'", script_text())
    assert match and match.group(1) == setupcheck.FCC_VERSION


def test_setup_ps1_ends_with_doctor_and_propagates_exit_code():
    text = script_text()
    assert "cockpit doctor --setup" in text
    assert text.rstrip().endswith("exit $code")
