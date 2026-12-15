import hashlib
import warnings
from datetime import timedelta
from typing import Any, cast

from flask import Flask, Request, Response, request
from flask.sessions import SecureCookieSessionInterface, SessionMixin, TaggedJSONSerializer
from flask_session.base import ServerSideSession
from flask_session.redis import RedisSessionInterface as FlaskSessionRedisSessionInterface
from itsdangerous import BadSignature, Signer
from redis import Redis
from redis.exceptions import RedisError

from app.config import Environment

_SESSION_READ_ERROR_KEY = "funding_service.session_read_error"
_SESSION_ERROR_HANDLER_KEY = "funding_service.session_error_handler"

_SAVE_SESSION_SCRIPT = """
if redis.call("EXISTS", KEYS[2]) == 1 then
    return 0
end
if ARGV[3] == "1" then
    return redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[2], "NX") and 1 or 0
end
return redis.call("SET", KEYS[1], ARGV[1], "EX", ARGV[2], "XX") and 1 or 0
"""


class SessionWriteRejected(Exception):
    pass


def _reject_session_read_error() -> None:
    error = request.environ.pop(_SESSION_READ_ERROR_KEY, None)
    if error is not None:
        raise cast(RedisError, error)


def _register_session_error_handler(app: Flask) -> None:
    if _SESSION_ERROR_HANDLER_KEY not in app.extensions:
        app.before_request(_reject_session_read_error)
        app.extensions[_SESSION_ERROR_HANDLER_KEY] = True


