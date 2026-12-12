from functools import partial
from uuid import UUID

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue

from app.access_grant_funding.forms import AddGrantTeamMemberForm, EligibleOrganisationSelectionForm, UserNameForm
from app.access_grant_funding.helpers import (
    emit_public_sign_up_metric_once,
    get_sign_up_modes,
    sign_up_with_matched_organisation,
)
from app.access_grant_funding.routes import access_grant_funding_blueprint
from app.access_grant_funding.session_models import (
    CreateOrganisationSession,
    MatchedOrganisationSession,
    start_public_sign_up,
)
from app.common.auth.authorisation_helper import AuthorisationHelper
from app.common.auth.decorators import (
    access_grant_funding_login_required,
    can_invite_access_grant_team_member,
    collection_is_open_for_sign_up,
    has_access_grant_recipient_role,
    has_access_grant_role,
    is_access_org_member,
    is_signing_up,
    requires_passed_eligibility,
)
from app.common.collections.runner import EligibilityFormRunner
from app.common.data import interfaces
from app.common.data.interfaces.collections import get_collection_by_slug
from app.common.data.interfaces.grant_recipients import get_grant_recipient, get_grant_recipient_or_none
from app.common.data.interfaces.grants import get_grant, get_grant_by_slug
from app.common.data.interfaces.organisations import get_matched_organisations, get_organisation
from app.common.data.interfaces.user import upsert_user_by_email
from app.common.data.types import RoleEnum, SubmissionModeEnum
from app.common.forms import GenericSubmitForm
from app.common.helpers.collections import (
    QuestionNotFoundError,
    SubmissionHelper,
    get_or_create_unclaimed_submission,
    get_or_create_unclaimed_submission_id,
    get_unclaimed_submission_for_user,
)
from app.common.markdown import convert_text_to_govuk_markup
from app.constants import (
    SESSION_CREATE_ORGANISATION,
    SESSION_MATCHED_ORGANISATION,
    SESSION_NEW_ANONYMOUS_SESSION_REQUESTED,
)
from app.extensions import auto_commit_after_request, notification_service
from app.metrics import MetricEventName
from app.types import FlashMessageType


@access_grant_funding_blueprint.route("/", methods=["GET"])
@access_grant_funding_login_required
def index() -> ResponseReturnValue:
    user = interfaces.user.get_current_user()

    grant_recipients = user.get_grant_recipients()

    if not grant_recipients:
        current_app.logger.error("Authorised user has no access to organisation or grants")
        return abort(403)

    unique_org_ids = {grant_recipient.organisation_id for grant_recipient in grant_recipients}

    if len(unique_org_ids) == 1:
        unique_grant_ids = {grant_recipient.grant_id for grant_recipient in grant_recipients}
        if len(unique_grant_ids) == 1:
            grant_recipient = grant_recipients[0]
            return redirect(
                url_for(
                    "access_grant_funding.list_collections",
                    organisation_id=grant_recipient.organisation.id,
                    grant_id=grant_recipient.grant.id,
                )
            )
        else:
            return redirect(
                url_for("access_grant_funding.list_grants", organisation_id=grant_recipients[0].organisation.id)
            )
    else:
        return redirect(url_for("access_grant_funding.list_organisations"))


@access_grant_funding_blueprint.route("/organisation/<uuid:organisation_id>/grants", methods=["GET"])
@is_access_org_member
def list_grants(organisation_id: UUID) -> ResponseReturnValue:
    user = interfaces.user.get_current_user()
    organisation = get_organisation(organisation_id=organisation_id)
    grants = [
        grant_recipient.grant for grant_recipient in user.get_grant_recipients(limit_to_organisation_id=organisation_id)
    ]
    grants.sort(key=lambda grant: grant.name)
    return render_template("access_grant_funding/grant_list.html", grants=grants, organisation=organisation)


