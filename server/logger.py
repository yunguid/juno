"""Logging configuration for Juno."""

import logging
import sys

# ANSI colors
COLORS = {
    "DEBUG": "\033[36m",  # Cyan
    "INFO": "\033[32m",  # Green
    "WARNING": "\033[33m",  # Yellow
    "ERROR": "\033[31m",  # Red
    "RESET": "\033[0m",
    "BOLD": "\033[1m",
    "DIM": "\033[2m",
}


class ColoredFormatter(logging.Formatter):
    def __init__(self, use_color: bool | None = None) -> None:
        super().__init__()
        self._use_color = use_color

    def _color_enabled(self) -> bool:
        if self._use_color is not None:
            return self._use_color
        return bool(getattr(sys.stdout, "isatty", lambda: False)())

    def format(self, record: logging.LogRecord) -> str:
        time_str = self.formatTime(record, "%H:%M:%S")
        message = record.getMessage()

        if self._color_enabled():
            color = COLORS.get(record.levelname, COLORS["RESET"])
            reset = COLORS["RESET"]
            dim = COLORS["DIM"]
            formatted = (
                f"{dim}[{time_str}]{reset} "
                f"{color}{record.levelname:7}{reset} "
                f"{dim}|{reset} {record.name:12} {dim}|{reset} "
                f"{message}"
            )
        else:
            formatted = f"[{time_str}] {record.levelname:7} | {record.name:12} | {message}"

        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            formatted = f"{formatted}\n{record.exc_text}"
        if record.stack_info:
            formatted = f"{formatted}\n{self.formatStack(record.stack_info)}"

        return formatted


def setup_logging(level: str = "INFO") -> None:
    """Set up logging for the application."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(ColoredFormatter())

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers = [handler]

    # Quiet down noisy libraries
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Get a logger for a module."""
    return logging.getLogger(name)
