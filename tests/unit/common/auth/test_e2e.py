from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from flask import Flask, session
from flask_login import LoginManager, UserMixin

from app.common.auth.e2e import register_e2e_session_bootstrap
from app.common.data import interfaces
from app.config import Environment
from app.extensions import auto_commit_after_request, register_signals


class E2ETestUser(UserMixin):
    def __init__(self, user_id):
        self.id = user_id


def make_app(*, basic_auth: bool = True) -> Flask:
    app = Flask(__name__)
    app.secret_key = "test-secret"  # pragma: allowlist secret
    app.config.update(
        FLASK_ENV=Environment.TEST,
        BASIC_AUTH_ENABLED=basic_auth,
        E2E_SSO_PLATFORM_ADMIN_USER_ID=uuid4(),
        E2E_SSO_GRANT_TEAM_MEMBER_USER_ID=uuid4(),
    )
    auto_commit_after_request.init_app(app)
    register_signals(app)
    login_manager = LoginManager(app)
    login_manager.user_loader(lambda _: None)

    @app.get("/who-am-i")
    def who_am_i() -> str:
        return f"{session.get('_user_id')}:{session.get('auth')}"

    register_e2e_session_bootstrap(app, enabled=True)
    return app


def mock_db_session(monkeypatch):
    commit = Mock()
    rollback = Mock()
    monkeypatch.setattr(
        auto_commit_after_request,
        "_db",
        SimpleNamespace(session=SimpleNamespace(commit=commit, rollback=rollback)),
    )
    return commit


def test_bootstrap_login_uses_the_configured_user_and_session(monkeypatch):
    app = make_app()
    commit = mock_db_session(monkeypatch)
    user = E2ETestUser(app.config["E2E_SSO_PLATFORM_ADMIN_USER_ID"])
    monkeypatch.setattr(interfaces.user, "get_user", lambda user_id: user if user_id == user.id else None)
    last_login = Mock(side_effect=lambda logged_in_user: setattr(logged_in_user, "last_logged_in_at_utc", object()))
    monkeypatch.setattr(interfaces.user, "set_user_last_logged_in_at_utc", last_login)

    with app.test_client() as client:
        response = client.post(
            "/_e2e/session",
            json={"user_type": "platform_admin"},
        )

        assert response.status_code == 204
        assert client.get("/who-am-i").data.decode() == f"{user.id}:sso"
        last_login.assert_called_once_with(user)
        commit.assert_called_once_with()


def test_bootstrap_login_rejects_invalid_request_and_user_type(monkeypatch):
    app = make_app()
    mock_db_session(monkeypatch)
    monkeypatch.setattr(interfaces.user, "get_user", lambda _: E2ETestUser(uuid4()))

    with app.test_client() as client:
        assert client.post("/_e2e/session", json={}).status_code == 404
        assert client.post("/_e2e/session", json={"user_type": "other_user"}).status_code == 404


def test_bootstrap_login_is_not_registered_without_explicit_enablement():
    app = Flask(__name__)
    app.secret_key = "test-secret"  # pragma: allowlist secret
    app.config.update(
        FLASK_ENV=Environment.PROD,
        BASIC_AUTH_ENABLED=True,
        E2E_SSO_PLATFORM_ADMIN_USER_ID=uuid4(),
        E2E_SSO_GRANT_TEAM_MEMBER_USER_ID=uuid4(),
    )

    register_e2e_session_bootstrap(app, enabled=False)

    assert "/_e2e/session" not in {rule.rule for rule in app.url_map.iter_rules()}


def test_bootstrap_login_is_not_registered_without_basic_auth():
    app = make_app(basic_auth=False)

    register_e2e_session_bootstrap(app, enabled=True)

    assert "/_e2e/session" not in {rule.rule for rule in app.url_map.iter_rules()}


def test_bootstrap_login_rejects_a_missing_user(monkeypatch):
    app = make_app()
    mock_db_session(monkeypatch)
    monkeypatch.setattr(interfaces.user, "get_user", lambda _: None)

    with app.test_client() as client:
        response = client.post(
            "/_e2e/session",
            json={"user_type": "platform_admin"},
        )

    assert response.status_code == 503
