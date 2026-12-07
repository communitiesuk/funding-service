import enum
import functools
import inspect
from annotationlib import Format
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from flask import current_app, has_request_context, request, session
from flask_login import AnonymousUserMixin
from werkzeug.exceptions import Forbidden

from app.common.data.interfaces.collections import get_collection, get_submission
from app.common.data.interfaces.grants import get_grant
from app.common.data.interfaces.organisations import get_matched_organisations
from app.common.data.models_user import User
from app.common.data.types import AuthMethodEnum, OrganisationModeEnum, RoleEnum, SubmissionModeEnum

if TYPE_CHECKING:
    from app.common.data.models import Grant, GrantRecipient, Organisation, Submission


# Route arguments that identify the resource the user was refused access to
_RESOURCE_ID_VIEW_ARGS = ("grant_id", "organisation_id", "collection_id", "submission_id")


class AccessRefused(Forbidden):
    """Raised by `AuthorisationHelper.<check>.require(...)` when the check refuses the current user.

    Left unhandled it becomes the generic 403 page, so a refusal fails safe. A caller that should respond differently
    (eg a redirect, a JSON 401 or a form error) catches it explicitly. The refusal has already been logged by the time
    this is raised, so callers must not log it again. The name of the refusing check is on `.check`; it is deliberately
    not the werkzeug `description`, so it is never shown to the user.
    """

    def __init__(self, check: str) -> None:
        super().__init__()
        self.check = check


class AuthorisationCheck[**P]:
    """Wraps an authorisation predicate so that it can be used in two ways.

    Calling the check (`AuthorisationHelper.is_platform_admin(user)`) is passive: it returns the bool and logs nothing.
    Use it to decide what to show or which branch to take, eg in templates.

    `.require(...)` (`AuthorisationHelper.is_platform_admin.require(user)`) is active: use it when the answer decides
    whether the request may proceed. It returns None if the check passes; otherwise it logs one `authz_fail` warning
    and raises `AccessRefused`.
    """

    def __init__(self, func: Callable[P, bool]) -> None:
        functools.update_wrapper(self, func)
        self._func = func
        # STRING format: some annotations are TYPE_CHECKING-only names, which the default format would try to evaluate
        self._signature = inspect.signature(func, annotation_format=Format.STRING)
        self.name: str = getattr(func, "__name__")  # noqa: B009 (ty: `Callable` has no `__name__`)

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> bool:
        return self._func(*args, **kwargs)

    def require(self, *args: P.args, **kwargs: P.kwargs) -> None:
        if self._func(*args, **kwargs):
            return
        bound_arguments = self._signature.bind(*args, **kwargs)
        bound_arguments.apply_defaults()
        _log_access_refusal(self.name, bound_arguments.arguments)
        raise AccessRefused(self.name)


def _log_access_refusal(check: str, arguments: dict[str, Any]) -> None:
    """Log a refused authorisation check as an `authz_fail` event (OWASP logging vocabulary).

    Only identifiers are logged: the acting user's id is already on every line as the correlation field `user_id`, so
    users are skipped, and nothing else that could be personal data (names, emails) is included.
    """
    fields: dict[str, str] = {}
    if has_request_context():
        view_args = request.view_args or {}
        fields.update({name: str(view_args[name]) for name in _RESOURCE_ID_VIEW_ARGS if name in view_args})

    for name, value in arguments.items():
        if value is None or isinstance(value, (User, AnonymousUserMixin)):
            continue
        if isinstance(value, enum.Enum):
            fields[name] = str(value.value)
        elif isinstance(value, UUID):
            fields[name] = str(value)
        elif (value_id := getattr(value, "id", None)) is not None:
            fields[f"{name}_id"] = str(value_id)

    # WARNING rather than OWASP's suggested CRITICAL: ERROR and above create Sentry issues in this app
    current_app.logger.warning(
        "Access refused by %(check)s", {"check": check}, extra={"event": "authz_fail", "check": check, **fields}
    )


