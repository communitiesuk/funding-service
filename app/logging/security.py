"""Security events, written as one line each on the `app.security` logger.

Each line has a fixed `event` name (OWASP logging vocabulary) and a `reason` so Cloudwatch metric filters and
Log Alarms can count them by filtering on `logger = "app.security"` and `event`. Those filters and alarms live with
the infrastructure, not in this repo, so the event names and JSON keys are a contract: `tests/unit/test_logging.py`
pins them.

The logger has its own handler without `ContextualLevelFilter`, so events are recorded whatever the `LOG_LEVEL` is. It
doesn't propagate to the app logger's handlers, so events don't reach Sentry logs, and `app.sentry` ignores it so they
never become Sentry issues or breadcrumbs."""

import logging
from enum import StrEnum

security_logger = logging.getLogger("app.security")


class SecurityEvent(StrEnum):
    # A user was refused access by an authorisation check
    AUTHZ_FAIL = "authz_fail"
    # A form was submitted with a missing, expired or invalid CSRF token
    CSRF_FAIL = "csrf_fail"


def log_security_event(event: SecurityEvent, reason: str, *, stacklevel: int = 2, **fields: str) -> None:
    """Write one security event. `stacklevel` defaults to the caller of this function, so that the line's `file`,
    `function` and `line` point at the code that recorded the event rather than this helper."""
    security_logger.warning(
        "%(event)s: %(reason)s",
        {"event": event.value, "reason": reason},
        extra={"event": event.value, "reason": reason, **fields},
        stacklevel=stacklevel,
    )


_CSRF_FAILURE_REASONS = {
    "The CSRF token is missing.": "token_missing",
    "The CSRF session token is missing.": "session_token_missing",
    "The CSRF token has expired.": "token_expired",
    "The CSRF token is invalid.": "token_invalid",
    "The CSRF tokens do not match.": "tokens_mismatch",
}


class CsrfFailureEventHandler(logging.Handler):
    """Records each Flask-WTF CSRF failure as a `csrf_fail` event. A form with a bad token just
    fails validation and re-renders, so Flask-WTF's logline (one of the messages above) is the only signal of it."""

    def emit(self, record: logging.LogRecord) -> None:
        log_security_event(SecurityEvent.CSRF_FAIL, reason=_CSRF_FAILURE_REASONS.get(record.getMessage(), "other"))