@access_grant_funding_blueprint.route("/organisations", methods=["GET"])
@has_access_grant_recipient_role
def list_organisations() -> ResponseReturnValue:
    user = interfaces.user.get_current_user()
    grant_recipients = user.get_grant_recipients()

    unique_orgs = {gr.organisation for gr in grant_recipients}
    sorted_orgs = sorted(list(unique_orgs), key=lambda org: org.name)

    if len(sorted_orgs) == 1:
        return redirect(url_for("access_grant_funding.list_grants", organisation_id=sorted_orgs[0].id))

    return render_template("access_grant_funding/organisation_list.html", organisations=sorted_orgs)


@access_grant_funding_blueprint.route(
    "/organisation/<uuid:organisation_id>/grants/<uuid:grant_id>/users", methods=["GET"]
)
@has_access_grant_role(RoleEnum.MEMBER)
def list_grant_team(organisation_id: UUID, grant_id: UUID) -> ResponseReturnValue:
    organisation = get_organisation(organisation_id=organisation_id)
    grant_recipient = get_grant_recipient(grant_id, organisation_id)

    data_providers = grant_recipient.data_providers
    certifiers = list(grant_recipient.certifiers)
    users = sorted(set(data_providers + certifiers), key=lambda user: (0 if user in data_providers else 1, user.name))

    return render_template(
        "access_grant_funding/grant_team.html",
        users=users,
        invitations=interfaces.user.get_usable_invitations_for_grant_recipient(grant_recipient),
        organisation=organisation,
        grant_recipient=grant_recipient,
        service_desk_url=current_app.config["ACCESS_SERVICE_DESK_URL"],
    )


