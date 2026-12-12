import hashlib
from datetime import timedelta
from re import search
from types import SimpleNamespace
from typing import cast

import pytest
from flask import Flask, Response, request, session
from flask_wtf import FlaskForm
from flask_wtf.csrf import CSRFProtect, generate_csrf
from redis.exceptions import RedisError
from wtforms import SubmitField

from app.config import Environment
from app.constants import SESSION_LOGOUT_REQUESTED, SESSION_NEW_ANONYMOUS_SESSION_REQUESTED
from app.extensions.session import RedisSession, RedisSessionInterface


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.set_calls: list[tuple[str, str, int | None, bool]] = []
        self.deleted_keys: list[str] = []

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str, *, ex: int | None = None, xx: bool = False, nx: bool = False) -> bool:
        if xx and key not in self.values:
            self.set_calls.append((key, value, ex, xx))
            return False
        if nx and key in self.values:
            self.set_calls.append((key, value, ex, xx))
            return False

        self.values[key] = value
        self.set_calls.append((key, value, ex, xx))
        return True

    def delete(self, key: str) -> int:
        deleted = int(key in self.values)
        self.values.pop(key, None)
        self.deleted_keys.append(key)
        return deleted


class RedisReadFailure(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.reads_available = False

    def get(self, key: str) -> str | None:
        if not self.reads_available:
            raise RedisError("cache unavailable")
        return super().get(key)


class RedisWriteFailure(FakeRedis):
    def set(self, key: str, value: str, *, ex: int | None = None, xx: bool = False, nx: bool = False) -> bool:
        raise RedisError("cache unavailable")


class RedisDeleteFailure(FakeRedis):
    def delete(self, key: str) -> int:
        raise RedisError("cache unavailable")


class CSRFSignInForm(FlaskForm):
    submit = SubmitField()


def csrf_sign_in():
    session[SESSION_NEW_ANONYMOUS_SESSION_REQUESTED] = True
    form = CSRFSignInForm()
    if form.validate_on_submit():
        session["flow"] = {"state": "state-from-csrf-sign-in"}
        return "signed in"
    return f'<form method="post"><input name="csrf_token" type="hidden" value="{generate_csrf()}"></form>'


def redis_session_interface(app: Flask) -> RedisSessionInterface:
    return cast(RedisSessionInterface, app.session_interface)


def cached_session_count(redis: FakeRedis) -> int:
    return sum(not key.endswith(":rotated") for key in redis.values)


def make_app(redis: FakeRedis, *, secret_key: str = "test-secret", fallback_keys: list[str] | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = secret_key  # pragma: allowlist secret
    app.config.update(
        SESSION_KEY_PREFIX="test-session:",
        SECRET_KEY_FALLBACKS=fallback_keys or [],
        SESSION_ANONYMOUS_LIFETIME_SECONDS=15 * 60,
        WTF_CSRF_ENABLED=True,
    )
    app.extensions["redis"] = SimpleNamespace(client=redis)
    app.session_interface = RedisSessionInterface()
    CSRFProtect(app)
    app.add_url_rule("/csrf-sign-in", view_func=csrf_sign_in, methods=["GET", "POST"])

    @app.get("/set")
    def set_session_value():
        session["value"] = "stored in valkey"
        return "ok"

    @app.get("/get")
    def get_session_value():
        return session.get("value", "missing")

    @app.get("/redirect")
    def redirect_with_session_value():
        session["flow"] = {"state": "state-from-login"}
        return "redirected", 302, {"Location": "/callback"}

    @app.get("/callback")
    def callback_with_session_value():
        flow = session.get("flow", {})
        return flow.get("state", "missing")

    @app.get("/clear")
    def clear_session():
        session.clear()
        return "ok"

    @app.get("/authenticate")
    def authenticate_session():
        session["_user_id"] = "user-id"
        return "ok"

    @app.get("/logout-and-update")
    def logout_and_update():
        session.pop("_user_id", None)
        session["next"] = "/"
        return "ok"

    @app.get("/sign-out")
    def sign_out():
        session[SESSION_LOGOUT_REQUESTED] = True
        session.pop("_user_id", None)
        return "ok"

    @app.get("/auth-status")
    def auth_status():
        return session.get("_user_id", "anonymous")

    @app.get("/revoke-and-update")
    def revoke_and_update():
        session["value"] = "updated after revocation"
        session_id = cast(RedisSession, session).session_id
        assert session_id is not None
        redis.delete(redis_session_interface(app)._key(app, session_id))
        return "ok"

    return app


def test_untouched_static_response_does_not_vary_on_cookies(tmp_path) -> None:
    static_file = tmp_path / "test.css"
    static_file.write_text("body {}")
    app = make_app(FakeRedis())
    app.static_folder = str(tmp_path)

    with app.test_client() as client:
        client.get("/set")
        response = client.get("/static/test.css")

    assert response.status_code == 200
    assert response.get_data() == b"body {}"
    assert response.headers.get("Vary") is None
    response.close()


def test_session_cookie_contains_only_an_opaque_id_and_payload_is_cached() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/set")
        cookie = client.get_cookie("session")

        assert response.status_code == 200
        assert cookie is not None
        assert cookie.value not in redis.set_calls[0][1]
        session_key = next(iter(redis.values))
        session_id = redis_session_interface(app)._serializer(app).loads(cookie.value)
        assert session_key == f"test-session:{hashlib.sha256(session_id.encode()).hexdigest()}"
        assert '"value":"stored in valkey"' in redis.values[session_key]
        assert redis.set_calls[0][2] == 15 * 60
        assert len(redis.set_calls) == 1

        response = client.get("/get")
        assert response.text == "stored in valkey"
        assert response.headers["Vary"] == "Cookie"


def test_clearing_session_removes_cached_payload_and_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None

        response = client.get("/clear")

        assert response.status_code == 200
        session_id = redis_session_interface(app)._serializer(app).loads(cookie.value)
        assert redis.deleted_keys == [f"test-session:{hashlib.sha256(session_id.encode()).hexdigest()}"]
        assert client.get_cookie("session") is None
        assert client.get("/get").text == "missing"


def test_fallback_signed_cookie_reads_and_writes_the_same_cached_payload() -> None:
    redis = FakeRedis()
    old_app = make_app(redis, secret_key="old-secret")

    with old_app.test_client() as old_client:
        old_client.get("/set")
        old_cookie = old_client.get_cookie("session")

    assert old_cookie is not None
    new_app = make_app(redis, secret_key="new-secret", fallback_keys=["old-secret"])

    with new_app.test_client() as new_client:
        new_client.set_cookie("session", old_cookie.value)

        response = new_client.get("/get")
        new_cookie = new_client.get_cookie("session")

        assert response.text == "stored in valkey"
        assert response.headers.getlist("Set-Cookie") == []
        assert new_cookie is not None
        assert new_cookie.value == old_cookie.value
        new_client.get("/set")
        new_client.get("/clear")

    session_id = redis_session_interface(old_app)._serializer(old_app).loads(old_cookie.value)
    expected_key = f"test-session:{hashlib.sha256(session_id.encode()).hexdigest()}"
    assert redis.set_calls[-1][0] == expected_key
    assert redis.deleted_keys[-1] == expected_key


def test_fallback_cookie_is_not_reissued_before_login_rotation() -> None:
    redis = FakeRedis()
    old_app = make_app(redis, secret_key="old-secret")

    with old_app.test_client() as old_client:
        old_client.get("/set")
        old_cookie = old_client.get_cookie("session")

    assert old_cookie is not None
    new_app = make_app(redis, secret_key="new-secret", fallback_keys=["old-secret"])

    with new_app.test_client() as client:
        client.set_cookie("session", old_cookie.value)

        with new_app.test_request_context("/", headers={"Cookie": f"session={old_cookie.value}"}):
            pending_session = new_app.session_interface.open_session(new_app, request)
        assert isinstance(pending_session, RedisSession)

        pending_response = Response()
        with new_app.test_request_context("/"):
            new_app.session_interface.save_session(new_app, pending_session, pending_response)

        assert pending_response.headers.getlist("Set-Cookie") == []

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        assert authenticated_cookie.value != old_cookie.value
        assert client.get("/auth-status").text == "user-id"


def test_authentication_rotates_session_id_and_invalidates_anonymous_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        old_cookie = client.get_cookie("session")
        assert old_cookie is not None
        old_session_id = redis_session_interface(app)._serializer(app).loads(old_cookie.value)
        old_key = f"test-session:{hashlib.sha256(old_session_id.encode()).hexdigest()}"

        client.get("/authenticate")
        new_cookie = client.get_cookie("session")

        assert new_cookie is not None
        assert new_cookie.value != old_cookie.value
        assert redis.set_calls[-1][2] == int(app.permanent_session_lifetime.total_seconds())
        assert old_key in redis.deleted_keys
        assert old_key not in redis.values

        client.set_cookie("session", old_cookie.value)
        assert client.get("/auth-status").text == "anonymous"

        client.set_cookie("session", new_cookie.value)
        assert client.get("/auth-status").text == "user-id"


def test_request_opened_after_login_does_not_replace_the_authenticated_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            stale_session = app.session_interface.open_session(app, request)
        assert isinstance(stale_session, RedisSession)
        assert stale_session.stale_session is True
        assert stale_session.session_id is not None
        stale_session["next"] = "/protected"

        stale_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, stale_session, stale_response)

        assert stale_response.headers.getlist("Set-Cookie") == []
        assert client.get_cookie("session").value == authenticated_cookie.value
        assert client.get("/auth-status").text == "user-id"


def test_fresh_login_can_replace_a_stale_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None
        anonymous_session_id = redis_session_interface(app)._serializer(app).loads(anonymous_cookie.value)
        redis.delete(redis_session_interface(app)._key(app, anonymous_session_id))

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            stale_session = app.session_interface.open_session(app, request)
        assert isinstance(stale_session, RedisSession)
        assert stale_session.rotated_session is False
        stale_session["_user_id"] = "fresh-user"
        stale_session["_fresh"] = True

        fresh_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, stale_session, fresh_response)

        assert fresh_response.headers.getlist("Set-Cookie")
        assert redis.set_calls[-1][3] is False
        assert len(redis.values) == 2


