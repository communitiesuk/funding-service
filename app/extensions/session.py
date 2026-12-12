import hashlib
import secrets
from typing import Any, cast

from flask import Flask, Request, Response
from flask.sessions import (
    SecureCookieSession,
    SecureCookieSessionInterface,
    SessionInterface,
    SessionMixin,
    TaggedJSONSerializer,
)
from itsdangerous import BadSignature, URLSafeSerializer
from redis import Redis
from redis.exceptions import RedisError

from app.config import Environment
from app.constants import SESSION_LOGOUT_REQUESTED, SESSION_NEW_ANONYMOUS_SESSION_REQUESTED

SESSION_COOKIE_SALT = "funding-service-session"
SESSION_ID_BYTES = 32
ROTATION_MARKER_SUFFIX = ":rotated"


class RedisSession(SecureCookieSession):
    """A Flask session with the metadata needed by the cache-backed interface."""

    def __init__(
        self,
        initial: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        cache_unavailable: bool = False,
        stale_session: bool = False,
        rotated_session: bool = False,
    ) -> None:
        super().__init__(initial)
        self.session_id = session_id
        self.was_authenticated = "_user_id" in self
        # Read the backing dictionary directly so opening a session does not count as accessing it.
        self.was_permanent = bool(dict.get(self, "_permanent", False))
        self.cache_unavailable = cache_unavailable
        self.stale_session = stale_session
        self.rotated_session = rotated_session


