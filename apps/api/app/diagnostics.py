"""Failure metadata only: never render exceptions, SQL, parameters or credentials."""

import logging
import re

_logger = logging.getLogger("fynd.failures")


def log_failure(operation: str, error: Exception) -> None:
    """Call with a constant operation name, never request-controlled text."""
    name = type(error).__name__
    name = name if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,79}", name) else "Exception"
    original = getattr(error, "orig", None)
    state = getattr(original, "sqlstate", None)
    state = state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else "unknown"
    _logger.warning("operation=%s exception=%s sqlstate=%s", operation, name, state)