def test_expired_anonymous_session_can_restart_a_csrf_protected_sign_in() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        expired_cookie = client.get_cookie("session")
        assert expired_cookie is not None
        expired_session_id = redis_session_interface(app)._serializer(app).loads(expired_cookie.value)
        expired_key = redis_session_interface(app)._key(app, expired_session_id)
        redis.delete(expired_key)

        get_response = client.get("/csrf-sign-in")
        new_cookie = client.get_cookie("session")
        csrf_token = search(r'name="csrf_token" type="hidden" value="([^"]+)"', get_response.text)

        assert get_response.status_code == 200
        assert new_cookie is not None
        assert new_cookie.value != expired_cookie.value
        assert csrf_token is not None
        assert redis.set_calls[-1][3] is False

        post_response = client.post("/csrf-sign-in", data={"csrf_token": csrf_token.group(1)})

        assert post_response.status_code == 200
        assert post_response.text == "signed in"
        assert client.get("/callback").text == "state-from-csrf-sign-in"


def test_pending_sign_in_does_not_replace_cookie_after_login_rotation() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            pending_sign_in = app.session_interface.open_session(app, request)
        assert isinstance(pending_sign_in, RedisSession)
        pending_sign_in[SESSION_NEW_ANONYMOUS_SESSION_REQUESTED] = True
        pending_sign_in["csrf_token"] = "pending-csrf-token"

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        pending_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, pending_sign_in, pending_response)

        assert pending_response.headers.getlist("Set-Cookie") == []
        assert redis.set_calls[-1][3] is True
        assert cached_session_count(redis) == 1
        current_cookie = client.get_cookie("session")
        assert current_cookie is not None
        assert current_cookie.value == authenticated_cookie.value
        assert client.get("/auth-status").text == "user-id"