class RedisSessionInterface(SessionInterface):
    """Store session data in a Redis-compatible cache behind a signed cookie."""

    serializer = TaggedJSONSerializer()
    session_class = RedisSession

    def __init__(self, fallback: SecureCookieSessionInterface | None = None) -> None:
        self._fallback = fallback or SecureCookieSessionInterface()

    @staticmethod
    def _cache(app: Flask) -> Redis | None:
        return app.extensions["redis"].client

    @staticmethod
    def _key(app: Flask, session_id: str) -> str:
        session_hash = hashlib.sha256(session_id.encode()).hexdigest()
        return f"{app.config['SESSION_KEY_PREFIX']}{session_hash}"

    @classmethod
    def _rotation_key(cls, app: Flask, session_id: str) -> str:
        return f"{cls._key(app, session_id)}{ROTATION_MARKER_SUFFIX}"

    @staticmethod
    def _serializer(app: Flask) -> URLSafeSerializer:
        if not app.secret_key:
            raise RuntimeError("SECRET_KEY must be configured for session storage")

        fallback_keys = cast(list[str], app.config.get("SECRET_KEY_FALLBACKS") or [])
        return URLSafeSerializer([*fallback_keys, cast(str, app.secret_key)], salt=SESSION_COOKIE_SALT)

    @classmethod
    def _cookie_value(cls, app: Flask, session_id: str) -> str:
        return cls._serializer(app).dumps(session_id)

    @staticmethod
    def _use_cookie_fallback(app: Flask) -> bool:
        return app.config.get("FLASK_ENV") == Environment.UNIT_TEST

    def _cookie_options(self, app: Flask) -> dict[str, Any]:
        return {
            "domain": self.get_cookie_domain(app),
            "path": self.get_cookie_path(app),
            "secure": self.get_cookie_secure(app),
            "httponly": self.get_cookie_httponly(app),
            "samesite": self.get_cookie_samesite(app),
            "partitioned": self.get_cookie_partitioned(app),
        }

    def _delete_cookie(self, app: Flask, response: Response) -> None:
        response.delete_cookie(self.get_cookie_name(app), **self._cookie_options(app))
        response.vary.add("Cookie")

    def _set_cookie(self, app: Flask, response: Response, session: RedisSession, session_id: str) -> None:
        response.set_cookie(
            self.get_cookie_name(app),
            self._cookie_value(app, session_id),
            expires=self.get_expiration_time(app, session),
            **self._cookie_options(app),
        )
        response.vary.add("Cookie")

    @staticmethod
    def _cache_ttl_seconds(app: Flask, session: SessionMixin) -> int:
        if "_user_id" not in session and not session.permanent:
            return app.config["SESSION_ANONYMOUS_LIFETIME_SECONDS"]
        return int(app.permanent_session_lifetime.total_seconds())

    @staticmethod
    def _new_session_id() -> str:
        return secrets.token_urlsafe(SESSION_ID_BYTES)

    def _needs_cookie_update(self, app: Flask, session: RedisSession, is_new_session: bool) -> bool:
        return (
            is_new_session
            or session.permanent != session.was_permanent
            or (session.permanent and app.config["SESSION_REFRESH_EACH_REQUEST"])
        )

    def _set_cookie_if_needed(
        self, app: Flask, session: RedisSession, session_id: str, is_new_session: bool, response: Response
    ) -> None:
        # Do not re-sign an unchanged session ID from a fallback key. A response can be delivered after a concurrent
        # login has revoked that ID, and its Set-Cookie would otherwise replace the newly issued login cookie.
        if self._needs_cookie_update(app, session, is_new_session):
            self._set_cookie(app, response, session, session_id)

    def _delete_cached_session(self, app: Flask, cache: Redis, session_id: str, *, reason: str) -> int | None:
        try:
            return cache.delete(self._key(app, session_id))
        except RedisError:
            app.logger.exception("Session cache delete failed while %(reason)s", {"reason": reason})
            return None

    def _mark_session_rotated(self, app: Flask, cache: Redis, session_id: str) -> bool | None:
        try:
            # Keep the marker for as long as an authenticated session can live. The browser may retain the old cookie
            # after the session data has been removed.
            marked = cache.set(
                self._rotation_key(app, session_id),
                "1",
                ex=int(app.permanent_session_lifetime.total_seconds()),
                nx=True,
            )
            return bool(marked)
        except RedisError:
            app.logger.exception("Session cache rotation marker write failed")
            return None

    def _rotate_session(
        self, app: Flask, cache: Redis, session_id: str, response: Response, *, allow_missing: bool = False
    ) -> str | None:
        marker_created = self._mark_session_rotated(app, cache, session_id)
        if marker_created is None:
            self._delete_cookie(app, response)
            return None
        if not marker_created:
            return None

        deleted_count = self._delete_cached_session(app, cache, session_id, reason="rotating a session")
        if deleted_count is None:
            self._delete_cookie(app, response)
            return None
        if deleted_count != 1 and not (allow_missing and deleted_count == 0):
            return None

        return self._new_session_id()

    def _clear_session(
        self, app: Flask, cache: Redis, session: SessionMixin, session_id: str | None, response: Response
    ) -> None:
        if session_id:
            deleted_count = self._delete_cached_session(app, cache, session_id, reason="clearing a session")
            # A missing key is a signal that another request has already rotated or revoked this session. Do not let
            # this response clear a newer cookie in the browser.
            if deleted_count == 0:
                return

        if session.modified or session_id:
            self._delete_cookie(app, response)

    def _handle_cache_unavailable_logout(
        self, app: Flask, cache: Redis, session_id: str | None, response: Response
    ) -> None:
        if session_id:
            deleted_count = self._delete_cached_session(app, cache, session_id, reason="processing a logout")
            # Preserve the cookie if the session was already revoked. A later request can then continue to use the
            # same cookie if the cache becomes available again.
            if deleted_count == 0:
                return

        self._delete_cookie(app, response)

    def _save_cached_session(
        self, app: Flask, cache: Redis, session: SessionMixin, session_id: str, is_new_session: bool
    ) -> bool:
        try:
            return bool(
                cache.set(
                    self._key(app, session_id),
                    self.serializer.dumps(dict(session)),
                    ex=self._cache_ttl_seconds(app, session),
                    xx=not is_new_session,
                )
            )
        except RedisError:
            app.logger.exception("Session cache write failed; leaving the response cookie unchanged")
            return False

    def _open_without_cache(self, app: Flask, request: Request) -> RedisSession | SecureCookieSession | None:
        if self._use_cookie_fallback(app):
            # Unit tests deliberately disable external services.
            return self._fallback.open_session(app, request)
        raise RuntimeError("CACHE_URL must be configured for session storage")

    def _save_without_cache(self, app: Flask, session: SessionMixin, response: Response) -> None:
        if self._use_cookie_fallback(app):
            self._fallback.save_session(app, session, response)
            return
        raise RuntimeError("CACHE_URL must be configured for session storage")

    def _load_session_id(self, app: Flask, cookie_value: str) -> str | None:
        try:
            session_id = self._serializer(app).loads(cookie_value)
        except BadSignature:
            app.logger.warning("Ignoring invalid session cookie")
            return None

        if not isinstance(session_id, str):
            return None
        return session_id

    def _load_session_data(self, app: Flask, stored: str | bytes) -> dict[str, Any] | None:
        try:
            data = self.serializer.loads(stored.decode() if isinstance(stored, bytes) else stored)
        except TypeError, ValueError:
            app.logger.warning("Ignoring invalid session data")
            return None

        if not isinstance(data, dict):
            app.logger.warning("Ignoring invalid session data")
            return None
        return data

    def open_session(self, app: Flask, request: Request) -> RedisSession | SecureCookieSession | None:
        cache = self._cache(app)
        if cache is None:
            return self._open_without_cache(app, request)

        cookie_value = request.cookies.get(self.get_cookie_name(app))
        if not cookie_value:
            return self.session_class()

        session_id = self._load_session_id(app, cookie_value)
        if session_id is None:
            return self.session_class()

        try:
            if cache.get(self._rotation_key(app, session_id)) is not None:
                return self.session_class(session_id=session_id, stale_session=True, rotated_session=True)

            stored = cache.get(self._key(app, session_id))
        except RedisError:
            app.logger.exception("Session cache read failed; treating the request as anonymous")
            return self.session_class(session_id=session_id, cache_unavailable=True)

        if stored is None:
            return self.session_class(session_id=session_id, stale_session=True)

        data = self._load_session_data(app, stored)
        if data is None:
            return self.session_class()
        return self.session_class(data, session_id=session_id)

    def _should_restart_stale_anonymous_session(
        self, session: RedisSession, new_anonymous_session_requested: bool
    ) -> bool:
        return new_anonymous_session_requested and session.stale_session and "_user_id" not in session

    def save_session(self, app: Flask, session: SessionMixin, response: Response) -> None:
        logout_requested = bool(session.pop(SESSION_LOGOUT_REQUESTED, False))
        new_anonymous_session_requested = bool(session.pop(SESSION_NEW_ANONYMOUS_SESSION_REQUESTED, False))

        cache = self._cache(app)
        if cache is None:
            self._save_without_cache(app, session, response)
            return

        if session.accessed:
            response.vary.add("Cookie")

        redis_session = cast(RedisSession, session)
        if redis_session.cache_unavailable:
            if logout_requested:
                self._handle_cache_unavailable_logout(app, cache, redis_session.session_id, response)
            return

        # A request carrying a cookie that was rotated by another request must not write data or headers back to that
        # old session.
        if redis_session.rotated_session:
            return

        restart_stale_session = self._should_restart_stale_anonymous_session(
            redis_session, new_anonymous_session_requested
        )
        if not session and not restart_stale_session:
            self._clear_session(app, cache, session, redis_session.session_id, response)
            return

        session_id = None if restart_stale_session else redis_session.session_id
        is_new_session = session_id is None

        if session_id and not self.should_set_cookie(app, session):
            return

        if session_id is not None and ("_user_id" in redis_session) != redis_session.was_authenticated:
            # Rotate on login and logout so stale requests cannot restore authentication.
            session_id = self._rotate_session(
                app,
                cache,
                session_id,
                response,
                allow_missing=redis_session.stale_session and session.get("_fresh") is True,
            )
            if session_id is None:
                return
            is_new_session = True

        session_id = session_id or self._new_session_id()
        redis_session.session_id = session_id

        if not self._save_cached_session(app, cache, session, session_id, is_new_session):
            if is_new_session:
                self._delete_cookie(app, response)
            return

        self._set_cookie_if_needed(app, redis_session, session_id, is_new_session, response)
