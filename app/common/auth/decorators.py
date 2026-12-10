import functools
import uuid
from collections.abc import Callable
from typing import cast

from flask import abort, current_app, flash, redirect, request, session, url_for
from flask.typing import ResponseReturnValue
from flask_login import logout_user

from app.common.auth.access_refusal import AccessRefusalReason
from app.common.auth.authorisation_helper import AuthorisationHelper
from app.common.data import interfaces
from app.common.data.interfaces.collections import (
    get_collection,
    get_collection_by_slug,
    get_component_by_id,
    get_expression_by_id,
    get_form_by_id,
    get_submission,
)
from app.common.data.interfaces.grant_recipients import get_grant_recipient
from app.common.data.interfaces.grants import get_grant, get_grant_by_slug
from app.common.data.interfaces.organisations import get_organisation
from app.common.data.types import (
    AuthMethodEnum,
    CollectionStatusEnum,
    CollectionType,
    GrantStatusEnum,
    RoleEnum,
    SubmissionModeEnum,
    SubmissionVisibilityEnum,
)
from app.common.helpers.collections import eligibility_answers_currently_pass
from app.common.helpers.feature_flags import FeatureFlagBase
from app.constants import SESSION_SIGNING_UP_FOR_COLLECTION_ID


def access_grant_funding_login_required[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()
        if not user.is_authenticated:
            session["next"] = request.full_path
            return redirect(url_for("auth.request_a_link_to_sign_in"))

        session_auth = session.get("auth")
        # This shouldn't be able to happen as we set it in our login routes but if it does somehow happen then we want
        # to make sure we know about it through a Sentry error as it would mean our login flows are broken
        if session_auth is None:
            logout_user()
            return abort(500)

        if collection_id := session.get(SESSION_SIGNING_UP_FOR_COLLECTION_ID):
            collection = get_collection(collection_id)
            return redirect(
                url_for(
                    "access_grant_funding.public_sign_up_router",
                    grant_slug=collection.grant.slug,
                    collection_slug=collection.slug,
                )
            )

        return func(*args, **kwargs)

    return wrapper


def deliver_grant_funding_login_required[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()
        if not user.is_authenticated:
            session["next"] = request.full_path
            return redirect(url_for("auth.sso_sign_in"))

        session_auth = session.get("auth")
        # This shouldn't be able to happen as we set it in our login routes but if it does somehow happen then we want
        # to make sure we know about it through a Sentry error as it would mean our login flows are broken
        if session_auth is None:
            logout_user()
            return abort(500)

        return func(*args, **kwargs)

    return wrapper


def redirect_if_authenticated[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()
        # TODO: As we add more roles/users to the platform we will want to extend this to redirect appropriately based
        # on the user's role. For now, this covers internal MHCLG users and will hard error for anyone else so that
        # we get a Sentry notification and can get it fixed.
        if user.is_authenticated:
            if collection_id := session.get(SESSION_SIGNING_UP_FOR_COLLECTION_ID):
                collection = get_collection(collection_id)
                return redirect(
                    url_for(
                        "access_grant_funding.public_sign_up_router",
                        grant_slug=collection.grant.slug,
                        collection_slug=collection.slug,
                    )
                )

            internal_domains = current_app.config["INTERNAL_DOMAINS"]
            if user.email.endswith(internal_domains):
                return redirect(url_for("deliver_grant_funding.list_grants"))
            return redirect(url_for("access_grant_funding.index"))

        return func(*args, **kwargs)

    return wrapper


def collection_is_open_for_sign_up[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        if "grant_slug" not in kwargs or (grant_slug := cast(str, kwargs["grant_slug"])) is None:
            raise ValueError("Grant slug required.")

        if "collection_slug" not in kwargs or (collection_slug := cast(str, kwargs["collection_slug"])) is None:
            raise ValueError("Collection slug required.")

        grant = get_grant_by_slug(grant_slug)
        collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

        user = interfaces.user.get_current_user()
        if AuthorisationHelper.is_deliver_user_testing_access(user):
            if not collection.is_accepting_test_sign_up:
                return abort(404)
        elif not collection.is_accepting_public_sign_up:
            return abort(404)

        return func(*args, **kwargs)

    return wrapper


def is_signing_up[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()

        if "grant_slug" not in kwargs or (grant_slug := cast(str, kwargs["grant_slug"])) is None:
            raise ValueError("Grant slug required.")

        if "collection_slug" not in kwargs or (collection_slug := cast(str, kwargs["collection_slug"])) is None:
            raise ValueError("Collection slug required.")

        grant = get_grant_by_slug(grant_slug)
        collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

        if user.is_authenticated and session.get(SESSION_SIGNING_UP_FOR_COLLECTION_ID) == collection.id:
            return func(*args, **kwargs)

        # Deliver users testing this journey
        if user.is_authenticated and AuthorisationHelper.is_deliver_user_testing_access(user):
            return func(*args, **kwargs)

        return redirect(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant_slug,
                collection_slug=collection_slug,
            )
        )

    return collection_is_open_for_sign_up(wrapper)


def requires_passed_eligibility[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    """Gates a signing-up route behind the collection's eligibility section, redirecting to the
    first eligibility question until the current user has passed it."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()

        grant_slug = cast(str, kwargs["grant_slug"])
        collection_slug = cast(str, kwargs["collection_slug"])
        grant = get_grant_by_slug(grant_slug)
        collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

        if collection.eligibility_form is not None and collection.eligibility_form.components:
            is_deliver_testing = AuthorisationHelper.is_deliver_user_testing_access(user)
            submission_mode = SubmissionModeEnum.TEST if is_deliver_testing else SubmissionModeEnum.LIVE
            if not eligibility_answers_currently_pass(user, collection, submission_mode):
                first_question = collection.eligibility_form.cached_questions[0]
                return redirect(
                    url_for(
                        "access_grant_funding.public_sign_up_eligibility_question",
                        grant_slug=grant_slug,
                        collection_slug=collection_slug,
                        question_id=first_question.id,
                    )
                )

        return func(*args, **kwargs)

    return is_signing_up(wrapper)


def is_deliver_grant_funding_user[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `login_required`, so we know that `current_user` exists and is
        # not an anonymous user (ie a user is definitely logged-in) if we get here.

        user = interfaces.user.get_current_user()
        session_auth = session.get("auth")

        # If Deliver Grant Funding user and has logged in with magic link somehow
        if AuthorisationHelper.is_deliver_grant_funding_user(user) and session_auth != AuthMethodEnum.SSO:
            logout_user()
            session["next"] = request.full_path
            return redirect(url_for("auth.sso_sign_in"))

        # Guarding against SSO users who somehow login via magic link
        if session_auth != AuthMethodEnum.SSO:
            return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

        # TODO: remove this when we onboard other Government departments to Deliver grant funding
        internal_domains = current_app.config["INTERNAL_DOMAINS"]
        if not user.email.endswith(internal_domains):
            return abort(403, description=AccessRefusalReason.NOT_INTERNAL_DOMAIN)

        return func(*args, **kwargs)

    return deliver_grant_funding_login_required(wrapper)


def is_platform_admin[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `is_deliver_grant_funding_user`, so we know that `current_user` exists and
        # is not an anonymous user (ie a user is definitely logged-in) and an MHCLG user if we get here.

        # Guarding against SSO users who somehow login via magic link
        session_auth = session.get("auth")
        if session_auth != AuthMethodEnum.SSO:
            return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

        if not AuthorisationHelper.is_platform_admin(user=interfaces.user.get_current_user()):
            return abort(403, description=AccessRefusalReason.NOT_PLATFORM_ADMIN)

        return func(*args, **kwargs)

    return is_deliver_grant_funding_user(wrapper)


def is_deliver_org_admin[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `is_deliver_grant_funding_user`, so we know that `current_user` exists and
        # is not an anonymous user (ie a user is definitely logged-in) and an MHCLG user if we get here.

        # Guarding against SSO users who somehow login via magic link
        session_auth = session.get("auth")
        if session_auth != AuthMethodEnum.SSO:
            return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

        if not AuthorisationHelper.is_deliver_org_admin(user=interfaces.user.get_current_user()):
            return abort(403, description=AccessRefusalReason.NOT_DELIVER_ORG_ADMIN)

        return func(*args, **kwargs)

    return is_deliver_grant_funding_user(wrapper)


def is_deliver_org_member[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `is_deliver_grant_funding_user`, so we know that `current_user` exists and
        # is not an anonymous user (ie a user is definitely logged-in) and an MHCLG user if we get here.

        # Guarding against SSO users who somehow login via magic link
        session_auth = session.get("auth")
        if session_auth != AuthMethodEnum.SSO:
            return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

        if not AuthorisationHelper.is_deliver_org_member(user=interfaces.user.get_current_user()):
            return abort(403, description=AccessRefusalReason.NOT_DELIVER_ORG_MEMBER)

        return func(*args, **kwargs)

    return is_deliver_grant_funding_user(wrapper)


def has_deliver_grant_role(
    role: RoleEnum,
) -> Callable[[Callable[..., ResponseReturnValue]], Callable[..., ResponseReturnValue]]:
    def decorator[**P](func: Callable[P, ResponseReturnValue]) -> Callable[P, ResponseReturnValue]:
        @functools.wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
            # Guarding against SSO users who somehow login via magic link
            session_auth = session.get("auth")
            if session_auth != AuthMethodEnum.SSO:
                return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

            user = interfaces.user.get_current_user()
            if AuthorisationHelper.is_platform_admin(user=user):
                return func(*args, **kwargs)

            if "grant_id" not in kwargs or (grant_id := cast(uuid.UUID, kwargs["grant_id"])) is None:
                raise ValueError("Grant ID required.")

            # raises a 404 if the grant doesn't exist; more appropriate than 403 on non-existent entity
            grant = get_grant(grant_id)
            if not AuthorisationHelper.has_deliver_grant_role(grant_id=grant.id, role=role, user=user):
                return abort(403, description=AccessRefusalReason.NO_DELIVER_GRANT_ROLE)

            return func(*args, **kwargs)

        return is_deliver_grant_funding_user(wrapped)

    return decorator


def submission_is_visible() -> Callable[[Callable[..., ResponseReturnValue]], Callable[..., ResponseReturnValue]]:  # noqa: C901
    def decorator[**P](func: Callable[P, ResponseReturnValue]) -> Callable[P, ResponseReturnValue]:  # noqa: C901
        @functools.wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
            if "grant_id" not in kwargs or (grant_id := cast(uuid.UUID, kwargs["grant_id"])) is None:
                raise ValueError("Grant ID required")
            collection_id = cast(uuid.UUID, kwargs["collection_id"]) if "collection_id" in kwargs else None
            submission_mode = (
                cast(SubmissionModeEnum, kwargs["submission_mode"]) if "submission_mode" in kwargs else None
            )
            submission_id = cast(uuid.UUID, kwargs["submission_id"]) if "submission_id" in kwargs else None
            submission = None
            if submission_id:
                submission = get_submission(submission_id)
                collection_id = submission.collection_id
                submission_mode = submission.mode

            if not (collection_id and submission_mode):
                raise ValueError("One of submission ID or collection ID with submission mode is required")

            if submission_mode == SubmissionModeEnum.PREVIEW:
                return abort(
                    404,
                )

            if submission:
                if submission.is_visible:
                    return func(*args, **kwargs)
                else:
                    abort(403)

            collection = get_collection(collection_id, grant_id)

            if submission_mode == SubmissionModeEnum.TEST:
                return func(*args, **kwargs)

            match collection.submission_visibility:
                case SubmissionVisibilityEnum.ALWAYS_VISIBLE:
                    return func(*args, **kwargs)
                case SubmissionVisibilityEnum.REQUIRES_CLOSED_COLLECTION:
                    if collection.status == CollectionStatusEnum.CLOSED:
                        return func(*args, **kwargs)
                    else:
                        abort(403)
                case SubmissionVisibilityEnum.REQUIRES_SUBMITTED_STATUS:
                    return func(*args, **kwargs)

        return wrapped

    return decorator


def has_access_grant_role(
    role: RoleEnum,
) -> Callable[[Callable[..., ResponseReturnValue]], Callable[..., ResponseReturnValue]]:
    def decorator[**P](func: Callable[P, ResponseReturnValue]) -> Callable[P, ResponseReturnValue]:
        @functools.wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
            user = interfaces.user.get_current_user()

            if (
                "organisation_id" not in kwargs
                or (organisation_id := cast(uuid.UUID, kwargs["organisation_id"])) is None
            ):
                raise ValueError("Organisation ID required.")

            if "grant_id" not in kwargs or (grant_id := cast(uuid.UUID, kwargs["grant_id"])) is None:
                raise ValueError("Grant ID required.")

            # raises a 404 if the grant doesn't exist; more appropriate than 403 on non-existent entity
            grant_recipient = get_grant_recipient(grant_id, organisation_id)

            if not AuthorisationHelper.has_access_grant_role(grant_recipient=grant_recipient, role=role, user=user):
                return abort(403, description=AccessRefusalReason.NO_ACCESS_GRANT_ROLE)

            return func(*args, **kwargs)

        return is_access_org_member(wrapped)

    return decorator


def can_invite_access_grant_team_member[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        user = interfaces.user.get_current_user()

        if "organisation_id" not in kwargs or (organisation_id := cast(uuid.UUID, kwargs["organisation_id"])) is None:
            raise ValueError("Organisation ID required.")

        if "grant_id" not in kwargs or (grant_id := cast(uuid.UUID, kwargs["grant_id"])) is None:
            raise ValueError("Grant ID required.")

        # raises a 404 if the grant doesn't exist; more appropriate than 403 on non-existent entity
        grant_recipient = get_grant_recipient(grant_id, organisation_id)

        if not AuthorisationHelper.can_invite_access_grant_team_member(grant_recipient=grant_recipient, user=user):
            return abort(403, description=AccessRefusalReason.CANNOT_INVITE_TEAM_MEMBER)

        return func(*args, **kwargs)

    return is_access_org_member(wrapped)


def collection_is_editable() -> Callable[[Callable[..., ResponseReturnValue]], Callable[..., ResponseReturnValue]]:
    def decorator[**P](func: Callable[P, ResponseReturnValue]) -> Callable[P, ResponseReturnValue]:
        @functools.wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
            # Guarding against SSO users who somehow login via magic link
            session_auth = session.get("auth")
            if session_auth != AuthMethodEnum.SSO:
                return abort(403, description=AccessRefusalReason.NOT_SSO_SESSION)

            entity_lookups = [
                "collection_id",
                "report_id",
                "form_id",
                "component_id",
                "question_id",
                "group_id",
                "expression_id",
            ]
            for entity_lookup in entity_lookups:
                if entity_lookup in kwargs and (entity_id := cast(uuid.UUID, kwargs[entity_lookup])) is not None:
                    break
            else:
                raise ValueError("Collection/Report/Form/Component/Expression ID required.")

            # raises a 404 if the entity doesn't exist; more appropriate than 403 on non-existent thing
            if entity_lookup == "form_id":
                form = get_form_by_id(entity_id)
                collection = form.collection
            elif entity_lookup in {"component_id", "question_id", "group_id"}:
                question = get_component_by_id(entity_id)
                collection = question.form.collection
            elif entity_lookup == "expression_id":
                expression = get_expression_by_id(entity_id)
                collection = expression.question.form.collection
            else:
                collection = get_collection(entity_id)

            user = interfaces.user.get_current_user()
            if not AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id):
                # TODO: FSPT-549 - Reliably show flash messages everywhere, currently these just ... won't show up
                flash(
                    f"You cannot edit the “{collection.name}” {collection.type} as it is {collection.status}",
                    "error",
                )
                match collection.type:
                    case CollectionType.APPLICATION:
                        return redirect(
                            url_for("deliver_grant_funding.list_pre_award_forms", grant_id=collection.grant_id)
                        )
                    case CollectionType.MONITORING_REPORT:
                        return redirect(url_for("deliver_grant_funding.list_reports", grant_id=collection.grant_id))
                    case _:
                        raise ValueError(f"Unknown collection type: {collection.type}")

            return func(*args, **kwargs)

        return is_deliver_grant_funding_user(wrapped)

    return decorator


def has_access_grant_recipient_role[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `access_grant_funding_login_required`, so we know that `current_user`
        # exists and is not an anonymous user (ie a user is definitely logged-in).

        if not AuthorisationHelper.has_access_grant_recipient_role(user=interfaces.user.get_current_user()):
            return abort(403, description=AccessRefusalReason.NO_GRANT_RECIPIENT_ROLE)

        return func(*args, **kwargs)

    return access_grant_funding_login_required(wrapper)


def is_access_org_member[**P](
    func: Callable[P, ResponseReturnValue],
) -> Callable[P, ResponseReturnValue]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
        # This decorator is itself wrapped by `login_required`, so we know that `current_user` exists and is
        # not an anonymous user (ie a user is definitely logged-in) if we get here.

        if "organisation_id" not in kwargs or (organisation_id := cast(uuid.UUID, kwargs["organisation_id"])) is None:
            raise ValueError("Organisation ID required.")

        # check it exists raising 404 otherwise
        organisation = get_organisation(organisation_id)
        if not AuthorisationHelper.has_access_org_access(
            user=interfaces.user.get_current_user(), organisation_id=organisation.id
        ):
            return abort(403, description=AccessRefusalReason.NOT_ACCESS_ORG_MEMBER)

        # Deliver users testing Access can see grants with any status
        if grant_id := cast(uuid.UUID, kwargs.get("grant_id", None)):
            grant = get_grant(grant_id=grant_id)

            # Deliver users testing Access can see non-LIVE grants
            if AuthorisationHelper.is_deliver_user_testing_access(interfaces.user.get_current_user()):
                pass  # Allow any grant status for testing
            elif not grant.status == GrantStatusEnum.LIVE:
                current_app.logger.warning(
                    "User %(user_id)s requesting reports for grant %(grant_id)s but status is %(grant_status)s",
                    {
                        "user_id": interfaces.user.get_current_user().id,
                        "grant_id": grant_id,
                        "grant_status": grant.status,
                    },
                )
                return abort(404)
        return func(*args, **kwargs)

    return access_grant_funding_login_required(wrapper)


def has_feature_flag_enabled(
    flag: FeatureFlagBase,
) -> Callable[[Callable[..., ResponseReturnValue]], Callable[..., ResponseReturnValue]]:
    def decorator[**P](func: Callable[P, ResponseReturnValue]) -> Callable[P, ResponseReturnValue]:
        @functools.wraps(func)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ResponseReturnValue:
            if not flag.is_enabled:
                return abort(404)
            return func(*args, **kwargs)

        return wrapped

    return decorator
