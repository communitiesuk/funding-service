import hashlib
import re
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from flask import Flask, Response, current_app, request, session
from flask.sessions import SecureCookieSessionInterface
from flask_wtf import FlaskForm
from flask_wtf.csrf import CSRFProtect
from redis import Redis
from redis.exceptions import RedisError
from wtforms import SubmitField

from app.config import Environment
from app.extensions.session import (
    RedisSessionInterface,
    configure_session,
    recover_revoked_session,
    regenerate_session,
    revoke_session,
)


class FakeRedis(Redis):
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.set_calls: list[dict[str, Any]] = []
        self.deleted_keys: list[str] = []

    def get(self, name: str) -> bytes | None:
        return self.values.get(name)

    def set(
        self,
        name: str,
        value: bytes,
        *,
        ex: int | None = None,
        nx: bool = False,
        xx: bool = False,
        **kwargs: Any,
    ) -> bool:
        if nx and name in self.values:
            return False
        if xx and name not in self.values:
            return False

        self.values[name] = value if isinstance(value, bytes) else str(value).encode()
        self.set_calls.append({"name": name, "value": value, "ex": ex, "nx": nx, "xx": xx, **kwargs})
        return True

    def delete(self, *names: str) -> int:
        deleted = 0
        for name in names:
            if name in self.values:
                deleted += 1
                self.values.pop(name)
            self.deleted_keys.append(name)
        return deleted

    def eval(self, _script: str, numkeys: int, *args: Any) -> int:
        assert numkeys == 2
        store_key, revocation_key, value, expiry, is_new = args
        if revocation_key in self.values:
            return 0
        if is_new == "1" and store_key in self.values:
            return 0
        if is_new == "0" and store_key not in self.values:
            return 0

        self.values[store_key] = value if isinstance(value, bytes) else str(value).encode()
        self.set_calls.append(
            {
                "name": store_key,
                "value": value,
                "ex": int(expiry),
                "nx": is_new == "1",
                "xx": is_new == "0",
            }
        )
        return 1


class RevokeDuringSaveRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.store_key: str | None = None
        self.revocation_key: str | None = None
        self.revoked = False

    def arm_revocation(self, store_key: str) -> None:
        self.store_key = store_key
        self.revocation_key = f"{store_key}:revoked"

    def _revoke_during_save(self) -> None:
        if self.store_key is not None and self.revocation_key is not None and not self.revoked:
            self.values[self.revocation_key] = b""
            self.values.pop(self.store_key, None)
            self.revoked = True

    def get(self, name: str) -> bytes | None:
        value = super().get(name)
        if self.revocation_key == name:
            self._revoke_during_save()
        return value

    def eval(self, script: str, numkeys: int, *args: Any) -> int:
        self._revoke_during_save()
        return super().eval(script, numkeys, *args)


class RedisReadFailure(FakeRedis):
    def get(self, name: str) -> bytes | None:
        raise RedisError("cache unavailable")


class CSRFForm(FlaskForm):
    submit = SubmitField()


def csrf_form() -> str:
    form = CSRFForm()
    if form.validate_on_submit():
        session["submitted"] = True
        return "submitted"
    return f'<form method="post"><input name="csrf_token" value="{form.csrf_token.current_token}"></form>'