class AuthorisationHelper:
    """Policy decisions about what a user may do. Each public check can be used in one of two ways:

    - Call it (`AuthorisationHelper.is_platform_admin(user)`) when the answer only decides what to show or which branch
      to take. It returns a bool and never logs.
    - Use `.require(...)` (`AuthorisationHelper.is_platform_admin.require(user)`) when the answer decides whether the
      request may proceed. A refusal is logged here and raises `AccessRefused`, a 403 unless the caller catches it.
    """

    @AuthorisationCheck
    @staticmethod
    def is_logged_in(user: User | AnonymousUserMixin) -> bool:
        return user.is_authenticated

    @AuthorisationCheck
    @staticmethod
    def has_logged_in(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return bool(user.last_logged_in_at_utc)

    @AuthorisationCheck
    @staticmethod
    def is_platform_admin(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return any(
            RoleEnum.ADMIN in role.permissions and role.organisation_id is None and role.grant_id is None
            for role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def is_platform_member(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return any(
            RoleEnum.MEMBER in role.permissions and role.organisation_id is None and role.grant_id is None
            for role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def has_platform_admin_role(role: RoleEnum, user: User | AnonymousUserMixin) -> bool:
        """
        Will return True if the user has the specified role for as a platform user.
        ADMIN role grants all roles
        """
        if isinstance(user, AnonymousUserMixin):
            return False
        return any(
            (role in user_role.permissions or RoleEnum.ADMIN in user_role.permissions)
            and user_role.organisation_id is None
            and user_role.grant_id is None
            for user_role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def is_deliver_org_admin(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        if AuthorisationHelper.is_platform_admin(user=user):
            return True
        return any(
            RoleEnum.ADMIN in role.permissions
            and role.organisation_id
            and role.grant_id is None
            and role.organisation.can_manage_grants
            for role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def is_deliver_org_member(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        if AuthorisationHelper.is_platform_admin(user=user):
            return True
        return any(
            (RoleEnum.MEMBER in role.permissions or RoleEnum.ADMIN in role.permissions)
            and role.organisation_id
            and role.grant_id is None
            and role.organisation.can_manage_grants
            for role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def is_deliver_grant_admin(grant_id: UUID, user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        if AuthorisationHelper.is_platform_admin(user=user):
            return True

        grant = get_grant(grant_id)

        for role in user.roles:
            if RoleEnum.ADMIN in role.permissions:
                # entire org admin
                if role.organisation_id == grant.organisation_id and role.grant_id is None:
                    return True
                # specific grant admin
                if role.organisation_id == grant.organisation_id and role.grant_id == grant_id:
                    return True

        return False

    @AuthorisationCheck
    @staticmethod
    def is_deliver_grant_member(grant_id: UUID, user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        if AuthorisationHelper.is_platform_admin(user=user):
            return True

        grant = get_grant(grant_id)

        for role in user.roles:
            if RoleEnum.MEMBER in role.permissions or RoleEnum.ADMIN in role.permissions:
                # entire org member
                if role.organisation_id == grant.organisation_id and role.grant_id is None:
                    return True
                # specific grant member
                if role.organisation_id == grant.organisation_id and role.grant_id == grant_id:
                    return True

        return False

    @AuthorisationCheck
    @staticmethod
    def has_deliver_grant_role(grant_id: UUID, role: RoleEnum, user: User | AnonymousUserMixin) -> bool:
        """
        Will return True if the user has the specified role for the grant.
        Platform admin overrides anything else.
        """
        if isinstance(user, AnonymousUserMixin):
            return False
        if AuthorisationHelper.is_platform_admin(user=user):
            return True
        match role:
            case RoleEnum.ADMIN:
                return AuthorisationHelper.is_deliver_grant_admin(grant_id, user)
            case RoleEnum.MEMBER:
                return AuthorisationHelper.is_deliver_grant_member(grant_id, user)
            case _:
                raise ValueError(f"Unknown role {role}")

    @AuthorisationCheck
    @staticmethod
    def has_access_grant_role(
        grant_recipient: "GrantRecipient", role: RoleEnum, user: User | AnonymousUserMixin
    ) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        match role:
            case RoleEnum.DATA_PROVIDER:
                return AuthorisationHelper.is_access_grant_data_provider(grant_recipient, user)
            case RoleEnum.CERTIFIER:
                return AuthorisationHelper.is_access_grant_certifier(grant_recipient, user)
            case RoleEnum.MEMBER:
                return AuthorisationHelper.is_access_grant_member(grant_recipient, user)
            case _:
                raise ValueError(f"Unknown role {role}")

    @AuthorisationCheck
    @staticmethod
    def is_deliver_grant_funding_user(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        if AuthorisationHelper.is_platform_admin(user):
            return True

        if any(role.organisation and role.organisation.can_manage_grants for role in user.roles):
            return True

        return False

    @AuthorisationCheck
    @staticmethod
    def can_replace_dataset(user: User | AnonymousUserMixin, collection_id: UUID) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        collection = get_collection(collection_id)
        if collection.is_closed:
            return False
        if AuthorisationHelper.is_platform_admin(user=user) or AuthorisationHelper.is_deliver_grant_admin(
            collection.grant_id, user
        ):
            return True

        return False

    @AuthorisationCheck
    @staticmethod
    def can_edit_collection(user: User | AnonymousUserMixin, collection_id: UUID) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        collection = get_collection(collection_id)
        if collection.is_editable_for_current_status and AuthorisationHelper.is_deliver_grant_admin(
            collection.grant_id, user
        ):
            return True

        if AuthorisationHelper.is_platform_admin(user=user):
            # TODO: Decision point
            return False

        return False

    @AuthorisationCheck
    @staticmethod
    def can_request_or_allow_changes(user: User, submission: "Submission | UUID") -> bool:
        # Platform admin should be able to reopen submissions
        # The grant team should be able to reopen submissions. Their roles would be:
        # - grant member
        # Form designers (deliver org members) should not be able to reopen live submissions
        if isinstance(submission, UUID):
            submission = get_submission(submission)

        if AuthorisationHelper.is_platform_admin(user):
            return True

        has_deliver_grant_role = AuthorisationHelper.has_deliver_grant_role(
            submission.collection.grant.id, RoleEnum.MEMBER, user
        )

        if submission.mode == SubmissionModeEnum.TEST:
            return has_deliver_grant_role

        is_deliver_org_member = AuthorisationHelper.is_deliver_org_member(user)

        return has_deliver_grant_role and not is_deliver_org_member

    @AuthorisationCheck
    @staticmethod
    def can_validate_submission(user: User, submission: Submission) -> bool:
        if AuthorisationHelper.is_platform_admin(user):
            return True

        has_deliver_grant_role = AuthorisationHelper.has_deliver_grant_role(
            submission.collection.grant.id, RoleEnum.MEMBER, user
        )

        if submission.mode == SubmissionModeEnum.TEST:
            return has_deliver_grant_role

        is_deliver_org_member = AuthorisationHelper.is_deliver_org_member(user)

        return has_deliver_grant_role and not is_deliver_org_member

    @AuthorisationCheck
    @staticmethod
    def has_access_org_access(user: User | AnonymousUserMixin, organisation_id: UUID) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        # TODO: agree with product and dev what the policy on access to platform admins should be
        #       assuming they should only have blanket access to test data when that exists
        # TODO: organisations are likely lazy loaded here, we should be careful with that and audit
        #       these before we're done
        return any(
            role.organisation_id == organisation_id and not role.organisation.can_manage_grants for role in user.roles
        )

    @AuthorisationCheck
    @staticmethod
    def user_has_matched_organisation(
        user: User | AnonymousUserMixin,
        organisation_id: UUID,
        *,
        grant: "Grant",
        mode: OrganisationModeEnum = OrganisationModeEnum.LIVE,
    ) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        matched_orgs = get_matched_organisations(user, user.email_domain, grant=grant, mode=mode)
        return any(org.id == organisation_id for org in matched_orgs.all())

    @staticmethod
    def _has_access_grant_permission(
        grant_recipient: "GrantRecipient", permission: RoleEnum, user: User | AnonymousUserMixin
    ) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        for role in user.roles:
            if permission in role.permissions:
                # entire org member
                if role.organisation_id == grant_recipient.organisation_id and role.grant_id is None:
                    return True
                # specific grant member
                if (
                    role.organisation_id == grant_recipient.organisation_id
                    and role.grant_id == grant_recipient.grant_id
                ):
                    return True
        return False

    @AuthorisationCheck
    @staticmethod
    def is_access_grant_data_provider(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.DATA_PROVIDER, user)

    @AuthorisationCheck
    @staticmethod
    def is_access_grant_member(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.MEMBER, user)

    @AuthorisationCheck
    @staticmethod
    def is_access_grant_certifier(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.CERTIFIER, user)

    @AuthorisationCheck
    @staticmethod
    def can_invite_access_grant_team_member(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper.is_access_grant_data_provider(grant_recipient, user)

    @AuthorisationCheck
    @staticmethod
    def has_access_grant_recipient_role(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        if any(role.organisation and not role.organisation.can_manage_grants for role in user.roles):
            return True

        return False

    @AuthorisationCheck
    @staticmethod
    def is_deliver_user_testing_access(
        user: User | AnonymousUserMixin, *, user_organisation: Organisation | None = None
    ) -> bool:
        if not AuthorisationHelper.is_deliver_grant_funding_user(user):
            return False

        # if we've got a grant recipient context we can be specific for the organisation too
        # this is likely only possibly in lower envs as deliver users won't be applying for or reporting on grants
        if user_organisation and user_organisation.mode == OrganisationModeEnum.LIVE:
            return False

        return request.path.startswith("/access/")

    @AuthorisationCheck
    @staticmethod
    def is_signed_in_with_sso() -> bool:
        return session.get("auth") == AuthMethodEnum.SSO

    @AuthorisationCheck
    @staticmethod
    def has_internal_email_domain(user: User | AnonymousUserMixin) -> bool:
        # TODO: remove this when we onboard other Government departments to Deliver grant funding
        if isinstance(user, AnonymousUserMixin):
            return False
        return user.email.endswith(current_app.config["INTERNAL_DOMAINS"])

    @AuthorisationCheck
    @staticmethod
    def has_access_grant_recipients(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return bool(user.get_grant_recipients())

    @AuthorisationCheck
    @staticmethod
    def is_submission_creator(submission: "Submission", user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return submission.created_by_id == user.id
