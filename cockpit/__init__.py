"""AI Cockpit: chat com várias IAs sobre a camada compartilhada ai_fallback."""
from . import chats
from .chats import ChatCorrupt, ChatNotFound
from .config import ConfigError, load_config
from .keys import describe_key, key_status, read_key
from .logsetup import get_logger, setup_console, setup_logging
from .paths import AiFallbackNotFound, find_ai_fallback

__all__ = [
    "AiFallbackNotFound", "ChatCorrupt", "ChatNotFound", "ConfigError", "chats", "describe_key", "find_ai_fallback",
    "get_logger", "key_status", "load_config", "read_key", "setup_console",
    "setup_logging",
]
