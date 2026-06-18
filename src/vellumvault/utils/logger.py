"""Logging configuration for VideoVault."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from rich.logging import RichHandler


def setup_logger(level: str = "INFO", log_dir: Path | None = None) -> logging.Logger:
    """Set up the application logger with console and optional file output."""
    logger = logging.getLogger("vellumvault")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Don't add handlers if they already exist
    if logger.handlers:
        return logger

    # Console handler with rich formatting
    console_handler = RichHandler(
        show_time=True,
        show_path=False,
        markup=True,
        rich_tracebacks=True,
    )
    console_handler.setLevel(logging.DEBUG)
    console_format = logging.Formatter("%(message)s")
    console_handler.setFormatter(console_format)
    logger.addHandler(console_handler)

    # File handler (if log_dir provided)
    if log_dir:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(
            log_dir / "vellumvault.log", encoding="utf-8"
        )
        file_handler.setLevel(logging.DEBUG)
        file_format = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
        )
        file_handler.setFormatter(file_format)
        logger.addHandler(file_handler)

    return logger


def get_logger() -> logging.Logger:
    """Get the vellumvault logger."""
    return logging.getLogger("vellumvault")
