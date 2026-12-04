import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

from flask import Flask, Request, Response
from flask.sessions import (
    SecureCookieSession,
    SecureCookieSessionInterface,
    SessionInterface,
    SessionMixin,
    TaggedJSONSerializer,
)
from redis import Redis

from app.config import Environment

SESSION_CREATED_AT_KEY = "_funding_service_created_at"


@dataclass(frozen=True)
class StoredSession:
    session_id: str
    user_id: str
    created_at: datetime


class RedisSession(SecureCookieSession):
    def __init__(self, initial: dict[str, Any] | None = None, *, session_id: str | None = None) -> None:
        super().__init__(initial)
        self.session_id = session_id


class RedisSessionInterface(SessionInterface):
    """Store Flask session data in Redis-compatible cache and only keep its ID in the cookie."""

    serializer = TaggedJSONSerializer()
    session_class = RedisSession

    def __init__(self, fallback: SecureCookieSessionInterface | None = None) -> None:
        self._fallback = fallback or SecureCookieSessionInterface()

    @staticmethod
    def _cache(app: Flask) -> Redis | None:
        return app.extensions["redis"].client

    @staticmethod
    def _key(app: Flask, session_id: str) -> str:
        return f"{app.config['SESSION_KEY_PREFIX']}{session_id}"

    @staticmethod
    def _use_cookie_fallback(app: Flask) -> bool:
        return app.testing or app.config.get("FLASK_ENV") == Environment.UNIT_TEST

    def list_sessions(self, app: Flask) -> list[StoredSession]:
        cache = self._cache(app)
        if cache is None:
            return []

        sessions: list[StoredSession] = []
        prefix = app.config["SESSION_KEY_PREFIX"]
        for key in cache.scan_iter(match=f"{prefix}*"):
            key_text = key.decode() if isinstance(key, bytes) else key
            session_id = key_text.removeprefix(prefix)
            stored = cache.get(key)
            if stored is None:
                continue

            try:
                data = self.serializer.loads(stored.decode() if isinstance(stored, bytes) else stored)
                created_at = datetime.fromisoformat(data[SESSION_CREATED_AT_KEY])
                user_id = data["_user_id"]
            except KeyError, TypeError, ValueError:
                continue

            if isinstance(created_at, datetime) and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)

            if isinstance(user_id, str) and isinstance(created_at, datetime):
                sessions.append(StoredSession(session_id, user_id, created_at))

        return sessions

    def revoke_session(self, app: Flask, session_id: str) -> None:
        cache = self._cache(app)
        if cache is not None:
            cache.delete(self._key(app, session_id))

    def open_session(self, app: Flask, request: Request) -> RedisSession | SecureCookieSession | None:
        cache = self._cache(app)
        if cache is None:
            if self._use_cookie_fallback(app):
                # Unit tests deliberately disable external services
                return self._fallback.open_session(app, request)
            raise RuntimeError("CACHE_URL must be configured for session storage")

        session_id = request.cookies.get(self.get_cookie_name(app))
        if not session_id:
            return self.session_class()

        stored = cache.get(self._key(app, session_id))
        if stored is None:
            return self.session_class()

        try:
            data = self.serializer.loads(stored.decode() if isinstance(stored, bytes) else stored)
        except TypeError, ValueError:
            app.logger.warning("Ignoring invalid session data", extra={"session_id": session_id})
            return self.session_class()

        if not isinstance(data, dict):
            return self.session_class()

        return self.session_class(data, session_id=session_id)

    def save_session(self, app: Flask, session: SessionMixin, response: Response) -> None:
        cache = self._cache(app)
        if cache is None:
            if self._use_cookie_fallback(app):
                self._fallback.save_session(app, session, response)
                return
            raise RuntimeError("CACHE_URL must be configured for session storage")

        session_id = getattr(session, "session_id", None)
        cookie_name = self.get_cookie_name(app)

        if not session:
            if session_id:
                cache.delete(self._key(app, session_id))
            if session.modified or session_id:
                response.delete_cookie(
                    cookie_name,
                    domain=self.get_cookie_domain(app),
                    path=self.get_cookie_path(app),
                    secure=self.get_cookie_secure(app),
                    httponly=self.get_cookie_httponly(app),
                    samesite=self.get_cookie_samesite(app),
                    partitioned=self.get_cookie_partitioned(app),
                )
            return

        if not session.modified and session_id:
            return

        session_id = session_id or secrets.token_urlsafe(32)
        cast(RedisSession, session).session_id = session_id
        if SESSION_CREATED_AT_KEY not in session:
            session[SESSION_CREATED_AT_KEY] = datetime.now(timezone.utc).isoformat()
        cache.set(self._key(app, session_id), self.serializer.dumps(dict(session)))
        response.set_cookie(
            cookie_name,
            session_id,
            expires=self.get_expiration_time(app, session),
            domain=self.get_cookie_domain(app),
            path=self.get_cookie_path(app),
            secure=self.get_cookie_secure(app),
            httponly=self.get_cookie_httponly(app),
            samesite=self.get_cookie_samesite(app),
            partitioned=self.get_cookie_partitioned(app),
        )