def test_sign_in_request_opened_after_login_cannot_restart_a_rotated_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        with app.test_request_context("/csrf-sign-in", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            queued_sign_in = app.session_interface.open_session(app, request)
        assert isinstance(queued_sign_in, RedisSession)
        assert queued_sign_in.rotated_session is True
        queued_sign_in[SESSION_NEW_ANONYMOUS_SESSION_REQUESTED] = True
        queued_sign_in["csrf_token"] = "queued-csrf-token"

        queued_response = Response()
        with app.test_request_context("/csrf-sign-in"):
            app.session_interface.save_session(app, queued_sign_in, queued_response)

        assert queued_response.headers.getlist("Set-Cookie") == []
        current_cookie = client.get_cookie("session")
        assert current_cookie is not None
        assert current_cookie.value == authenticated_cookie.value
        assert client.get("/auth-status").text == "user-id"
        assert cached_session_count(redis) == 1


def test_stale_request_does_not_delete_cookie_issued_by_login() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            stale_session = app.session_interface.open_session(app, request)
        assert isinstance(stale_session, RedisSession)
        stale_session["value"] = "stale update"

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        assert authenticated_cookie.value != anonymous_cookie.value

        stale_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, stale_session, stale_response)

        assert redis.set_calls[-1][3] is True
        assert stale_response.headers.getlist("Set-Cookie") == []
        assert client.get("/auth-status").text == "user-id"