class TaggedJSONSessionSerializer:
    """Store Flask session values without changing their types."""

    def __init__(self) -> None:
        self._serializer = TaggedJSONSerializer()

    def encode(self, session: ServerSideSession) -> bytes:
        return self._serializer.dumps(dict(session)).encode("utf-8")

    def decode(self, serialized_data: bytes) -> dict[str, Any]:
        decoded = self._serializer.loads(serialized_data.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("Session data must decode to a dictionary")
        return cast(dict[str, Any], decoded)


class RedisSession(ServerSideSession):
    def __init__(
        self,
        initial: dict[str, Any] | None = None,
        sid: str | None = None,
        permanent: bool | None = None,
        *,
        is_new: bool,
        is_revoked: bool = False,
    ) -> None:
        super().__init__(initial, sid=sid, permanent=permanent)
        self.is_new = is_new
        self.is_revoked = is_revoked


class RedisSessionInterface(FlaskSessionRedisSessionInterface):
    """Store sessions in Redis with the settings used by this app."""

    session_class = RedisSession

    def __init__(self, app: Flask, client: Redis) -> None:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message="The 'use_signer' option is deprecated", category=DeprecationWarning
            )
            super().__init__(
                app,
                client=client,
                key_prefix=app.config["SESSION_KEY_PREFIX"],
                use_signer=app.config["SESSION_USE_SIGNER"],
                permanent=app.config["SESSION_PERMANENT"],
                sid_length=app.config["SESSION_ID_LENGTH"],
                serialization_format="json",
            )
        self.serializer = TaggedJSONSessionSerializer()

    def _get_store_id(self, sid: str) -> str:
        """Use a hash of the session ID for the Redis key."""
        session_hash = hashlib.sha256(sid.encode()).hexdigest()
        return f"{self.key_prefix}{session_hash}"

    def _get_revocation_id(self, sid: str) -> str:
        return f"{self._get_store_id(sid)}:revoked"

    def _revoke_sid(self, sid: str) -> None:
        self.client.set(
            name=self._get_revocation_id(sid),
            value=b"",
            ex=int(self.app.permanent_session_lifetime.total_seconds()),
        )
        self._delete_session(self._get_store_id(sid))

    def _get_signer(self, app: Flask) -> Signer:
        """Sign new IDs with the current key and accept old keys."""
        if not app.secret_key:
            raise KeyError("SECRET_KEY must be set when SESSION_USE_SIGNER=True")

        fallback_keys = cast(list[str], app.config.get("SECRET_KEY_FALLBACKS") or [])
        return Signer(
            [*fallback_keys, cast(str, app.secret_key)],
            salt="flask-session",
            key_derivation="hmac",
        )

    def _new_session(self, *, is_revoked: bool = False) -> RedisSession:
        return self.session_class(
            sid=self._generate_sid(self.sid_length),
            permanent=self.permanent,
            is_new=True,
            is_revoked=is_revoked,
        )

    def open_session(self, app: Flask, request: Request) -> ServerSideSession:
        sid = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
        if not sid:
            return self._new_session()

        if self.use_signer:
            try:
                sid = self._unsign(app, sid)
            except BadSignature:
                return self._new_session()

        store_id = self._get_store_id(sid)
        try:
            saved_session_data = self._retrieve_session_data(store_id)
            if saved_session_data is not None:
                return self.session_class(saved_session_data, sid=sid, is_new=False)
            is_revoked = self._is_revoked_store_id(store_id)
        except RedisError as error:
            request.environ[_SESSION_READ_ERROR_KEY] = error
            return cast(ServerSideSession, self.make_null_session(app))
        return self._new_session(is_revoked=is_revoked)

    def _upsert_session(self, session_lifetime: timedelta, session: ServerSideSession, store_id: str) -> None:
        if "_user_id" not in session and not session.permanent:
            session_lifetime = timedelta(seconds=self.app.config["SESSION_ANONYMOUS_LIFETIME_SECONDS"])
        else:
            session_lifetime = self.app.permanent_session_lifetime

        serializer = cast(TaggedJSONSessionSerializer, self.serializer)
        saved = self.client.eval(
            _SAVE_SESSION_SCRIPT,
            2,
            store_id,
            f"{store_id}:revoked",
            serializer.encode(session),
            str(int(session_lifetime.total_seconds())),
            "1" if cast(RedisSession, session).is_new else "0",
        )
        if not saved:
            raise SessionWriteRejected
        cast(RedisSession, session).is_new = False

    def _retrieve_session_data(self, store_id: str) -> dict[str, Any] | None:
        if self._is_revoked_store_id(store_id):
            return None
        return super()._retrieve_session_data(store_id)

    def _is_revoked_store_id(self, store_id: str) -> bool:
        return self.client.get(f"{store_id}:revoked") is not None

    def save_session(self, app: Flask, session: ServerSideSession, response: Response) -> None:
        if not isinstance(session, RedisSession):
            return
        if session.is_revoked:
            if session.accessed:
                response.vary.add("Cookie")
            return
        try:
            super().save_session(app, session, response)
        except SessionWriteRejected:
            if session.accessed:
                response.vary.add("Cookie")

    def regenerate(self, session: ServerSideSession) -> None:
        """Give the session a new ID after login."""
        old_sid = session.sid
        if old_sid is not None and not cast(RedisSession, session).is_new:
            self._revoke_sid(old_sid)

        session.sid = self._generate_sid(self.sid_length)
        redis_session = cast(RedisSession, session)
        redis_session.is_new = True
        redis_session.is_revoked = False
        session.modified = True

    def revoke(self, session: ServerSideSession) -> None:
        """Revoke the session and clear its data."""
        redis_session = cast(RedisSession, session)
        if session.sid is not None and not redis_session.is_new:
            self._revoke_sid(session.sid)
        session.clear()
        redis_session.is_revoked = False


def configure_session(app: Flask, client: Redis | None) -> None:
    """Set up session storage."""
    _register_session_error_handler(app)
    if client is None:
        if app.config["FLASK_ENV"] != Environment.UNIT_TEST:
            raise RuntimeError("CACHE_URL must be configured for session storage")
        app.session_interface = SecureCookieSessionInterface()
        return

    app.session_interface = RedisSessionInterface(app, client)


def regenerate_session(app: Flask, session: SessionMixin) -> None:
    """Give the session a new ID after login."""
    if isinstance(app.session_interface, RedisSessionInterface):
        app.session_interface.regenerate(cast(ServerSideSession, session))


def recover_revoked_session(app: Flask, session: SessionMixin) -> None:
    """Start a new anonymous session for an explicit sign in request."""
    if not isinstance(app.session_interface, RedisSessionInterface) or not isinstance(session, RedisSession):
        return
    if session.is_revoked:
        session.clear()
        app.session_interface.regenerate(session)


def revoke_session(app: Flask, session: SessionMixin) -> None:
    """Revoke the session or clear the test session."""
    if isinstance(app.session_interface, RedisSessionInterface):
        app.session_interface.revoke(cast(ServerSideSession, session))
    else:
        session.clear()
