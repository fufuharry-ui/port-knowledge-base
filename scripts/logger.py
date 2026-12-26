from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path


_log_directory = ContextVar("log_directory", default=None)


@contextmanager
def bind_log_directory(path):
    token = _log_directory.set(Path(path))
    try:
        yield
    finally:
        _log_directory.reset(token)


class ActivityLogger:
    def __init__(self, base_dir="wiki"):
        self.base_dir = Path(base_dir)
        self.log_file = self.base_dir / "log.md"

    def log(self, action: str, target: str, details: str = "") -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"## [{now}] {action} | {target}\n"
        if details:
            entry += f"{details}\n"
        directory = _log_directory.get() if self is _DEFAULT_GLOBAL_LOGGER else None
        path = directory / "log.md" if directory is not None else self.log_file
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(entry + "\n")


_DEFAULT_GLOBAL_LOGGER = ActivityLogger()
global_logger = _DEFAULT_GLOBAL_LOGGER
