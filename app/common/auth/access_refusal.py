from enum import StrEnum
from uuid import UUID

from flask import current_app, request


class AccessRefusalReason(StrEnum):
    """Why an access check was refused a request. Callers pass it as `abort(403, description=...)`
    and the 403 handler logs it, so these refusals are recorded in one place.

    Only for checks on the user. A 403 for the state of a thing (e.g grant is live,
    a submission isn't visible yet) is a plain `abort(403)` and isnt logged here. Nor are the 403s that routes
    return directly for failed authentication (SSO no permissions,bad API token), they never reach the handler."""

    NOT_SSO_SESSION = "not_sso_session"
    NOT_INTERNAL_DOMAIN = "not_internal_domain"
    NOT_PLATFORM_ADMIN = "not_platform_admin"
    NOT_PLATFORM_MEMBER = "not_platform_member"
    NOT_GRANT_LIFECYCLE_MANAGER = "not_grant_lifecycle_manager"
    NOT_DATA_ANALYST = "not_data_analyst"
    NOT_DELIVER_ORG_ADMIN = "not_deliver_org_admin"
    NOT_DELIVER_ORG_MEMBER = "not_deliver_org_member"
    NO_DELIVER_GRANT_ROLE = "no_deliver_grant_role"
    NOT_TEST_SUBMISSION_CREATOR = "not_test_submission_creator"
    NO_SUBMISSION_PERMISSION = "no_submission_permission"
    NOT_ACCESS_ORG_MEMBER = "not_access_org_member"
    NO_GRANT_RECIPIENTS = "no_grant_recipients"
    NOT_MATCHED_TO_ORG = "not_matched_to_org"
    NO_ACCESS_GRANT_ROLE = "no_access_grant_role"
    NO_GRANT_RECIPIENT_ROLE = "no_grant_recipient_role"
    NOT_DATA_PROVIDER = "not_data_provider"
    CANNOT_INVITE_TEAM_MEMBER = "cannot_invite_team_member"


# Route arguments that identify the resource the user was refused access to
_RESOURCE_ID__VIEW_ARGS = ("grant_id", "organisation_id", "collection_id", "submission_id")


def log_access_refusal(reason: AccessRefusalReason, **resource_id: UUID) -> None:
    """Log an access refusal with the reason and the resource id if provided."""
    resources = {key: value for key, value in (request.view_args or {}).items() if key in _RESOURCE_ID__VIEW_ARGS}
    resources.update(resource_id)
    current_app.logger.warning(
        "Access refused: %(reason)s",
        {"reason": reason},
        extra={"reason": reason.value, **{key: str(value) for key, value in resources.items()}},
    )
