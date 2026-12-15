from typing import Any

from flask import Blueprint, Flask, Response, abort, current_app, request, session
from flask_login import current_user, login_user

from app.common.data import interfaces
from app.common.data.types import AuthMethodEnum
from app.extensions import auto_commit_after_request
from app.extensions.session import regenerate_session

_USER_ID_CONFIG = {
    "platform_admin": "E2E_SSO_PLATFORM_ADMIN_USER_ID",
    "grant_team_member": "E2E_SSO_GRANT_TEAM_MEMBER_USER_ID",
}


def register_e2e_session_bootstrap(app: Flask, *, enabled: bool) -> None:
    """Register the E2E login route when the deployment explicitly supports it."""
    if not enabled:
        return

    user_ids = [app.config.get(config_key) for config_key in _USER_ID_CONFIG.values()]
    if not app.config.get("BASIC_AUTH_ENABLED") or any(user_id is None for user_id in user_ids):
        return

    blueprint = Blueprint("e2e_auth", __name__)

    @blueprint.post("/_e2e/session")
    @auto_commit_after_request
    def create_e2e_session() -> Response:
        body: Any = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"user_type"}:
            abort(404)

        user_type = body["user_type"]
        if not isinstance(user_type, str) or user_type not in _USER_ID_CONFIG:
            abort(404)

        if current_user.is_authenticated:
            abort(409)

        user = interfaces.user.get_user(current_app.config[_USER_ID_CONFIG[user_type]])
        if user is None:
            abort(503)

        session.clear()
        regenerate_session(current_app, session)
        if not login_user(user, fresh=True):
            abort(503)
        session["auth"] = AuthMethodEnum.SSO

        response = Response(status=204)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.register_blueprint(blueprint)
