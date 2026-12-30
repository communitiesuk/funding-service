import enum
import functools
import inspect
import logging
from annotationlib import Format
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from flask import current_app, has_request_context, request, session, url_for
from flask_login import AnonymousUserMixin
from werkzeug.exceptions import Forbidden

from app.common.data.interfaces.collections import get_collection, get_submission
from app.common.data.interfaces.grants import get_grant
from app.common.data.interfaces.organisations import get_matched_organisations
from app.common.data.models_user import User
from app.common.data.types import AuthMethodEnum, OrganisationModeEnum, RoleEnum, SubmissionModeEnum
from app.common.exceptions import RedirectException
from app.extensions import auto_commit_after_request

if TYPE_CHECKING:
    from app.common.data.models import Grant, GrantRecipient, Organisation, Submission


# Route arguments that identify the resource the user was refused access to
_RESOURCE_ID_VIEW_ARGS = ("grant_id", "organisation_id", "collection_id", "submission_id")

# Names a refusal's log fields, must not use `extra=` raises KeyError for a `LogRecord attribute and `event`/`check`
# are set by `_log_refusal` itself
_RESERVED_REFUSAL_FIELD_NAMES = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "event", "check"}


class AccessRefused(Forbidden):
    """Raised by `authorise(...)` when its check returns anything other than `True`.

    Left unhandled it renders the generic 403 page, so a refusal fails safe. To respond differently (eg a redirect, a
    JSON 401 or a form error), catch it explicitly or use `refusal_redirects_to`. The refusal has already been logged
    by the time this is raised, so callers must not log it again. The name of the failed check is on `.check`, not the
    werkzeug `description`, so it is never shown to the user.
    """

    def __init__(self, check: str) -> None:
        super().__init__()
        self.check = check


def authorise[**P](check: Callable[P, bool], /, *args: P.args, **kwargs: P.kwargs) -> None:
    """Enforce an authorisation check: return if it passes, otherwise log one `authz_fail` and raise `AccessRefused`.

    Use it, like `abort()`, where a failed check must stop the request:
    `authorise(AuthorisationHelper.is_platform_admin, user)`. Where the result only selects what to show or which
    branch to take (eg in templates), call the check directly; that returns a bool and never logs.

    Fails closed:
    - only a literal `True` passes, so a truthy non-bool (eg `1`) is refused
    - a refused request is never committed, even if the caller turns the refusal into a redirect or a form error
    - if collecting the log fields fails, the refusal is still logged (without them) and raised

    Look the record up before calling this (eg `get_grant(grant_id)`), so a missing record, or ids that don't belong
    together, are a 404 rather than a 403 that confirms the record exists. As a result, guessing ids shows up as 404s on
    the request log, not as `authz_fail`, so a low refusal count doesn't mean nobody is probing.
    """
    if check(*args, **kwargs) is True:
        return

    name: str = getattr(check, "__name__", type(check).__name__)
    auto_commit_after_request.block_commit()
    try:
        fields = _refusal_fields(check, args, kwargs)
    except Exception:
        # A bug in building the log fields must not lose the refusal or turn the 403 into a 500
        current_app.logger.exception("Could not collect the log fields for a refusal by %(check)s", {"check": name})
        fields = {}
    _log_refusal(name, fields)
    raise AccessRefused(name)


@contextmanager
def refusal_redirects_to(url: str | None = None) -> Generator[None]:
    """Turn a refusal inside the block into a redirect, through the app's `RedirectException` handler.

    With no url, redirect to the current route without its query string (eg dropping `?delete`). Wrap only the
    `authorise(...)` call(s) the redirect is for, because a refusal from anything else inside the block also redirects.
    The refusal is still logged once, and the request is still not committed.
    """
    try:
        yield
    except AccessRefused:
        raise RedirectException(url or url_for(cast(str, request.endpoint), **(request.view_args or {}))) from None


@functools.cache
def _signature(check: Callable[..., bool]) -> inspect.Signature:
    # STRING format: some annotations are TYPE_CHECKING-only names, which the default format evaluates and so raises
    # NameError
    return inspect.signature(check, annotation_format=Format.STRING)


def _refusal_fields(check: Callable[..., bool], args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, str]:
    """The identifiers to log for a refusal: resource ids from the URL, plus the check's arguments keyed by the check's
    parameter names (whether the caller passed them by position or by keyword).

    Only identifiers are logged (enum values, UUIDs and objects' `.id`), never names or emails. User arguments are
    skipped because the acting user's id is already on every log line as the correlation field `user_id`. A name that is
    reserved on the log record (eg a parameter called `name`) is logged with an `arg_` prefix.
    """
    fields: dict[str, str] = {}
    if has_request_context():
        view_args = request.view_args or {}
        fields.update({name: str(view_args[name]) for name in _RESOURCE_ID_VIEW_ARGS if name in view_args})

    # Can't fail to bind: the check has just been called with these arguments
    bound_arguments = _signature(check).bind(*args, **kwargs)
    bound_arguments.apply_defaults()
    for name, value in bound_arguments.arguments.items():
        if value is None or isinstance(value, (User, AnonymousUserMixin)):
            continue
        if isinstance(value, enum.Enum):
            fields[name] = str(value.value)
        elif isinstance(value, UUID):
            fields[name] = str(value)
        elif (value_id := getattr(value, "id", None)) is not None:
            fields[f"{name}_id"] = str(value_id)
    return {f"arg_{name}" if name in _RESERVED_REFUSAL_FIELD_NAMES else name: value for name, value in fields.items()}


def _log_refusal(check: str, fields: dict[str, str]) -> None:
    """Log a refused authorisation check as an `authz_fail` event (OWASP logging vocabulary)."""
    # WARNING rather than OWASP's suggested CRITICAL: ERROR and above create Sentry issues in this app
    current_app.logger.warning(
        "Access refused by %(check)s", {"check": check}, extra={"event": "authz_fail", "check": check, **fields}
    )


class AuthorisationHelper:
    """Policy decisions about what a user may do. Each public check is a plain function that returns a bool:

    - Call it (`AuthorisationHelper.is_platform_admin(user)`) when the result only selects what to show or which branch
      to take. It never logs.
    - Pass it to `authorise` (`authorise(AuthorisationHelper.is_platform_admin, user)`) when a failed check must stop
      the request. `authorise` logs the refusal and raises `AccessRefused`, a 403 unless the caller catches it.
    """

    @staticmethod
    def is_logged_in(user: User | AnonymousUserMixin) -> bool:
        return user.is_authenticated

    @staticmethod
    def has_logged_in(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return bool(user.last_logged_in_at_utc)

    @staticmethod
    def is_platform_admin(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return any(
            RoleEnum.ADMIN in role.permissions and role.organisation_id is None and role.grant_id is None
            for role in user.roles
        )

    @staticmethod
    def is_platform_member(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return any(
            RoleEnum.MEMBER in role.permissions and role.organisation_id is None and role.grant_id is None
            for role in user.roles
        )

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

    @staticmethod
    def is_deliver_grant_funding_user(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        if AuthorisationHelper.is_platform_admin(user):
            return True

        if any(role.organisation and role.organisation.can_manage_grants for role in user.roles):
            return True

        return False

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

    @staticmethod
    def is_access_grant_data_provider(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.DATA_PROVIDER, user)

    @staticmethod
    def is_access_grant_member(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.MEMBER, user)

    @staticmethod
    def is_access_grant_certifier(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper._has_access_grant_permission(grant_recipient, RoleEnum.CERTIFIER, user)

    @staticmethod
    def can_invite_access_grant_team_member(grant_recipient: "GrantRecipient", user: User | AnonymousUserMixin) -> bool:
        return AuthorisationHelper.is_access_grant_data_provider(grant_recipient, user)

    @staticmethod
    def has_access_grant_recipient_role(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False

        if any(role.organisation and not role.organisation.can_manage_grants for role in user.roles):
            return True

        return False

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

    @staticmethod
    def is_signed_in_with_sso() -> bool:
        return session.get("auth") == AuthMethodEnum.SSO

    @staticmethod
    def has_internal_email_domain(user: User | AnonymousUserMixin) -> bool:
        # TODO: remove this when we onboard other Government departments to Deliver grant funding
        if isinstance(user, AnonymousUserMixin):
            return False
        return user.email.endswith(current_app.config["INTERNAL_DOMAINS"])

    @staticmethod
    def has_access_grant_recipients(user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return bool(user.get_grant_recipients())

    @staticmethod
    def is_submission_creator(submission: "Submission", user: User | AnonymousUserMixin) -> bool:
        if isinstance(user, AnonymousUserMixin):
            return False
        return submission.created_by_id == user.id
