"""Log do app: data/logs/cockpit.log, UTF-8, rotação simples (1 MB x 3).

Qualquer chave conhecida (lida por keys.read_key ou registrada) que apareça
numa mensagem, nos argumentos ou numa exceção é trocada por ***.
"""
import logging
import sys
from logging.handlers import RotatingFileHandler

from . import keys, paths

LOGGER_NAME = "cockpit"
LOG_FILE_NAME = "cockpit.log"
MAX_BYTES = 1_000_000
BACKUP_COUNT = 3
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class SecretMaskFilter(logging.Filter):
    """Mascara chaves conhecidas na mensagem já formatada."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = keys.mask_secrets(record.getMessage())
        record.args = None
        return True


class _MaskingFormatter(logging.Formatter):
    """Defesa extra: mascara também o texto final (traceback incluído)."""

    def format(self, record: logging.LogRecord) -> str:
        return keys.mask_secrets(super().format(record))


def setup_console() -> None:
    """stdout/stderr em UTF-8 (armadilha cp1252 do Windows)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def log_path():
    return paths.logs_dir() / LOG_FILE_NAME


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """Liga o log em arquivo. Idempotente: chamar de novo troca o handler
    (útil quando COCKPIT_DATA_DIR muda)."""
    shutdown_logging()
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_path(), maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler.setFormatter(_MaskingFormatter(_FORMAT))
    handler.addFilter(SecretMaskFilter())
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    logger.addHandler(handler)
    return logger


def shutdown_logging() -> None:
    """Fecha e remove os handlers do logger `cockpit` (libera o arquivo)."""
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger(LOGGER_NAME + ("." + name if name else ""))