@access_grant_funding_blueprint.route(
    "/organisation/<uuid:organisation_id>/grants/<uuid:grant_id>/users/add", methods=["GET", "POST"]
)
@can_invite_access_grant_team_member
@auto_commit_after_request
def add_grant_team_member(organisation_id: UUID, grant_id: UUID) -> ResponseReturnValue:
    organisation = get_organisation(organisation_id=organisation_id)
    grant_recipient = get_grant_recipient(grant_id, organisation_id)

    form = AddGrantTeamMemberForm()
    if form.validate_on_submit():
        assert form.email_address.data
        user_to_add = interfaces.user.get_user_by_email(form.email_address.data)
        if user_to_add is None:
            assert form.full_name.data
            invitation = interfaces.user.create_invitation(
                email=form.email_address.data,
                permissions=[RoleEnum.DATA_PROVIDER],
                grant=grant_recipient.grant,
                organisation=organisation,
                name=form.full_name.data,
                by_user=interfaces.user.get_current_user(),
            )
            notification_service.send_access_grant_team_member_invited(invitation, grant_recipient=grant_recipient)
            flash(
                {"user_name": invitation.name},  # ty: ignore[invalid-argument-type]
                FlashMessageType.ACCESS_TEAM_MEMBER_INVITED,
            )
            return redirect(
                url_for("access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant_id)
            )

        else:
            if not user_to_add.name:
                upsert_user_by_email(form.email_address.data, name=form.full_name.data)

        if AuthorisationHelper.is_access_grant_member(grant_recipient, user_to_add):
            form.email_address.errors.append(  # ty: ignore[missing-attribute]
                f"This user already has access to {grant_recipient.grant.name}"
            )
        else:
            interfaces.user.add_permissions_to_user(
                user=user_to_add,
                permissions=[RoleEnum.DATA_PROVIDER],
                organisation=organisation,
                grant=grant_recipient.grant,
                by_user=interfaces.user.get_current_user(),
            )
            notification_service.send_access_grant_team_member_added(user_to_add.email, grant_recipient=grant_recipient)
            flash(
                {"user_name": user_to_add.name},  # ty: ignore[invalid-argument-type]
                FlashMessageType.ACCESS_TEAM_MEMBER_ADDED,
            )
            return redirect(
                url_for("access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant_id)
            )

    return render_template(
        "access_grant_funding/add_grant_team_member.html",
        form=form,
        organisation=organisation,
        grant_recipient=grant_recipient,
        service_desk_url=current_app.config["ACCESS_SERVICE_DESK_URL"],
    )


@access_grant_funding_blueprint.route(
    "/organisation/<uuid:organisation_id>/grants/<uuid:grant_id>/users/<uuid:user_id>/remove", methods=["GET", "POST"]
)
@can_invite_access_grant_team_member
@auto_commit_after_request
def remove_grant_team_member(organisation_id: UUID, grant_id: UUID, user_id: UUID) -> ResponseReturnValue:
    grant_recipient = get_grant_recipient(grant_id, organisation_id)
    organisation = grant_recipient.organisation

    user = interfaces.user.get_user(user_id)
    user_role = interfaces.user.get_user_role(user, organisation.id, grant_recipient.grant_id) if user else None
    current_user = interfaces.user.get_current_user()

    if (
        user is None
        or user.id == current_user.id
        or user_role is None
        or RoleEnum.DATA_PROVIDER not in user_role.permissions
    ):
        return abort(404)

    form = GenericSubmitForm()
    if form.validate_on_submit():
        interfaces.user.remove_permissions_from_user(
            user=user,
            permissions=[RoleEnum.DATA_PROVIDER, RoleEnum.MEMBER],
            organisation=organisation,
            grant=grant_recipient.grant,
            by_user=current_user,
        )
        notification_service.send_access_team_member_removed(email_address=user.email, grant_recipient=grant_recipient)
        flash(
            {  # ty: ignore[invalid-argument-type]
                "user_name": user.name,
                "user_email": user.email,
            },
            FlashMessageType.ACCESS_TEAM_MEMBER_REMOVED,
        )
        return redirect(
            url_for("access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant_id)
        )

    return render_template(
        "access_grant_funding/remove_grant_team_member.html",
        form=form,
        organisation=organisation,
        grant_recipient=grant_recipient,
        user=user,
    )


@access_grant_funding_blueprint.route("/accessibility-statement")
def accessibility_statement() -> ResponseReturnValue:
    return render_template("access_grant_funding/accessibility-statement.html")


@access_grant_funding_blueprint.route("/cookies")
def cookies() -> ResponseReturnValue:
    return render_template("access_grant_funding/cookies.html")


@access_grant_funding_blueprint.route("/privacy-notice")
@access_grant_funding_blueprint.route("/privacy-notice/<uuid:grant_id>")
def privacy_notice(grant_id: UUID | None = None) -> ResponseReturnValue:
    grant = get_grant(grant_id) if grant_id else None
    privacy_policy_renderer = partial(
        convert_text_to_govuk_markup,
        heading_level_start=3,
        heading_level_end=4,
        heading_level_classes=("govuk-heading-m", "govuk-heading-s"),
    )
    return render_template(
        "access_grant_funding/privacy-notice.html", grant=grant, privacy_policy_renderer=privacy_policy_renderer
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/public-sign-up", methods=["GET"]
)
@is_signing_up
@auto_commit_after_request
def public_sign_up_router(grant_slug: str, collection_slug: str) -> ResponseReturnValue:
    destination = request.args.get("destination", "start")
    if destination not in ("start", "end"):
        abort(400)

    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)
    eligibility_form = collection.eligibility_form

    if eligibility_form is not None and eligibility_form.components:
        user = interfaces.user.get_current_user()
        modes = get_sign_up_modes(user)

        submission_helper = get_or_create_unclaimed_submission(user, collection, modes.submission)

        question = (
            submission_helper.get_first_question_for_form(eligibility_form)
            if destination == "start"
            else submission_helper.get_last_question_for_form(eligibility_form)
        )
        if question is not None:
            return redirect(
                url_for(
                    "access_grant_funding.public_sign_up_eligibility_question",
                    grant_slug=grant_slug,
                    collection_slug=collection_slug,
                    question_id=question.id,
                )
            )

    return redirect(
        url_for(
            "access_grant_funding.eligible_to_apply",
            grant_slug=grant_slug,
            collection_slug=collection_slug,
        )
    )


@access_grant_funding_blueprint.route("/grant/<string:grant_slug>/<string:collection_slug>", methods=["GET", "POST"])
@collection_is_open_for_sign_up
def public_sign_up_start_page(grant_slug: str, collection_slug: str) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)
    if "_user_id" not in session:
        session[SESSION_NEW_ANONYMOUS_SESSION_REQUESTED] = True

    form = GenericSubmitForm()
    if form.validate_on_submit():
        # Deliver users testing this journey skip the magic link journey
        user = interfaces.user.get_current_user()
        modes = get_sign_up_modes(user)
        if user.is_authenticated and AuthorisationHelper.is_deliver_user_testing_access(user):
            return redirect(
                url_for(
                    "access_grant_funding.public_sign_up_router",
                    grant_slug=grant_slug,
                    collection_slug=collection_slug,
                )
            )

        start_public_sign_up(collection.id)
        emit_public_sign_up_metric_once(MetricEventName.PUBLIC_SIGN_UP_STARTED, modes, collection=collection)
        return redirect(
            url_for(
                "auth.collection_request_a_link_to_public_sign_up",
                grant_slug=grant_slug,
                collection_slug=collection_slug,
            )
        )

    return render_template(
        "access_grant_funding/public_sign_up_start_page.html",
        grant=grant,
        collection=collection,
        form=form,
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/<uuid:organisation_id>/already-applying", methods=["GET"]
)
@is_signing_up
def already_applying(grant_slug: str, collection_slug: str, organisation_id: UUID) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)
    organisation = get_organisation(organisation_id=organisation_id)

    if get_grant_recipient_or_none(grant.id, organisation.id) is None:
        abort(404)

    return render_template(
        "access_grant_funding/already_applying.html",
        grant=grant,
        collection=collection,
        organisation=organisation,
        service_desk_url=current_app.config["ACCESS_SERVICE_DESK_URL"],
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligible-to-apply", methods=["GET", "POST"]
)
@requires_passed_eligibility
@auto_commit_after_request
def eligible_to_apply(grant_slug: str, collection_slug: str) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

    user = interfaces.user.get_current_user()
    email_domain = user.email_domain

    modes = get_sign_up_modes(user)
    matched_orgs = get_matched_organisations(user, email_domain, grant=grant, mode=modes.organisation)

    emit_public_sign_up_metric_once(MetricEventName.PUBLIC_SIGN_UP_ELIGIBLE, modes, collection=collection)
    if matched_orgs.invite_matched_orgs:
        emit_public_sign_up_metric_once(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_INVITATION_AVAILABLE,
            modes,
            collection=collection,
        )
    if matched_orgs.role_matched_orgs:
        emit_public_sign_up_metric_once(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_ORGANISATION_ROLE_AVAILABLE, modes, collection=collection
        )
    if matched_orgs.domain_matched_orgs:
        emit_public_sign_up_metric_once(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_EMAIL_DOMAIN_AVAILABLE, modes, collection=collection
        )
    if matched_orgs.all():
        emit_public_sign_up_metric_once(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_EXISTING_ORGANISATION_AVAILABLE, modes, collection=collection
        )

    # No organisations matched, show message and let the user start setting up a new organisation
    if len(matched_orgs.all()) == 0:
        form = GenericSubmitForm()
        if form.validate_on_submit():
            session[SESSION_CREATE_ORGANISATION] = CreateOrganisationSession.start(
                collection_id=collection.id,
                user=user,
            ).to_session_dict()
            return redirect(
                url_for(
                    "access_grant_funding.create_organisation_type",
                    grant_slug=grant_slug,
                    collection_slug=collection_slug,
                )
            )
        return render_template(
            "access_grant_funding/eligible_to_apply.html",
            grant=grant,
            collection=collection,
            form=form,
            service_desk_url=current_app.config["ACCESS_SERVICE_DESK_URL"],
        )

    form = EligibleOrganisationSelectionForm(
        matched_orgs.invite_matched_orgs,
        matched_orgs.unduplicated_role_matched_orgs(),
        matched_orgs.unduplicated_domain_matched_orgs(),
        email_domain,
    )

    if form.validate_on_submit():
        selected = form.organisation.data
        # If user selected to set up a new organisation
        if selected == form.SIGN_UP_NEW_ORGANISATION_VALUE:
            session[SESSION_CREATE_ORGANISATION] = CreateOrganisationSession.start(
                collection_id=collection.id,
                user=user,
            ).to_session_dict()
            return redirect(
                url_for(
                    "access_grant_funding.create_organisation_type",
                    grant_slug=grant_slug,
                    collection_slug=collection_slug,
                )
            )
        organisation = get_organisation(UUID(selected))

        if not AuthorisationHelper.user_has_matched_organisation(
            user, organisation.id, grant=grant, mode=modes.organisation
        ):
            current_app.logger.warning(
                "User %(user_id)s submitted an organisation not in their matched list", {"user_id": user.id}
            )
            return abort(403)

        return sign_up_with_matched_organisation(
            user=user, grant=grant, collection=collection, organisation=organisation, modes=modes
        )

    return render_template(
        "access_grant_funding/eligible_to_apply.html",
        grant=grant,
        collection=collection,
        organisations=matched_orgs,
        form=form,
        service_desk_url=current_app.config["ACCESS_SERVICE_DESK_URL"],
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligible-to-apply/your-full-name", methods=["GET", "POST"]
)
@requires_passed_eligibility
@auto_commit_after_request
def eligible_to_apply_user_name(grant_slug: str, collection_slug: str) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

    eligible_to_apply_url = url_for(
        "access_grant_funding.eligible_to_apply", grant_slug=grant_slug, collection_slug=collection_slug
    )

    matched_session = MatchedOrganisationSession.from_session(
        collection_id=collection.id, session_data=session.get(SESSION_MATCHED_ORGANISATION, {})
    )
    if matched_session is None:
        return redirect(eligible_to_apply_url)

    user = interfaces.user.get_current_user()

    # skip this page if we already have a name for the user on the model
    if user.name:
        return redirect(eligible_to_apply_url)

    modes = get_sign_up_modes(user)
    organisation = get_organisation(matched_session.organisation_id)

    if not AuthorisationHelper.user_has_matched_organisation(
        user, organisation.id, grant=grant, mode=modes.organisation
    ):
        current_app.logger.warning(
            "User %(user_id)s submitted an organisation not in their matched list", {"user_id": user.id}
        )
        return abort(403)

    form = UserNameForm()
    if form.validate_on_submit():
        assert form.user_name.data is not None
        interfaces.user.set_user_name(user, form.user_name.data)
        return sign_up_with_matched_organisation(
            user=user, grant=grant, collection=collection, organisation=organisation, modes=modes
        )

    return render_template(
        "access_grant_funding/user_name.html",
        form=form,
        grant=grant,
        collection=collection,
        back_link_href=eligible_to_apply_url,
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligibility/<uuid:question_id>", methods=["GET", "POST"]
)
@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligibility/<uuid:question_id>/<any('clear'):action>",
    methods=["GET", "POST"],
)
@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligibility/<uuid:question_id>/<int:add_another_index>",
    methods=["GET", "POST"],
)
@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligibility/<uuid:question_id>/<int:add_another_index>/<any('remove', 'clear'):action>",  # noqa: E501
    methods=["GET", "POST"],
)
@is_signing_up
@auto_commit_after_request
def public_sign_up_eligibility_question(
    grant_slug: str,
    collection_slug: str,
    question_id: UUID,
    add_another_index: int | None = None,
    action: str | None = None,
) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)

    if collection.eligibility_form is None:
        abort(404)

    user = interfaces.user.get_current_user()
    is_deliver_testing = AuthorisationHelper.is_deliver_user_testing_access(user)
    submission_mode = SubmissionModeEnum.TEST if is_deliver_testing else SubmissionModeEnum.LIVE
    check_entries = request.args.get("check_entries", type=int)

    submission_id = get_or_create_unclaimed_submission_id(user, collection, submission_mode)

    runner = EligibilityFormRunner.load(
        submission_id=submission_id,
        question_id=question_id,
        add_another_index=add_another_index,
        is_removing=action == "remove",
        is_clearing=action == "clear",
        check_entries=check_entries,
    )

    if not runner.validate_can_show_question_page():
        # If question is not visible, e.g. after changing the answer to an earlier
        # conditional question. Redirect the user away.
        return redirect(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant_slug,
                collection_slug=collection_slug,
            )
        )

    if (
        runner.question_with_add_another_summary_form
        and runner.question_with_add_another_summary_form.validate_on_submit()
    ):
        # todo: review the logic here, almost everything here feels like it should be encapsulated
        #       in the runner with increasing workarounds here
        success = True
        if runner.is_removing:
            success = runner.save_add_another()
        elif not runner.add_another_summary_context:
            # todo: save question answer could aways no-op if theres nothing to save which would make this code
            #       more straight forward
            success = runner.save_question_answer(user)

        if success:
            ineligible_answer = runner.submission.find_first_ineligible_answer(collection.eligibility_form)
            if ineligible_answer:
                ineligible_question, ineligible_add_another_index = ineligible_answer
                return redirect(
                    url_for(
                        "access_grant_funding.public_sign_up_ineligible",
                        grant_slug=grant_slug,
                        collection_slug=collection_slug,
                        question_id=ineligible_question.id,
                        add_another_index=ineligible_add_another_index,
                    )
                )

            return redirect(runner.next_url)

    return render_template(
        "access_grant_funding/public_sign_up_eligibility_question.html",
        grant=grant,
        collection=collection,
        runner=runner,
    )


