import logging
import sys

from cockpit import logsetup, paths


def test_find_ai_fallback_climbs_up(tmp_path):
    runtime = tmp_path / "packages" / "ai_fallback" / "runtime.py"
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(b"")
    deep = tmp_path / "ai-cockpit" / "cockpit"
    deep.mkdir(parents=True)
    assert paths.find_ai_fallback(deep / "paths.py") == runtime.parent


def test_find_ai_fallback_missing_message(tmp_path):
    try:
        paths.find_ai_fallback(tmp_path / "x" / "y.py")
    except paths.AiFallbackNotFound as exc:
        assert "packages\\ai_fallback não encontrado" in str(exc)
        assert "git checkout -- packages/ai_fallback" in str(exc) and "pendrive" not in str(exc)
    else:
        raise AssertionError("deveria falhar")


def test_find_ai_fallback_real_project():
    assert (paths.find_ai_fallback() / "runtime.py").is_file()
    # o pacote do próprio repositório vence qualquer outro mais acima na árvore
    assert paths.find_ai_fallback() == paths.project_root() / "packages" / "ai_fallback"


def test_data_dir_override_and_subdirs(tmp_path):
    base = tmp_path / "data"
    assert paths.data_dir() == base.resolve()
    assert paths.logs_dir() == base.resolve() / "logs"
    assert paths.chats_dir() == base.resolve() / "chats"
    paths.ensure_dirs()
    assert paths.logs_dir().is_dir() and paths.chats_dir().is_dir()


def test_data_dir_default_is_inside_project(monkeypatch):
    monkeypatch.delenv("COCKPIT_DATA_DIR")
    monkeypatch.delenv("COCKPIT_CONFIG_DIR")
    assert paths.data_dir() == paths.project_root() / "data"
    assert paths.config_dir() == paths.project_root() / "config"


def test_log_written_utf8_to_file():
    logger = logsetup.setup_logging()
    logger.info("acentuação: ção — ü")
    logsetup.shutdown_logging()
    text = (paths.logs_dir() / "cockpit.log").read_bytes().decode("utf-8")
    assert "acentuação: ção — ü" in text and "INFO" in text


def test_setup_logging_is_idempotent():
    logsetup.setup_logging()
    logsetup.setup_logging()
    assert len(logging.getLogger("cockpit").handlers) == 1


def test_rotation_keeps_backups(monkeypatch):
    monkeypatch.setattr(logsetup, "MAX_BYTES", 2000)
    logger = logsetup.setup_logging()
    for i in range(200):
        logger.info("linha %d %s", i, "x" * 50)
    logsetup.shutdown_logging()
    names = sorted(p.name for p in paths.logs_dir().iterdir())
    assert "cockpit.log" in names and "cockpit.log.1" in names
    assert len(names) <= 1 + logsetup.BACKUP_COUNT


def test_setup_console_reconfigures_utf8(monkeypatch):
    calls = []

    class Fake:
        def reconfigure(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(sys, "stdout", Fake())
    monkeypatch.setattr(sys, "stderr", Fake())
    logsetup.setup_console()
    assert calls == [{"encoding": "utf-8"}, {"encoding": "utf-8"}]


def test_setup_console_tolerates_streams_without_reconfigure(monkeypatch):
    monkeypatch.setattr(sys, "stdout", object())
    monkeypatch.setattr(sys, "stderr", object())
    logsetup.setup_console()
