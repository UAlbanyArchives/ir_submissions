import os


def log_level():
    level = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError(f"Invalid LOG_LEVEL {level!r}; use DEBUG, INFO, WARNING, ERROR, or CRITICAL")
    return level
