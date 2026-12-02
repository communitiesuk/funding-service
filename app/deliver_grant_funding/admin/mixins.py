from typing import Any

from flask import abort, current_app, session
from flask.typing import ResponseReturnValue

from app.common.auth.access_refusal import AccessRefusalReason
from app.common.auth.authorisation_helper import AuthorisationHelper
from app.common.auth.decorators import deliver_grant_funding_login_required
from app.common.data.interfaces.user import get_current_user
from app.common.data.types import AuthMethodEnum, RoleEnum


def _sso_refusal_reason() -> AccessRefusalReason | None:
    if session.get("auth") != AuthMethodEnum.SSO:
        return AccessRefusalReason.NOT_SSO_SESSION
    if not get_current_user().email.endswith(current_app.config["INTERNAL_DOMAINS"]):
        return AccessRefusalReason.NOT_INTERNAL_DOMAIN
    return None


def _is_sso() -> bool:
    return _sso_refusal_reason() is None


class FlaskAdminPlatformAdminAccessibleMixin:
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_admin(get_current_user()) and _is_sso()

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        return abort(403, description=_sso_refusal_reason() or AccessRefusalReason.NOT_PLATFORM_ADMIN)


class FlaskAdminPlatformAdminGrantLifecycleManagerAccessibleMixin:
    def is_accessible(self) -> bool:
        return (
            AuthorisationHelper.has_platform_admin_role(RoleEnum.GRANT_LIFECYCLE_MANAGER, get_current_user())
            and _is_sso()
        )

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        return abort(403, description=_sso_refusal_reason() or AccessRefusalReason.NOT_GRANT_LIFECYCLE_MANAGER)


class FlaskAdminPlatformAdminDataAnalystAccessibleMixin:
    def is_accessible(self) -> bool:
        return AuthorisationHelper.has_platform_admin_role(RoleEnum.DATA_ANALYST, get_current_user()) and _is_sso()

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        return abort(403, description=_sso_refusal_reason() or AccessRefusalReason.NOT_DATA_ANALYST)


class FlaskAdminPlatformMemberAccessibleMixin:
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_member(get_current_user()) and _is_sso()

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        return abort(403, description=_sso_refusal_reason() or AccessRefusalReason.NOT_PLATFORM_MEMBER)
