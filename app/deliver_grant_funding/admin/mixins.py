from typing import Any

from flask import abort
from flask.typing import ResponseReturnValue

from app.common.auth.authorisation_helper import AuthorisationHelper, authorise
from app.common.auth.decorators import deliver_grant_funding_login_required
from app.common.data.interfaces.user import get_current_user
from app.common.data.models_user import User
from app.common.data.types import RoleEnum


def _is_sso() -> bool:
    user = get_current_user()
    return AuthorisationHelper.is_signed_in_with_sso() and AuthorisationHelper.has_internal_email_domain(user)


class _FlaskAdminAccessibleMixin:
    """`is_accessible` must not log: Flask-Admin calls it to guard a view and also to choose which menu links to show,
    so it runs on pages the user is allowed to see. `inaccessible_callback` runs only after `is_accessible` has
    returned False, so it repeats the same checks through `authorise`, which logs the one that failed.

    Subclasses implement `is_accessible` and `_require_role` with the same role check."""

    def _require_role(self, user: User) -> None:
        raise NotImplementedError

    @deliver_grant_funding_login_required
    def inaccessible_callback(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        user = get_current_user()
        authorise(AuthorisationHelper.is_signed_in_with_sso)
        authorise(AuthorisationHelper.has_internal_email_domain, user)
        self._require_role(user)

        # Only reached if every check above passed although `is_accessible` returned False; refuse anyway
        return abort(403)


class FlaskAdminPlatformAdminAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_admin(get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        authorise(AuthorisationHelper.is_platform_admin, user)


class FlaskAdminPlatformAdminGrantLifecycleManagerAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return (
            AuthorisationHelper.has_platform_admin_role(RoleEnum.GRANT_LIFECYCLE_MANAGER, get_current_user())
            and _is_sso()
        )

    def _require_role(self, user: User) -> None:
        authorise(AuthorisationHelper.has_platform_admin_role, RoleEnum.GRANT_LIFECYCLE_MANAGER, user)


class FlaskAdminPlatformAdminDataAnalystAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.has_platform_admin_role(RoleEnum.DATA_ANALYST, get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        authorise(AuthorisationHelper.has_platform_admin_role, RoleEnum.DATA_ANALYST, user)


class FlaskAdminPlatformMemberAccessibleMixin(_FlaskAdminAccessibleMixin):
    def is_accessible(self) -> bool:
        return AuthorisationHelper.is_platform_member(get_current_user()) and _is_sso()

    def _require_role(self, user: User) -> None:
        authorise(AuthorisationHelper.is_platform_member, user)
