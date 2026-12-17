import json
import logging
import traceback
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path


class JsonFormatter(logging.Formatter):
    def format(self, record):
        # Only explicit safe messages go into application logs; never serialize config or requests.
        value = {"timestamp": datetime.now(timezone.utc).isoformat(),
                 "level": record.levelname, "service": "api", "message": record.getMessage()}
        if record.exc_info:
            value["exception_type"] = record.exc_info[0].__name__
            value['stack'] = [{'file': frame.filename, 'line': frame.lineno, 'function': frame.name}
                for frame in traceback.extract_tb(record.exc_info[2])]
        return json.dumps(value)


class ConsoleFormatter(logging.Formatter):
    def format(self, record):
        time_str = datetime.now().strftime("%H:%M:%S")
        level = record.levelname
        msg = record.getMessage()
        if record.exc_info:
            exc = f"\n{traceback.format_exc()}"
            return f"[{time_str}] [{level:5}] {msg}{exc}"
        return f"[{time_str}] [{level:5}] {msg}"


def configure_logging(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("rst")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(ConsoleFormatter())
    file_handler = RotatingFileHandler(
        directory / "api.jsonl", maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(JsonFormatter())
    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger
