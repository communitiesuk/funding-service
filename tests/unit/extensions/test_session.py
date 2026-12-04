from types import SimpleNamespace
from typing import cast

from flask import Flask, session

from app.config import Environment
from app.extensions.session import RedisSessionInterface


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.set_calls: list[tuple[str, str]] = []
        self.deleted_keys: list[str] = []

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        self.values[key] = value
        self.set_calls.append((key, value))

    def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.deleted_keys.append(key)

    def scan_iter(self, match: str):
        prefix = match.removesuffix("*")
        return (key for key in self.values if key.startswith(prefix))


def make_app(redis: FakeRedis) -> Flask:
    app = Flask(__name__)
    app.secret_key = "test-secret"  # pragma: allowlist secret
    app.config.update(SESSION_KEY_PREFIX="test-session:")
    app.extensions["redis"] = SimpleNamespace(client=redis)
    app.session_interface = RedisSessionInterface()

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

    return app


def test_session_cookie_contains_only_an_opaque_id_and_payload_is_cached() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/set")
        cookie = client.get_cookie("session")

        assert response.status_code == 200
        assert cookie is not None
        assert cookie.value not in redis.set_calls[0][1]
        assert set(redis.values) == {f"test-session:{cookie.value}"}
        assert '"value":"stored in valkey"' in redis.values[f"test-session:{cookie.value}"]
        assert len(redis.set_calls) == 1

        assert client.get("/get").text == "stored in valkey"


def test_clearing_session_removes_cached_payload_and_cookie() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None

        response = client.get("/clear")

        assert response.status_code == 200
        assert redis.deleted_keys == [f"test-session:{cookie.value}"]
        assert client.get_cookie("session") is None
        assert client.get("/get").text == "missing"


def test_session_flow_survives_redirect_to_callback() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        response = client.get("/redirect")

        assert response.status_code == 302
        assert client.get(response.location).text == "state-from-login"


def test_unit_test_environment_falls_back_to_cookies_without_cache() -> None:
    app = make_app(FakeRedis())
    app.config["FLASK_ENV"] = Environment.UNIT_TEST
    app.extensions["redis"].client = None

    with app.test_client() as client:
        assert client.get("/set").status_code == 200
        assert client.get("/get").text == "stored in valkey"


def test_sessions_can_be_listed_and_revoked() -> None:
    redis = FakeRedis()
    app = make_app(redis)

    with app.test_client() as client:
        client.get("/set")
        cookie = client.get_cookie("session")
        assert cookie is not None

        session_interface = cast(RedisSessionInterface, app.session_interface)
        sessions = session_interface.list_sessions(app)

        assert len(sessions) == 0

        with client.session_transaction() as flask_session:
            flask_session["_user_id"] = "user-id"

        sessions = session_interface.list_sessions(app)
        assert [stored.session_id for stored in sessions] == [cookie.value]
        assert sessions[0].user_id == "user-id"

        session_interface.revoke_session(app, cookie.value)
        assert redis.values == {}
