"""Security events, written as one line each on the `app.security` logger.

Each line has a fixed `event` name (OWASP logging vocabulary) and a `reason` so Cloudwatch metric filters and
Log Alarms can count them by filtering on `logger = "app.security"` and `event`. Those filters and alarms live with
the infrastructure, not in this repo, so the event names and JSON keys are a contract: `tests/unit/test_logging.py`
pins them.

The logger has its own handler without `ContextualLevelFilter`, so events are recorded whatever the `LOG_LEVEL` is. It
doesn't propagate to the app logger's handlers, so events don't reach Sentry logs, and `app.sentry` ignores it so they
never become Sentry issues or breadcrumbs."""

import logging
import os
import sys
from enum import StrEnum

import flask_wtf
import sentry_sdk
import wtforms
from flask import has_request_context, request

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


class OneCsrfFailurePerRequestFilter(logging.Filter):
    """Lets through only the first Flask-WTF CSRF failure per request. Flask-WTF logs a failure each time a form is
    validated, and some forms validate more than once per request (e.g. `DynamicQuestionForm.validate()`), which would
    otherwise duplicate both the app log line and the `csrf_fail` event. It is set on the `flask_wtf.csrf` logger, so it
    runs before any of that logger's handlers.

    The first record is kept in the request's WSGI environ rather than `g`, because `g` belongs to the application
    context which requests can share (e.g. a test client used in the same app context). Each instance lets through
    that same record because `dictConfig()` adds filters without removing old ones, so an app created twice in one
    process has two of these on the logger."""

    _ENVIRON_KEY = "funding_service.csrf_failure_record"

    def filter(self, record: logging.LogRecord) -> bool:
        if not has_request_context():
            return True
        return request.environ.setdefault(self._ENVIRON_KEY, record) is record


_LOGGING_MODULE_FILE = os.path.normcase(logging.__file__)
_SKIPPED_LIBRARY_DIRS = tuple(
    os.path.dirname(package.__file__) + os.sep for package in (flask_wtf, wtforms, sentry_sdk)
)


def _stacklevel_of_form_caller() -> int:
    """The `stacklevel` for `log_security_event` that points at the code which validated the form: the first frame
    above `CsrfFailureEventHandler.emit` that isn't in logging, Flask-WTF, WTForms or Sentry (whose logging integration
    wraps `Logger.callHandlers`), or a form's own method (e.g. `DynamicQuestionForm.validate()`). Frames are counted
    the way `logging.logger.findCaller` counts them, skipping the loggingmodule's own frames. Falls back to `emit`
    if there's no such frame."""
    stacklevel = 2
    frame = sys._getframe(2)
    while frame is not None:
        filename = frame.f_code.co_filename
        if os.path.normcase(filename) != _LOGGING_MODULE_FILE:
            stacklevel += 1
            if not filename.startswith(_SKIPPED_LIBRARY_DIRS) and not isinstance(
                frame.f_locals.get("self"), wtforms.Form
            ):
                return stacklevel
        frame = frame.f_back
    return 2


class CsrfFailureEventHandler(logging.Handler):
    """Records each Flask-WTF CSRF failure as a `csrf_fail` event. A form with a bad token just
    fails validation and re-renders, so Flask-WTF's logline (one of the messages above) is the only signal of it. The
    event's `file`, `function` and `line` point at the code that validated the form, not at this handler."""

    def emit(self, record: logging.LogRecord) -> None:
        log_security_event(
            SecurityEvent.CSRF_FAIL,
            reason=_CSRF_FAILURE_REASONS.get(record.getMessage(), "other"),
            stacklevel=_stacklevel_of_form_caller(),
        )
