from collections.abc import Generator
from pathlib import Path
from time import monotonic, sleep

import pytest
import yaml
from flask import Flask, Response, current_app, request, session
from redis import Redis
from redis.exceptions import ConnectionError, RedisError
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.extensions.session import RedisSessionInterface, configure_session, revoke_session


def _redis_image_from_compose() -> str:
    compose = yaml.safe_load((Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text())
    return compose["services"]["valkey"]["image"]


@pytest.fixture(scope="session")
def redis_container_client() -> Generator[Redis]:
    container = (
        DockerContainer(_redis_image_from_compose())
        .with_exposed_ports(6379)
        .waiting_for(LogMessageWaitStrategy("Ready to accept connections"))
    )
    container.start()

    client = Redis(
        host=container.get_container_host_ip(),
        port=int(container.get_exposed_port(6379)),
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    yield client

    client.close()
    container.stop()


@pytest.fixture
def real_session_app(redis_container_client: Redis) -> Generator[Flask]:
    redis_container_client.flushdb()

    app = Flask(__name__)
    app.secret_key = "test-secret"  # pragma: allowlist secret
    app.config.update(
        SESSION_ANONYMOUS_LIFETIME_SECONDS=2,
        SESSION_COOKIE_SECURE=False,
        SESSION_ID_LENGTH=32,
        SESSION_KEY_PREFIX="integration-session:",
        SESSION_PERMANENT=False,
        SESSION_REFRESH_EACH_REQUEST=False,
        SESSION_USE_SIGNER=True,
    )
    configure_session(app, redis_container_client)

    @app.get("/set")
    def set_value() -> str:
        session["value"] = "created"
        return "ok"

    @app.get("/update")
    def update_value() -> str:
        session["value"] = "updated"
        return "ok"

    @app.get("/sign-out")
    def sign_out() -> str:
        revoke_session(current_app, session)
        return "ok"

    try:
        yield app
    finally:
        redis_container_client.flushdb()


def _session_store_key(app: Flask, cookie_value: str) -> str:
    interface = app.session_interface
    assert isinstance(interface, RedisSessionInterface)
    return interface._get_store_id(interface._unsign(app, cookie_value))


def _open_delayed_session(app: Flask, cookie_value: str):
    with app.test_request_context("/", headers={"Cookie": f"session={cookie_value}"}):
        return app.session_interface.open_session(app, request)


def _save_session(app: Flask, current_session) -> Response:
    response = Response()
    with app.test_request_context("/"):
        app.session_interface.save_session(app, current_session, response)
    return response


@pytest.fixture
def valkey_auth_client(app: Flask, anonymous_client, redis_container_client: Redis) -> Generator:
    redis_container_client.flushdb()
    previous_session_interface = app.session_interface
    configure_session(app, redis_container_client)

    try:
        yield anonymous_client
    finally:
        app.session_interface = previous_session_interface
        redis_container_client.flushdb()


class TestSessionWithValkey:
    def test_session_creation_uses_valkey(self, real_session_app: Flask, redis_container_client: Redis) -> None:
        with real_session_app.test_client() as client:
            response = client.get("/set")
            cookie = client.get_cookie("session")

        assert response.status_code == 200
        assert cookie is not None
        store_key = _session_store_key(real_session_app, cookie.value)
        assert redis_container_client.exists(store_key) == 1
        stored_value = redis_container_client.get(store_key)
        assert isinstance(stored_value, bytes)
        assert b"created" in stored_value

    def test_existing_session_update_uses_valkey(self, real_session_app: Flask, redis_container_client: Redis) -> None:
        with real_session_app.test_client() as client:
            client.get("/set")
            cookie = client.get_cookie("session")
            assert cookie is not None
            store_key = _session_store_key(real_session_app, cookie.value)

            client.get("/update")

        assert redis_container_client.exists(store_key) == 1
        stored_value = redis_container_client.get(store_key)
        assert isinstance(stored_value, bytes)
        assert b"updated" in stored_value

    @pytest.mark.fail_slow("3000ms")
    def test_session_payload_expires_in_valkey(self, real_session_app: Flask, redis_container_client: Redis) -> None:
        with real_session_app.test_client() as client:
            client.get("/set")
            cookie = client.get_cookie("session")
            assert cookie is not None

        store_key = _session_store_key(real_session_app, cookie.value)
        assert 0 < redis_container_client.ttl(store_key) <= 2

        deadline = monotonic() + 5
        while redis_container_client.exists(store_key):
            if monotonic() >= deadline:
                pytest.fail("session payload did not expire")
            sleep(0.1)

    def test_deleted_loaded_session_cannot_be_written(
        self, real_session_app: Flask, redis_container_client: Redis
    ) -> None:
        with real_session_app.test_client() as client:
            client.get("/set")
            cookie = client.get_cookie("session")
            assert cookie is not None

        store_key = _session_store_key(real_session_app, cookie.value)
        delayed_session = _open_delayed_session(real_session_app, cookie.value)
        redis_container_client.delete(store_key)
        delayed_session["late_write"] = True

        delayed_response = _save_session(real_session_app, delayed_session)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert redis_container_client.exists(store_key) == 0

    def test_revoked_loaded_session_cannot_be_written(
        self, real_session_app: Flask, redis_container_client: Redis
    ) -> None:
        with real_session_app.test_client() as client:
            client.get("/set")
            cookie = client.get_cookie("session")
            assert cookie is not None

        store_key = _session_store_key(real_session_app, cookie.value)
        delayed_session = _open_delayed_session(real_session_app, cookie.value)

        with real_session_app.test_client() as logout_client:
            logout_client.set_cookie("session", cookie.value)
            logout_client.get("/sign-out")

        delayed_session["late_write"] = True
        delayed_response = _save_session(real_session_app, delayed_session)

        assert delayed_response.headers.getlist("Set-Cookie") == []
        assert redis_container_client.exists(store_key) == 0
        assert redis_container_client.exists(f"{store_key}:revoked") == 1


class TestAuthenticationWithValkey:
    def test_login_rotates_session_and_logout_rejects_cookie_replay(
        self, app: Flask, valkey_auth_client, redis_container_client: Redis, factories
    ) -> None:
        magic_link = factories.magic_link.create(redirect_to_path="/")

        with valkey_auth_client.session_transaction() as current_session:
            current_session["before_login"] = True

        old_cookie = valkey_auth_client.get_cookie("session", domain="funding.communities.gov.localhost")
        assert old_cookie is not None
        old_store_key = _session_store_key(app, old_cookie.value)

        response = valkey_auth_client.post(
            f"/sign-in/{magic_link.code}",
            json={"submit": "yes"},
        )

        authenticated_cookie = valkey_auth_client.get_cookie("session", domain="funding.communities.gov.localhost")
        assert response.status_code == 302
        assert authenticated_cookie is not None
        assert authenticated_cookie.value != old_cookie.value
        assert redis_container_client.exists(old_store_key) == 0
        assert redis_container_client.exists(f"{old_store_key}:revoked") == 1

        authenticated_store_key = _session_store_key(app, authenticated_cookie.value)
        valkey_auth_client.get("/sign-out")
        assert valkey_auth_client.get_cookie("session", domain="funding.communities.gov.localhost") is None
        assert redis_container_client.exists(authenticated_store_key) == 0
        assert redis_container_client.exists(f"{authenticated_store_key}:revoked") == 1

        valkey_auth_client.set_cookie("session", authenticated_cookie.value, domain="funding.communities.gov.localhost")
        replay_response = valkey_auth_client.get("/request-a-link-to-sign-in")

        assert replay_response.status_code == 200
        assert b"Sign in" in replay_response.data


class TestHealthcheck:
    def test_session_cache_outage_returns_the_normal_error_page(
        self, app, anonymous_client, mocker, monkeypatch
    ) -> None:
        redis_client = mocker.Mock(spec=Redis)
        redis_client.get.side_effect = RedisError("session cache unavailable")
        session_interface = RedisSessionInterface(app, redis_client)
        mocker.patch.object(app, "session_interface", session_interface)
        monkeypatch.setitem(app.config, "TESTING", False)
        monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)

        cookie_value = session_interface._sign(app, "outage-session")
        anonymous_client.set_cookie(
            app.config["SESSION_COOKIE_NAME"], cookie_value, domain="funding.communities.gov.localhost"
        )
        response = anonymous_client.get("/healthcheck")

        assert response.status_code == 500
        assert "Sorry, there is a problem with the service" in response.get_data(as_text=True)
        assert app.config["SERVICE_DESK_URL"] in response.get_data(as_text=True)
        assert response.headers.getlist("Set-Cookie") == []

    def test_healthcheck_without_redis_configuration(self, app, anonymous_client) -> None:
        assert app.extensions["redis"].client is None

        response = anonymous_client.get("/healthcheck")
        assert response.status_code == 200
        assert response.get_data(as_text=True) == "OK"

    def test_healthcheck_with_redis(self, app, anonymous_client, mocker) -> None:
        redis_client = mocker.Mock()
        redis_client.ping.return_value = True
        mocker.patch.object(app.extensions["redis"], "client", redis_client)

        response = anonymous_client.get("/healthcheck/db")

        assert response.status_code == 200
        assert response.json["cache"] == "OK"
        redis_client.ping.assert_called_once_with()

    def test_healthcheck_with_real_redis(self, app, anonymous_client, mocker, redis_container_client) -> None:
        mocker.patch.object(app.extensions["redis"], "client", redis_container_client)

        response = anonymous_client.get("/healthcheck/db")

        assert response.status_code == 200
        assert response.json["cache"] == "OK"

    def test_healthcheck_returns_error_when_redis_is_unavailable(self, app, anonymous_client, mocker, caplog) -> None:
        redis_client = mocker.Mock()
        redis_client.ping.side_effect = ConnectionError("connection unavailable")
        mocker.patch.object(app.extensions["redis"], "client", redis_client)

        response = anonymous_client.get("/healthcheck")
        assert response.status_code == 200
        assert response.get_data(as_text=True) == "OK"

        with caplog.at_level("ERROR", logger=app.logger.name):
            db_response = anonymous_client.get("/healthcheck/db")

        assert db_response.status_code == 200
        assert db_response.json["cache"] == "ERROR"
        assert "connection unavailable" not in db_response.get_data(as_text=True)
        assert any("Cache healthcheck error" in message for message in caplog.messages)

    def test_db_healthcheck_current_revision_without_redis(self, anonymous_client) -> None:
        response = anonymous_client.get("/healthcheck/db")
        assert response.status_code == 200
        assert response.json["cache"] == "NOT_CONFIGURED"

        version = response.json["db"]
        assert version.split("_")[0].isdigit()

    def test_db_healthcheck_current_revision_logs_unexpected_exception(self, app, anonymous_client, mocker, caplog):
        engine = app.extensions["sqlalchemy"].engine
        mocker.patch.object(engine, "connect", side_effect=ValueError("unexpected!"))

        with caplog.at_level("ERROR", logger=app.logger.name):
            response = anonymous_client.get("/healthcheck/db")

        assert response.status_code == 200
        assert response.json["db"] == "ERROR"

        # Assert the error message and exception are in the logs
        assert any("Database healthcheck error" in m for m in caplog.messages)
        assert any("unexpected!" in r for r in caplog.text.splitlines())