def test_cache_update_does_not_reissue_cookie_before_login_rotation() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            ordinary_session = app.session_interface.open_session(app, request)
        assert isinstance(ordinary_session, RedisSession)
        ordinary_session["value"] = "updated by an ordinary request"

        ordinary_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, ordinary_session, ordinary_response)

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        assert authenticated_cookie.value != anonymous_cookie.value

        assert ordinary_response.headers.getlist("Set-Cookie") == []
        assert client.get("/auth-status").text == "user-id"


def test_stale_clear_does_not_delete_cookie_issued_by_login() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            stale_session = app.session_interface.open_session(app, request)
        assert isinstance(stale_session, RedisSession)
        stale_session.clear()

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        stale_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, stale_session, stale_response)

        assert stale_response.headers.getlist("Set-Cookie") == []
        assert client.get_cookie("session").value == authenticated_cookie.value
        assert client.get("/auth-status").text == "user-id"


def test_delayed_login_does_not_recreate_a_revoked_session() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        anonymous_cookie = client.get_cookie("session")
        assert anonymous_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={anonymous_cookie.value}"}):
            delayed_login = app.session_interface.open_session(app, request)
        assert isinstance(delayed_login, RedisSession)
        delayed_login["_user_id"] = "user-id"
        delayed_login["_fresh"] = True

        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        delayed_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, delayed_login, delayed_response)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert client.get_cookie("session").value == authenticated_cookie.value
        assert client.get("/auth-status").text == "user-id"
        assert cached_session_count(redis) == 1


def test_cache_read_failure_is_treated_as_anonymous_and_does_not_break_error_handling() -> None:
    redis = RedisReadFailure()
    app = make_app(redis)

    @app.get("/error")
    def raise_error():
        raise RuntimeError("test error")

    @app.errorhandler(500)
    def handle_error(error):
        session.get("_user_id")
        return "handled", 500

    with app.test_client() as client:
        client.set_cookie("session", redis_session_interface(app)._cookie_value(app, "session-id"))

        response = client.get("/error")

        assert response.status_code == 500
        assert response.text == "handled"
        assert client.get_cookie("session") is not None


def test_logout_during_cache_outage_revokes_session_and_cookie_after_recovery() -> None:
    redis = RedisReadFailure()
    redis.reads_available = True
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        authenticated_session_id = redis_session_interface(app)._serializer(app).loads(authenticated_cookie.value)
        authenticated_key = f"test-session:{hashlib.sha256(authenticated_session_id.encode()).hexdigest()}"

        redis.reads_available = False
        response = client.get("/sign-out")

        assert response.status_code == 200
        assert client.get_cookie("session") is None
        assert authenticated_key not in redis.values

        redis.reads_available = True
        client.set_cookie("session", authenticated_cookie.value)
        assert client.get("/auth-status").text == "anonymous"


def test_logout_during_cache_outage_preserves_cookie_if_session_was_already_revoked() -> None:
    redis = RedisReadFailure()
    redis.reads_available = True
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        session_id = redis_session_interface(app)._serializer(app).loads(authenticated_cookie.value)
        session_key = f"test-session:{hashlib.sha256(session_id.encode()).hexdigest()}"
        redis.delete(session_key)

        redis.reads_available = False
        response = client.get("/sign-out")

        assert response.status_code == 200
        assert response.headers.getlist("Set-Cookie") == []
        assert client.get_cookie("session").value == authenticated_cookie.value


def test_cache_write_failure_does_not_escape_the_request() -> None:
    redis = RedisWriteFailure()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/set")

        assert response.status_code == 200
        assert client.get_cookie("session") is None