def make_app(redis: Redis, *, secret_key: str = "test-secret", fallback_keys: list[str] | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = secret_key  # pragma: allowlist secret
    app.config.update(
        FLASK_ENV=Environment.TEST,
        SECRET_KEY_FALLBACKS=fallback_keys or [],
        SESSION_ANONYMOUS_LIFETIME_SECONDS=15 * 60,
        SESSION_COOKIE_SECURE=False,
        SESSION_ID_LENGTH=32,
        SESSION_KEY_PREFIX="test-session:",
        SESSION_PERMANENT=False,
        SESSION_REFRESH_EACH_REQUEST=False,
        SESSION_USE_SIGNER=True,
        WTF_CSRF_ENABLED=True,
    )
    app.extensions["redis"] = SimpleNamespace(client=redis)
    configure_session(app, redis)
    CSRFProtect(app)
    app.add_url_rule("/csrf", view_func=csrf_form, methods=["GET", "POST"])

    @app.get("/set")
    def set_value() -> str:
        session["value"] = "stored in valkey"
        return "ok"

    @app.get("/get")
    def get_value() -> str:
        return session.get("value", "missing")

    @app.get("/authenticate")
    def authenticate() -> str:
        regenerate_session(current_app, session)
        session["_user_id"] = "user-id"
        return "ok"

    @app.get("/auth-status")
    def auth_status() -> str:
        return session.get("_user_id", "anonymous")

    @app.get("/sign-out")
    def sign_out() -> str:
        revoke_session(current_app, session)
        return "ok"

    @app.get("/clear")
    def clear() -> str:
        session.clear()
        return "ok"

    return app


def redis_session_interface(app: Flask) -> RedisSessionInterface:
    return cast(RedisSessionInterface, app.session_interface)


def session_id(app: Flask, cookie_value: str) -> str:
    return redis_session_interface(app)._unsign(app, cookie_value)


def session_key(app: Flask, sid: str) -> str:
    return redis_session_interface(app)._get_store_id(sid)


def open_session_with_cookie(app: Flask, cookie_value: str):
    with app.test_request_context("/", headers={"Cookie": f"session={cookie_value}"}):
        return app.session_interface.open_session(app, request)


def save_session(app: Flask, current_session) -> Response:
    response = Response()
    with app.test_request_context("/"):
        app.session_interface.save_session(app, current_session, response)
    return response


def test_session_cookie_contains_signed_id_and_payload_is_server_side() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/set")
        cookie = client.get_cookie("session")

        assert response.status_code == 200
        assert cookie is not None
        sid = session_id(app, cookie.value)
        store_key = session_key(app, sid)
        assert "." in cookie.value
        assert store_key == f"test-session:{hashlib.sha256(sid.encode()).hexdigest()}"
        assert sid.encode() not in redis.values[store_key]
        assert b"stored in valkey" in redis.values[store_key]
        assert redis.set_calls[-1]["ex"] == 15 * 60


def test_session_serializer_preserves_uuid_values() -> None:
    redis = FakeRedis()
    app = make_app(redis)
    expected = UUID("12345678-1234-5678-1234-567812345678")

    with app.test_request_context("/"):
        current_session = app.session_interface.open_session(app, request)
        assert current_session is not None
        current_session["collection_id"] = expected
        response = Response()
        app.session_interface.save_session(app, current_session, response)

        with app.test_request_context("/", headers={"Cookie": response.headers["Set-Cookie"].split(";", 1)[0]}):
            restored_session = app.session_interface.open_session(app, request)

    assert restored_session is not None
    assert restored_session["collection_id"] == expected
    assert isinstance(restored_session["collection_id"], UUID)


def test_session_clear_deletes_only_that_cached_session_and_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None
        sid = session_id(app, cookie.value)
        store_key = session_key(app, sid)

        response = client.get("/clear")

        assert response.status_code == 200
        assert store_key not in redis.values
        assert client.get_cookie("session") is None


def test_login_regenerates_id_and_invalidates_anonymous_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        old_sid = session_id(app, old_cookie.value)
        old_key = session_key(app, old_sid)

        client.get("/authenticate")
        new_cookie = client.get_cookie("session")

        assert new_cookie is not None
        new_sid = session_id(app, new_cookie.value)
        assert new_sid != old_sid
        assert old_key not in redis.values
        assert redis.values[session_key(app, new_sid)]
        assert redis.set_calls[-1]["ex"] == int(app.permanent_session_lifetime.total_seconds())

        client.set_cookie("session", old_cookie.value)
        assert client.get("/auth-status").text == "anonymous"


def test_delayed_request_cannot_recreate_a_session_after_login_regeneration() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        old_sid = session_id(app, old_cookie.value)
        old_key = session_key(app, old_sid)

        delayed_session = open_session_with_cookie(app, old_cookie.value)

        client.get("/authenticate")
        delayed_session["next"] = "/protected"
        delayed_response = save_session(app, delayed_session)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert old_key not in redis.values


def test_request_opened_after_login_regeneration_cannot_persist_a_revoked_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        old_sid = session_id(app, old_cookie.value)
        old_key = session_key(app, old_sid)

        client.get("/authenticate")
        new_cookie = client.get_cookie("session")
        assert new_cookie is not None
        new_key = session_key(app, session_id(app, new_cookie.value))

        stale_session = open_session_with_cookie(app, old_cookie.value)

        assert stale_session.is_revoked
        stale_session["next"] = "/protected"
        stale_response = save_session(app, stale_session)

        assert stale_response.headers.getlist("Set-Cookie") == []
        assert old_key not in redis.values
        assert new_key in redis.values


def test_revoked_session_can_be_recovered_for_sign_in() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    @app.get("/recover")
    def recover() -> str:
        recover_revoked_session(current_app, session)
        session["csrf_token"] = "token"
        return "ok"

    with app.test_client() as client:
        client.get("/authenticate")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        old_sid = session_id(app, old_cookie.value)
        old_key = session_key(app, old_sid)

        client.get("/sign-out")
        client.set_cookie("session", old_cookie.value)

        response = client.get("/recover")
        new_cookie = client.get_cookie("session")

        assert response.status_code == 200
        assert new_cookie is not None
        assert new_cookie.value != old_cookie.value
        new_key = session_key(app, session_id(app, new_cookie.value))
        assert new_key in redis.values
        assert old_key not in redis.values
        assert f"{old_key}:revoked" in redis.values


def test_loaded_session_write_is_rejected_if_logout_happens_during_save() -> None:
    redis = RevokeDuringSaveRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        authenticated_sid = session_id(app, authenticated_cookie.value)
        authenticated_key = session_key(app, authenticated_sid)

        delayed_session = open_session_with_cookie(app, authenticated_cookie.value)

        redis.arm_revocation(authenticated_key)
        delayed_session["next"] = "/protected"
        delayed_response = save_session(app, delayed_session)

        assert redis.revoked
        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert authenticated_key not in redis.values
        assert f"{authenticated_key}:revoked" in redis.values


def test_authenticated_session_uses_the_longer_ttl() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")

    assert redis.set_calls[-1]["ex"] == int(app.permanent_session_lifetime.total_seconds())


def test_logout_revokes_one_session_and_clears_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")
        cookie = client.get_cookie("session")
        assert cookie is not None
        store_key = session_key(app, session_id(app, cookie.value))

        response = client.get("/sign-out")

        assert response.status_code == 200
        assert store_key not in redis.values
        assert client.get_cookie("session") is None


def test_logout_clears_a_retained_revoked_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")
        cookie = client.get_cookie("session")
        assert cookie is not None
        store_key = session_key(app, session_id(app, cookie.value))

        client.get("/sign-out")
        client.set_cookie("session", cookie.value)

        response = client.get("/sign-out")

        assert response.status_code == 200
        assert client.get_cookie("session") is None
        assert f"{store_key}:revoked" in redis.values


def test_cookie_less_logout_does_not_create_a_revocation_marker() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/sign-out")

        assert response.status_code == 200
        assert not any(key.endswith(":revoked") for key in redis.values)
        assert not any(call["name"].endswith(":revoked") for call in redis.set_calls)
        assert client.get_cookie("session") is None


def test_regenerating_a_new_session_does_not_create_a_revocation_marker() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")

    assert not any(key.endswith(":revoked") for key in redis.values)
    assert not any(call["name"].endswith(":revoked") for call in redis.set_calls)


def test_revoked_cookie_cannot_restore_cached_authentication() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        client.get("/sign-out")

        client.set_cookie("session", authenticated_cookie.value)
        assert client.get("/auth-status").text == "anonymous"


def test_delayed_request_cannot_recreate_a_revoked_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        authenticated_sid = session_id(app, authenticated_cookie.value)
        authenticated_key = session_key(app, authenticated_sid)

        delayed_session = open_session_with_cookie(app, authenticated_cookie.value)

        client.get("/sign-out")
        delayed_session["next"] = "/protected"
        delayed_response = save_session(app, delayed_session)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert authenticated_key not in redis.values


def test_fallback_secret_reads_old_cookie_and_current_secret_signs_updates() -> None:
    redis = FakeRedis()
    old_app = make_app(redis, secret_key="old-secret")

    with old_app.test_client() as old_client:
        old_client.get("/set")
        old_cookie = old_client.get_cookie("session")

    assert old_cookie is not None
    new_app = make_app(redis, secret_key="new-secret", fallback_keys=["old-secret"])

    with new_app.test_client() as new_client:
        new_client.set_cookie("session", old_cookie.value)
        assert new_client.get("/get").text == "stored in valkey"
        assert new_client.get_cookie("session").value == old_cookie.value

        new_client.get("/set")
        new_cookie = new_client.get_cookie("session")
        assert new_cookie is not None
        assert new_cookie.value != old_cookie.value
        assert session_id(new_app, new_cookie.value)


def test_expired_session_gets_a_new_signed_cookie_for_a_csrf_form() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/csrf")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        redis.delete(session_key(app, session_id(app, old_cookie.value)))

        response = client.get("/csrf")
        new_cookie = client.get_cookie("session")
        assert response.status_code == 200
        assert new_cookie is not None
        assert new_cookie.value != old_cookie.value

        csrf_token = re.search(r'value="([^"]+)"', response.text)
        assert csrf_token is not None
        assert client.post("/csrf", data={"csrf_token": csrf_token.group(1)}).text == "submitted"


def test_tampered_signed_cookie_is_rejected() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None
        client.set_cookie("session", f"{cookie.value}tampered")

        response = client.get("/csrf")

        assert response.status_code == 200
        assert client.get_cookie("session").value != cookie.value


def test_cache_read_failure_is_not_converted_to_an_anonymous_writable_session() -> None:
    redis = RedisReadFailure()
    app = make_app(redis)
    app.testing = True

    with pytest.raises(RedisError, match="cache unavailable"):
        with app.test_client() as client:
            client.get("/set")
            client.get("/get")


def test_unit_tests_can_use_flasks_cookie_session_without_redis() -> None:
    app = Flask(__name__)
    app.secret_key = "test-secret"  # pragma: allowlist secret
    app.config["FLASK_ENV"] = Environment.UNIT_TEST
    configure_session(app, None)

    @app.get("/set")
    def set_value() -> str:
        session["value"] = "stored in cookie"
        return "ok"

    with app.test_client() as client:
        client.get("/set")
        assert isinstance(app.session_interface, SecureCookieSessionInterface)
        assert client.get_cookie("session") is not None


def test_non_unit_environment_requires_redis() -> None:
    app = Flask(__name__)
    app.config["FLASK_ENV"] = Environment.TEST

    with pytest.raises(RuntimeError, match="CACHE_URL must be configured"):
        configure_session(app, None)