@access_grant_funding_blueprint.route(
    "/grant/<string:grant_slug>/<string:collection_slug>/eligibility/<uuid:question_id>/ineligible", methods=["GET"]
)
@is_signing_up
def public_sign_up_ineligible(grant_slug: str, collection_slug: str, question_id: UUID) -> ResponseReturnValue:
    grant = get_grant_by_slug(grant_slug)
    collection = get_collection_by_slug(grant_id=grant.id, slug=collection_slug)
    add_another_index = request.args.get("add_another_index", type=int)

    user = interfaces.user.get_current_user()
    modes = get_sign_up_modes(user)
    unclaimed_submission = get_unclaimed_submission_for_user(user, collection, modes.submission)
    # If there is no unclaimed submission, we redirect them away
    if unclaimed_submission is None:
        return redirect(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant_slug,
                collection_slug=collection_slug,
            )
        )

    submission_helper = SubmissionHelper.load(unclaimed_submission.id)

    # If the question is not found, we return a 404 error
    try:
        question = submission_helper.get_question(question_id)
    except QuestionNotFoundError as e:
        current_app.logger.warning(
            "Ineligible page could not load submission %(submission_id)s: %(error)s",
            {"submission_id": unclaimed_submission.id, "error": str(e)},
        )
        abort(404)

    answer = submission_helper.cached_get_answer_for_question(question.id, add_another_index=add_another_index)

    # If the answer is None, it means the user has not answered the question yet
    # we redirect them back to the question page
    if answer is None:
        return redirect(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant_slug,
                collection_slug=collection_slug,
                question_id=question.id,
                add_another_index=add_another_index,
            )
        )

    emit_public_sign_up_metric_once(MetricEventName.PUBLIC_SIGN_UP_INELIGIBLE, modes, collection=collection)

    return render_template(
        "access_grant_funding/public_sign_up_ineligible.html",
        grant=grant,
        collection=collection,
        question=question,
        answer=answer,
        add_another_index=add_another_index,
    )