def test_cache_delete_failure_does_not_escape_the_request() -> None:
    redis = RedisDeleteFailure()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")

        response = client.get("/clear")

        assert response.status_code == 200
        assert client.get_cookie("session") is None


def test_cache_delete_failure_during_rotation_clears_cookie() -> None:
    redis = RedisDeleteFailure()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")

        response = client.get("/authenticate")

        assert response.status_code == 200
        assert client.get_cookie("session") is None


def test_logout_rotates_session_id_and_stale_request_cannot_restore_authentication() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        authenticated_session_id = redis_session_interface(app)._serializer(app).loads(authenticated_cookie.value)
        authenticated_key = f"test-session:{hashlib.sha256(authenticated_session_id.encode()).hexdigest()}"

        with app.test_request_context("/", headers={"Cookie": f"session={authenticated_cookie.value}"}):
            stale_session = app.session_interface.open_session(app, request)
        assert isinstance(stale_session, RedisSession)
        stale_session["value"] = "stale update"

        client.get("/logout-and-update")
        new_cookie = client.get_cookie("session")
        assert new_cookie is not None
        assert new_cookie.value != authenticated_cookie.value
        assert authenticated_key not in redis.values

        with app.test_request_context("/"):
            app.session_interface.save_session(app, stale_session, Response())

        assert authenticated_key not in redis.values
        assert client.get("/auth-status").text == "anonymous"


def test_delayed_logout_does_not_overwrite_a_newer_login_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None

        with app.test_request_context("/", headers={"Cookie": f"session={authenticated_cookie.value}"}):
            delayed_logout = app.session_interface.open_session(app, request)
        assert isinstance(delayed_logout, RedisSession)
        delayed_logout.pop("_user_id")

        client.get("/logout-and-update")
        client.get("/authenticate")
        newer_login_cookie = client.get_cookie("session")
        assert newer_login_cookie is not None

        delayed_response = Response()
        with app.test_request_context("/"):
            app.session_interface.save_session(app, delayed_logout, delayed_response)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert client.get_cookie("session").value == newer_login_cookie.value
        assert client.get("/auth-status").text == "user-id"
        assert cached_session_count(redis) == 1


def test_revoked_authenticated_session_is_not_recreated_when_updated() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        client.get("/authenticate")
        authenticated_cookie = client.get_cookie("session")
        assert authenticated_cookie is not None
        authenticated_session_id = redis_session_interface(app)._serializer(app).loads(authenticated_cookie.value)
        authenticated_key = f"test-session:{hashlib.sha256(authenticated_session_id.encode()).hexdigest()}"

        assert client.get("/revoke-and-update").status_code == 200
        assert authenticated_key not in redis.values
        assert redis.set_calls[-1][3] is True

        assert client.get("/auth-status").text == "anonymous"


def test_permanent_session_refresh_reapplies_cache_ttl() -> None:
    redis = FakeRedis()
    app = make_app(redis)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=1)

    with app.test_client() as client:
        client.get("/set")
        with client.session_transaction() as flask_session:
            flask_session.permanent = True

        set_calls_before_refresh = len(redis.set_calls)
        response = client.get("/get")

    assert len(redis.set_calls) == set_calls_before_refresh + 1
    assert redis.set_calls[-1][2] == 60 * 60
    assert response.headers.getlist("Set-Cookie")


def test_session_flow_survives_redirect_to_callback() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/redirect")

        assert response.status_code == 302
        assert client.get(response.location).text == "state-from-login"


def test_tampered_session_cookie_is_rejected() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None

        client.set_cookie("session", f"{cookie.value}tampered")

        assert client.get("/get").text == "missing"


def test_unit_test_environment_falls_back_to_cookies_without_cache() -> None:
    app = make_app(FakeRedis())
    app.config["FLASK_ENV"] = Environment.UNIT_TEST
    app.extensions["redis"].client = None

    with app.test_client() as client:
        assert client.get("/set").status_code == 200
        assert client.get("/get").text == "stored in valkey"


def test_testing_flag_does_not_enable_cookie_fallback() -> None:
    app = make_app(FakeRedis())
    app.testing = True
    app.config["FLASK_ENV"] = Environment.PROD
    app.extensions["redis"].client = None

    with app.test_client() as client:
        with pytest.raises(RuntimeError, match="CACHE_URL must be configured"):
            client.get("/set")
