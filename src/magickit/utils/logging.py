"""Structured logging configuration for Magickit."""

import logging
import sys
from typing import Any

import structlog


def configure_logging(level: str = "INFO", format_type: str = "json") -> None:
    """Configure structured logging for the application.

    Args:
        level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        format_type: Output format ("json" or "console").
    """
    # Set stdlib logging level
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level.upper(), logging.INFO),
    )

    # Configure processors
    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
    ]

    if format_type == "json":
        renderer: Any = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=True)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # Configure stdlib formatter
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    # Apply formatter to root logger
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        handler.setFormatter(formatter)

    quiet_http_client_loggers()


#: Loggers of the HTTP client library whose INFO records carry full request URLs.
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def quiet_http_client_loggers() -> None:
    """Keep httpx / httpcore below WARNING out of the logs, whatever the app level.

    httpx logs every request at INFO as ``HTTP Request: POST <full URL> ...``.
    Some of those URLs are credentials: the stall-ledger stale notice (#134)
    POSTs to a Discord webhook, and the URL would land in the journal (and
    syslog) on every notice -- Lexora already leaked the same webhook this way
    (found 2026-12-01). The lines are also most of the journal: on 2026-12-01
    they were about 300k a day from mcp-local and 140k from the web unit,
    mostly Conclair reads (``GET :8115/v1/...``) and MCP round trips to
    Prismind, github-mcp and Cognilens.

    Not lowered with ``level=DEBUG`` either: httpx's DEBUG records carry the
    same URLs. To see them while debugging, raise these loggers on purpose.
    """
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Get a structured logger instance.

    Args:
        name: Logger name. If None, uses the calling module's name.

    Returns:
        A bound structlog logger.
    """
    return structlog.get_logger(name)
