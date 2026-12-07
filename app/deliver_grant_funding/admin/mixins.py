from typing import Any

from flask import abort
from flask.typing import ResponseReturnValue

from app.common.auth.authorisation_helper import AuthorisationHelper
from app.common.auth.decorators import deliver_grant_funding_login_required
from app.common.data.interfaces.user import get_current_user
from app.common.data.models_user import User
from app.common.data.types import RoleEnum


def _is_sso() -> bool:
    user = get_current_user()
    return AuthorisationHelper.is_signed_in_with_sso() and AuthorisationHelper.has_internal_email_domain(user)


class _FlaskAdminAccessibleMixin:
    """Flask-Admin calls `is_accessible` both to guard a view and to decide whether to show its menu link, so that
    must stay a passive check. `inaccessible_callback` is only called when a request is being refused, so it requires
    the same checks actively, which logs the one that refused."""

    def _require_role(self, user: User) -> None:
        raise NotImplementedError

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        user = get_current_user()
        AuthorisationHelper.is_signed_in_with_sso.require()
        AuthorisationHelper.has_internal_email_domain.require(user)
        self._require_role(user)

        # Deny by default, should `is_accessible` and the required checks ever disagree
        return abort(403)


class FlaskAdminPlatformAdminAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_admin(get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        AuthorisationHelper.is_platform_admin.require(user)


class FlaskAdminPlatformAdminGrantLifecycleManagerAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return (
            AuthorisationHelper.has_platform_admin_role(RoleEnum.GRANT_LIFECYCLE_MANAGER, get_current_user())
            and _is_sso()
        )

    def _require_role(self, user: User) -> None:
        AuthorisationHelper.has_platform_admin_role.require(RoleEnum.GRANT_LIFECYCLE_MANAGER, user)


class FlaskAdminPlatformAdminDataAnalystAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.has_platform_admin_role(RoleEnum.DATA_ANALYST, get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        AuthorisationHelper.has_platform_admin_role.require(RoleEnum.DATA_ANALYST, user)


class FlaskAdminPlatformMemberAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_member(get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        AuthorisationHelper.is_platform_member.require(user)
