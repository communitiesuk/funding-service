import logging
import uuid
from datetime import datetime

import pytest
from flask import Response, g, session
from flask_login import AnonymousUserMixin
from pytz import utc
from werkzeug.exceptions import Forbidden

from app import AuthorisationHelper, CollectionStatusEnum
from app.common.auth.authorisation_helper import AccessRefused, _signature, authorise, refusal_redirects_to
from app.common.data.types import (
    AuthMethodEnum,
    MatchedOrganisations,
    OrganisationModeEnum,
    RoleEnum,
    SubmissionModeEnum,
)
from app.common.exceptions import RedirectException
from app.extensions import auto_commit_after_request
from tests.utils import get_access_refusals


class TestAuthorisationHelper:
    @pytest.fixture
    def grant(self, factories):
        return factories.grant.build()

    @pytest.mark.parametrize(
        "name, last_logged_in, expected",
        [
            ("John", datetime.now(utc), True),
            ("John", None, False),
            (None, datetime.now(utc), True),
            (None, None, False),
        ],
    )
    def test_has_logged_in(self, factories, name, last_logged_in, expected):
        user = factories.user.build(name=name, last_logged_in_at_utc=last_logged_in)
        assert AuthorisationHelper.has_logged_in(user) is expected

    @pytest.mark.parametrize(
        "role, has_grant_linked_to_role, expected",
        [
            (RoleEnum.ADMIN, False, True),
            (RoleEnum.ADMIN, True, False),
            (RoleEnum.MEMBER, True, False),
        ],
    )
    def test_is_platform_admin(self, factories, role, has_grant_linked_to_role, expected):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[role], has_grant=has_grant_linked_to_role)
        assert AuthorisationHelper.is_platform_admin(user) is expected

    def test_is_platform_admin_works_for_anonymous_user(self):
        assert AuthorisationHelper.is_platform_admin(AnonymousUserMixin()) is False

    @pytest.mark.parametrize(
        "role, has_grant_linked_to_role, has_organisation_linked, expected",
        [
            (RoleEnum.MEMBER, False, False, True),
            (RoleEnum.MEMBER, True, False, False),
            (RoleEnum.MEMBER, False, True, False),
            (RoleEnum.ADMIN, False, False, True),
        ],
    )
    def test_is_platform_member(self, factories, role, has_grant_linked_to_role, has_organisation_linked, expected):
        user = factories.user.build()
        organisation = factories.organisation.build() if has_organisation_linked else None
        factories.user_role.build(
            user=user,
            permissions=[role],
            has_grant=has_grant_linked_to_role,
            organisation=organisation,
        )
        assert AuthorisationHelper.is_platform_member(user) is expected

    def test_is_platform_member_works_for_anonymous_user(self):
        assert AuthorisationHelper.is_platform_member(AnonymousUserMixin()) is False

    @pytest.mark.parametrize(
        "role, has_organisation_linked, can_manage_grants, expected",
        [
            (RoleEnum.ADMIN, True, True, True),
            (RoleEnum.ADMIN, True, False, False),
            (RoleEnum.MEMBER, True, True, False),
        ],
    )
    def test_is_deliver_org_admin(self, factories, role, has_organisation_linked, can_manage_grants, expected):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=can_manage_grants)
        factories.user_role.build(user=user, permissions=[role], organisation=organisation, grant=None)
        assert AuthorisationHelper.is_deliver_org_admin(user) is expected

    def test_is_deliver_org_admin_with_grant_id_set(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=True)
        grant = factories.grant.build(organisation=organisation)
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], organisation=organisation, grant=grant)
        assert AuthorisationHelper.is_deliver_org_admin(user) is False

    def test_is_deliver_org_admin_platform_admin_overrides(self, factories):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], organisation=None, grant=None)
        assert AuthorisationHelper.is_deliver_org_admin(user) is True

    def test_is_deliver_org_admin_works_for_anonymous_user(self):
        assert AuthorisationHelper.is_deliver_org_admin(AnonymousUserMixin()) is False

    @pytest.mark.parametrize(
        "role, can_manage_grants, expected",
        [
            (RoleEnum.ADMIN, True, True),
            (RoleEnum.ADMIN, False, False),
            (RoleEnum.MEMBER, True, True),
        ],
    )
    def test_is_deliver_org_member(self, factories, role, can_manage_grants, expected):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=can_manage_grants)
        factories.user_role.build(user=user, permissions=[role], organisation=organisation, grant=None)
        assert AuthorisationHelper.is_deliver_org_member(user) is expected

    def test_is_deliver_org_member_with_grant_id_set(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=True)
        grant = factories.grant.build(organisation=organisation)
        factories.user_role.build(user=user, permissions=[RoleEnum.MEMBER], organisation=organisation, grant=grant)
        assert AuthorisationHelper.is_deliver_org_member(user) is False

    def test_is_deliver_org_member_platform_admin_overrides(self, factories):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], organisation=None, grant=None)
        assert AuthorisationHelper.is_deliver_org_member(user) is True

    def test_is_deliver_org_member_works_for_anonymous_user(self):
        assert AuthorisationHelper.is_deliver_org_member(AnonymousUserMixin()) is False

    @pytest.mark.parametrize(
        "role, expected",
        [
            (RoleEnum.ADMIN, True),
            (RoleEnum.MEMBER, False),
        ],
    )
    def test_is_deliver_grant_admin_correct_grant(self, factories, role, expected, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        factories.user_role.build(user=user, permissions=[role], grant=grant)
        assert AuthorisationHelper.is_deliver_grant_admin(user=user, grant_id=grant.id) is expected

    @pytest.mark.parametrize(
        "role",
        [
            (RoleEnum.ADMIN),
            (RoleEnum.MEMBER),
        ],
    )
    def test_is_deliver_grant_admin_incorrect_grant(self, factories, role, mocker):
        user = factories.user.build()
        grant1 = factories.grant.build()
        grant2 = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant2)
        factories.user_role.build(user=user, permissions=[role], grant=grant1)
        assert AuthorisationHelper.is_deliver_grant_admin(user=user, grant_id=grant2.id) is False

    @pytest.mark.parametrize(
        "role, expected",
        [
            (RoleEnum.ADMIN, True),
            (RoleEnum.MEMBER, False),
        ],
    )
    def test_is_deliver_grant_admin_for_grant_roles(self, factories, role, expected, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        factories.user_role.build(user=user, permissions=[role], grant=grant)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        assert AuthorisationHelper.is_deliver_grant_admin(user=user, grant_id=grant.id) is expected

    def test_is_deliver_grant_admin_if_platform_admin(self, factories, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        assert AuthorisationHelper.is_deliver_grant_admin(user=user, grant_id=grant.id) is False
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN])
        assert AuthorisationHelper.is_deliver_grant_admin(user=user, grant_id=grant.id) is True

    @pytest.mark.parametrize(
        "role",
        [
            RoleEnum.ADMIN,
            RoleEnum.MEMBER,
        ],
    )
    def test_is_deliver_grant_member_true(self, factories, role, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        factories.user_role.build(user=user, permissions=[role], grant=grant)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        assert AuthorisationHelper.is_deliver_grant_member(user=user, grant_id=grant.id)

    @pytest.mark.parametrize("role", [RoleEnum.ADMIN, RoleEnum.MEMBER])
    def test_is_deliver_grant_member_false_member_of_different_grant(self, factories, role, mocker):
        user = factories.user.build()
        grants = factories.grant.build_batch(2)
        factories.user_role.build(user=user, permissions=[role], grant=grants[0])
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grants[1])
        assert AuthorisationHelper.is_deliver_grant_member(user=user, grant_id=grants[1].id) is False

    def test_is_deliver_grant_member_false_not_got_member_role(self, factories, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        assert AuthorisationHelper.is_deliver_grant_member(user=user, grant_id=grant.id) is False

    def test_is_deliver_grant_member_overriden_by_platform_admin(self, factories, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], grant=None)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)
        assert AuthorisationHelper.is_deliver_grant_member(user=user, grant_id=grant.id) is True

    @pytest.mark.parametrize(
        "role, expected",
        [
            (RoleEnum.ADMIN, True),
            (RoleEnum.MEMBER, True),
            ("S151_OFFICER", pytest.raises(ValueError)),
        ],
    )
    def test_has_deliver_grant_role(self, factories, role, expected, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        factories.user_role.build(user=user, permissions=[role], grant=grant)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        if isinstance(expected, bool):
            assert AuthorisationHelper.has_deliver_grant_role(user=user, grant_id=grant.id, role=role) is expected
        else:
            with expected:
                AuthorisationHelper.has_deliver_grant_role(user=user, grant_id=grant.id, role=role)

    @pytest.mark.parametrize(
        "collection_status",
        [status for status in CollectionStatusEnum if status != CollectionStatusEnum.DRAFT],
    )
    def test_can_edit_collection_returns_false_for_grant_admin_with_non_draft_collection(
        self, factories, mocker, collection_status
    ):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(grant=grant, status=collection_status)
        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.ADMIN], grant=grant, organisation=organisation
        )
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        assert AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id) is False

    def test_can_edit_collection_returns_true_for_grant_admin_with_draft_collection(self, factories, mocker):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(grant=grant, status=CollectionStatusEnum.DRAFT)
        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.ADMIN], grant=grant, organisation=organisation
        )
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        assert AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id) is True

    def test_can_edit_collection_returns_true_for_platform_admin_with_draft_collection(self, factories, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        collection = factories.collection.build(grant=grant, status=CollectionStatusEnum.DRAFT)
        user_role = factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], grant=None)
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        assert AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id) is True

    def test_can_edit_collection_returns_false_for_platform_admin_with_non_draft_collection(self, factories, mocker):
        user = factories.user.build()
        grant = factories.grant.build()
        collection = factories.collection.build(grant=grant, status=CollectionStatusEnum.OPEN)
        user_role = factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], grant=None)
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        assert AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id) is False

    def test_can_edit_collection_returns_false_for_anonymous_user(self, factories, mocker):
        collection = factories.collection.build(status=CollectionStatusEnum.DRAFT)
        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)

        assert AuthorisationHelper.can_edit_collection(user=AnonymousUserMixin(), collection_id=collection.id) is False

    def test_can_edit_collection_returns_false_for_grant_member(self, factories, mocker):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(grant=grant, status=CollectionStatusEnum.DRAFT)
        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.MEMBER], grant=grant, organisation=organisation
        )
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        assert AuthorisationHelper.can_edit_collection(user=user, collection_id=collection.id) is False

    def test_has_access_org_access_rejects_anonymous(self):
        assert (
            AuthorisationHelper.has_access_org_access(user=AnonymousUserMixin(), organisation_id=uuid.uuid4()) is False
        )

    def test_has_access_org_access(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build()
        non_member_organisation = factories.organisation.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.MEMBER], organisation=organisation, grant=None)

        assert AuthorisationHelper.has_access_org_access(user=user, organisation_id=organisation.id) is True
        assert AuthorisationHelper.has_access_org_access(user=user, organisation_id=non_member_organisation.id) is False

    def test_has_access_org_access_filters_for_deliver_only_user(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=True)
        factories.user_role.build(user=user, permissions=[RoleEnum.MEMBER], organisation=organisation, grant=None)

        assert AuthorisationHelper.has_access_org_access(user=user, organisation_id=organisation.id) is False

    def test_user_has_matched_organisation_true_for_role_matched(self, factories, mocker, grant):
        user = factories.user.build()
        organisation = factories.organisation.build()
        get_matched_organisations = mocker.patch(
            "app.common.auth.authorisation_helper.get_matched_organisations",
            return_value=MatchedOrganisations(
                invite_matched_orgs=[], role_matched_orgs=[organisation], domain_matched_orgs=[]
            ),
        )

        assert AuthorisationHelper.user_has_matched_organisation(user, organisation.id, grant=grant) is True
        get_matched_organisations.assert_called_once_with(
            user, user.email_domain, grant=grant, mode=OrganisationModeEnum.LIVE
        )

    def test_user_has_matched_organisation_true_for_domain_matched(self, factories, mocker, grant):
        user = factories.user.build()
        organisation = factories.organisation.build()
        mocker.patch(
            "app.common.auth.authorisation_helper.get_matched_organisations",
            return_value=MatchedOrganisations(
                invite_matched_orgs=[], role_matched_orgs=[], domain_matched_orgs=[organisation]
            ),
        )

        assert AuthorisationHelper.user_has_matched_organisation(user, organisation.id, grant=grant) is True

    def test_user_has_matched_organisation_false_for_unmatched_organisation(self, factories, mocker, grant):
        user = factories.user.build()
        organisation = factories.organisation.build()
        unmatched_organisation = factories.organisation.build()
        mocker.patch(
            "app.common.auth.authorisation_helper.get_matched_organisations",
            return_value=MatchedOrganisations(
                invite_matched_orgs=[], role_matched_orgs=[organisation], domain_matched_orgs=[]
            ),
        )

        assert AuthorisationHelper.user_has_matched_organisation(user, unmatched_organisation.id, grant=grant) is False

    def test_user_has_matched_organisation_false_when_no_matches(self, factories, mocker, grant):
        user = factories.user.build()
        mocker.patch(
            "app.common.auth.authorisation_helper.get_matched_organisations",
            return_value=MatchedOrganisations(invite_matched_orgs=[], role_matched_orgs=[], domain_matched_orgs=[]),
        )

        assert AuthorisationHelper.user_has_matched_organisation(user, uuid.uuid4(), grant=grant) is False

    def test_user_has_matched_organisation_false_for_anonymous_user(self, mocker, grant):
        get_matched_organisations = mocker.patch("app.common.auth.authorisation_helper.get_matched_organisations")

        assert (
            AuthorisationHelper.user_has_matched_organisation(AnonymousUserMixin(), uuid.uuid4(), grant=grant) is False
        )
        get_matched_organisations.assert_not_called()

    def test_user_has_matched_organisation_uses_the_given_mode(self, factories, mocker, grant):
        user = factories.user.build()
        organisation = factories.organisation.build()
        get_matched_organisations = mocker.patch(
            "app.common.auth.authorisation_helper.get_matched_organisations",
            return_value=MatchedOrganisations(
                invite_matched_orgs=[], role_matched_orgs=[organisation], domain_matched_orgs=[]
            ),
        )

        AuthorisationHelper.user_has_matched_organisation(
            user, organisation.id, grant=grant, mode=OrganisationModeEnum.TEST
        )

        get_matched_organisations.assert_called_once_with(
            user, user.email_domain, grant=grant, mode=OrganisationModeEnum.TEST
        )

    @pytest.mark.parametrize(
        "role, expected",
        [
            (RoleEnum.MEMBER, True),
            (RoleEnum.DATA_PROVIDER, True),
            (RoleEnum.CERTIFIER, True),
            ("UKNOWN ROLE", pytest.raises(ValueError)),
        ],
    )
    def test_has_access_grant_role(self, factories, role, expected):
        user = factories.user.build()
        grant_recipient = factories.grant_recipient.build()
        factories.user_role.build(
            user=user, permissions=[role], grant=grant_recipient.grant, organisation=grant_recipient.organisation
        )

        if isinstance(expected, bool):
            assert (
                AuthorisationHelper.has_access_grant_role(
                    user=user,
                    grant_recipient=grant_recipient,
                    role=role,
                )
                is expected
            )
        else:
            with expected:
                AuthorisationHelper.has_access_grant_role(
                    user=user,
                    grant_recipient=grant_recipient,
                    role=role,
                )

    @pytest.mark.parametrize(
        "role, method",
        [
            (RoleEnum.MEMBER, AuthorisationHelper.is_access_grant_member),
            (RoleEnum.DATA_PROVIDER, AuthorisationHelper.is_access_grant_data_provider),
            (RoleEnum.CERTIFIER, AuthorisationHelper.is_access_grant_certifier),
        ],
    )
    def test_is_access_grant_role_from_org(self, factories, role, method):
        user = factories.user.build()
        user2 = factories.user.build()
        grant_recipient = factories.grant_recipient.build()
        factories.user_role.build(user=user, permissions=[role], organisation=grant_recipient.organisation, grant=None)

        assert method(grant_recipient=grant_recipient, user=user) is True
        assert method(grant_recipient=grant_recipient, user=user2) is False

    @pytest.mark.parametrize(
        "role, method",
        [
            (RoleEnum.MEMBER, AuthorisationHelper.is_access_grant_member),
            (RoleEnum.DATA_PROVIDER, AuthorisationHelper.is_access_grant_data_provider),
            (RoleEnum.CERTIFIER, AuthorisationHelper.is_access_grant_certifier),
        ],
    )
    def test_is_access_grant_role_from_grant(self, factories, role, method):
        user = factories.user.build()
        user2 = factories.user.build()
        grant_recipient = factories.grant_recipient.build()
        factories.user_role.build(
            user=user,
            permissions=[role],
            organisation=grant_recipient.organisation,
            grant=grant_recipient.grant,
        )

        assert method(grant_recipient=grant_recipient, user=user) is True
        assert method(grant_recipient=grant_recipient, user=user2) is False

    def test_can_invite_access_grant_team_member(self, factories):
        data_provider = factories.user.build()
        certifier = factories.user.build()
        grant_recipient = factories.grant_recipient.build()
        factories.user_role.build(
            user=data_provider,
            permissions=[RoleEnum.DATA_PROVIDER],
            organisation=grant_recipient.organisation,
            grant=grant_recipient.grant,
        )
        factories.user_role.build(
            user=certifier,
            permissions=[RoleEnum.CERTIFIER],
            organisation=grant_recipient.organisation,
            grant=grant_recipient.grant,
        )

        assert (
            AuthorisationHelper.can_invite_access_grant_team_member(grant_recipient=grant_recipient, user=data_provider)
            is True
        )
        assert (
            AuthorisationHelper.can_invite_access_grant_team_member(grant_recipient=grant_recipient, user=certifier)
            is False
        )

    def test_can_invite_access_grant_team_member_rejects_anonymous(self, factories):
        grant_recipient = factories.grant_recipient.build()

        assert (
            AuthorisationHelper.can_invite_access_grant_team_member(
                grant_recipient=grant_recipient, user=AnonymousUserMixin()
            )
            is False
        )

    def test_has_access_grant_recipient_role_rejects_anonymous(self):
        assert AuthorisationHelper.has_access_grant_recipient_role(user=AnonymousUserMixin()) is False

    def test_has_access_grant_recipient_role(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.MEMBER], organisation=organisation, grant=None)

        assert AuthorisationHelper.has_access_grant_recipient_role(user=user) is True

    def test_has_access_grant_recipient_role_rejects_no_org_role(self, factories):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN], organisation=None, grant=None)

        assert AuthorisationHelper.has_access_grant_recipient_role(user=user) is False

    def test_has_access_grant_recipient_role_rejects_deliver_only_user(self, factories):
        user = factories.user.build()
        organisation = factories.organisation.build(can_manage_grants=True)
        factories.user_role.build(user=user, permissions=[RoleEnum.MEMBER], organisation=organisation, grant=None)

        assert AuthorisationHelper.has_access_grant_recipient_role(user=user) is False

    @pytest.mark.parametrize("user_fixture", ["platform_member_user", "deliver_org_admin_user"])
    def test_can_user_reopen_submission_is_false(self, factories, request, user_fixture, submission_submitted, mocker):
        user = request.getfixturevalue(user_fixture)
        mocker.patch(
            "app.common.auth.authorisation_helper.get_grant", return_value=submission_submitted.collection.grant
        )

        assert AuthorisationHelper.can_request_or_allow_changes(user, submission_submitted) is False

    @pytest.mark.parametrize("user_fixture", ["platform_admin_user", "grant_team_member_user"])
    def test_can_user_reopen_submission_is_true(self, factories, request, user_fixture, submission_submitted, mocker):
        user = request.getfixturevalue(user_fixture)
        mocker.patch(
            "app.common.auth.authorisation_helper.get_grant", return_value=submission_submitted.collection.grant
        )

        assert AuthorisationHelper.can_request_or_allow_changes(user, submission_submitted) is True

    @pytest.mark.parametrize("user_fixture", ["platform_member_user", "deliver_org_admin_user"])
    def test_can_validate_submission_is_false(self, factories, request, user_fixture, submission_submitted, mocker):
        user = request.getfixturevalue(user_fixture)
        mocker.patch(
            "app.common.auth.authorisation_helper.get_grant", return_value=submission_submitted.collection.grant
        )

        assert AuthorisationHelper.can_validate_submission(user, submission_submitted) is False

    @pytest.mark.parametrize("user_fixture", ["platform_admin_user", "grant_team_member_user"])
    def test_can_validate_submission_is_true(self, factories, request, user_fixture, submission_submitted, mocker):
        user = request.getfixturevalue(user_fixture)
        mocker.patch(
            "app.common.auth.authorisation_helper.get_grant", return_value=submission_submitted.collection.grant
        )

        assert AuthorisationHelper.can_validate_submission(user, submission_submitted) is True

    def test_can_request_or_allow_changes_is_true_for_org_member_on_test_submission(
        self, factories, deliver_org_admin_user, submission_submitted, mocker
    ):
        test_submission = factories.submission.build(
            mode=SubmissionModeEnum.TEST,
            collection__grant=submission_submitted.collection.grant,
        )
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=test_submission.collection.grant)

        assert AuthorisationHelper.can_request_or_allow_changes(deliver_org_admin_user, test_submission) is True

    def test_can_validate_submission_is_true_for_org_member_on_test_submission(
        self, factories, deliver_org_admin_user, submission_submitted, mocker
    ):
        test_submission = factories.submission.build(
            mode=SubmissionModeEnum.TEST,
            collection__grant=submission_submitted.collection.grant,
        )
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=test_submission.collection.grant)

        assert AuthorisationHelper.can_validate_submission(deliver_org_admin_user, test_submission) is True

    @pytest.mark.parametrize(
        "collection_status,exp_can_replace_dataset",
        [
            (CollectionStatusEnum.DRAFT, True),
            (CollectionStatusEnum.SCHEDULED, True),
            (CollectionStatusEnum.OPEN, True),
            (CollectionStatusEnum.CLOSED, False),
        ],
    )
    def test_can_replace_data_set_grant_admin(self, factories, collection_status, exp_can_replace_dataset, mocker):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(status=collection_status, grant=grant)
        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.ADMIN], grant=grant, organisation=organisation
        )
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        result = AuthorisationHelper.can_replace_dataset(user, collection.id)
        assert result is exp_can_replace_dataset

    @pytest.mark.parametrize(
        "collection_status,exp_can_replace_dataset",
        [
            (CollectionStatusEnum.DRAFT, True),
            (CollectionStatusEnum.SCHEDULED, True),
            (CollectionStatusEnum.OPEN, True),
            (CollectionStatusEnum.CLOSED, False),
        ],
    )
    def test_can_replace_data_set_platform_admin(self, factories, collection_status, exp_can_replace_dataset, mocker):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(status=collection_status, grant=grant)
        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.ADMIN], grant=None, organisation=organisation
        )
        user.roles = [user_role]

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        result = AuthorisationHelper.can_replace_dataset(user, collection.id)
        assert result is exp_can_replace_dataset

    @pytest.mark.parametrize(
        "collection_status",
        [
            (CollectionStatusEnum.DRAFT,),
            (CollectionStatusEnum.SCHEDULED,),
            (CollectionStatusEnum.OPEN,),
            (CollectionStatusEnum.CLOSED,),
        ],
    )
    def test_can_replace_data_set_false(self, factories, collection_status, mocker):
        user = factories.user.build()
        organisation = factories.organisation.build()
        grant = factories.grant.build(organisation=organisation)
        collection = factories.collection.build(status=collection_status, grant=grant)

        mocker.patch("app.common.auth.authorisation_helper.get_collection", return_value=collection)
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        result = AuthorisationHelper.can_replace_dataset(factories.user.build(), collection.id)
        assert result is False

        user_role = factories.user_role.build(
            user=user, permissions=[RoleEnum.ADMIN], grant=factories.grant.build(), organisation=organisation
        )
        user.roles = [user_role]
        result = AuthorisationHelper.can_replace_dataset(user, collection.id)
        assert result is False


class TestAuthorise:
    def test_calling_a_check_returns_the_answer_without_logging(self, factories, caplog):
        user = factories.user.build()

        with caplog.at_level(logging.DEBUG):
            assert AuthorisationHelper.is_platform_admin(user) is False

        assert caplog.records == []

    def test_authorise_returns_none_without_logging_when_the_check_passes(self, factories, caplog):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN])

        with caplog.at_level(logging.DEBUG):
            assert authorise(AuthorisationHelper.is_platform_admin, user) is None

        assert caplog.records == []

    def test_authorise_raises_a_generic_forbidden_naming_the_check_when_the_check_fails(self, factories, caplog):
        user = factories.user.build()

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused) as exc_info:
            authorise(AuthorisationHelper.is_platform_admin, user)

        assert isinstance(exc_info.value, Forbidden)
        assert exc_info.value.code == 403
        assert exc_info.value.check == "is_platform_admin"
        assert exc_info.value.description == Forbidden.description

    def test_authorise_logs_one_authz_fail_security_event_with_the_check_and_its_arguments(
        self, factories, mocker, caplog
    ):
        user = factories.user.build(name="Test User", email="test@communities.gov.uk")
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        with caplog.at_level(logging.DEBUG), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.has_deliver_grant_role, grant_id=grant.id, role=RoleEnum.ADMIN, user=user)

        [refusal] = caplog.records
        assert refusal.name == "app.security"
        assert refusal.levelno == logging.WARNING
        assert refusal.getMessage() == "authz_fail: has_deliver_grant_role"
        assert refusal.funcName == "test_authorise_logs_one_authz_fail_security_event_with_the_check_and_its_arguments"
        assert refusal.event == "authz_fail"
        assert refusal.reason == "has_deliver_grant_role"
        assert refusal.grant_id == str(grant.id)
        assert refusal.role == "admin"
        assert not hasattr(refusal, "user")
        assert not hasattr(refusal, "user_id")
        assert "Test User" not in str(refusal.__dict__)
        assert "test@communities.gov.uk" not in str(refusal.__dict__)

    def test_authorise_logs_the_id_of_model_arguments(self, factories, caplog):
        user = factories.user.build()
        grant_recipient = factories.grant_recipient.build()

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.is_access_grant_data_provider, grant_recipient=grant_recipient, user=user)

        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "is_access_grant_data_provider"
        assert refusal.grant_recipient_id == str(grant_recipient.id)

    def test_authorise_logs_resource_ids_from_the_route(self, app, factories, caplog):
        user = factories.user.build()
        grant_id = uuid.uuid4()

        with (
            app.test_request_context(f"/deliver/grant/{grant_id}/details"),
            caplog.at_level(logging.WARNING),
            pytest.raises(AccessRefused),
        ):
            authorise(AuthorisationHelper.is_platform_admin, user)

        [refusal] = get_access_refusals(caplog)
        assert refusal.grant_id == str(grant_id)

    def test_authorise_prefers_check_arguments_over_route_resource_ids(self, app, factories, mocker, caplog):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        with (
            app.test_request_context(f"/deliver/grant/{uuid.uuid4()}/details"),
            caplog.at_level(logging.WARNING),
            pytest.raises(AccessRefused),
        ):
            authorise(AuthorisationHelper.is_deliver_grant_member, grant_id=grant.id, user=user)

        [refusal] = get_access_refusals(caplog)
        assert refusal.grant_id == str(grant.id)

    def test_composite_check_logs_a_single_refusal(self, factories, mocker, caplog):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        with caplog.at_level(logging.DEBUG), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.has_deliver_grant_role, grant_id=grant.id, role=RoleEnum.MEMBER, user=user)

        assert len(caplog.records) == 1
        assert [refusal.reason for refusal in get_access_refusals(caplog)] == ["has_deliver_grant_role"]

    def test_authorise_names_positional_arguments_after_the_checks_parameters(self, factories, mocker, caplog):
        user = factories.user.build()
        grant = factories.grant.build()
        mocker.patch("app.common.auth.authorisation_helper.get_grant", return_value=grant)

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.is_deliver_grant_member, grant.id, user)
        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.has_platform_admin_role, RoleEnum.DATA_ANALYST, user)

        member_refusal, role_refusal = get_access_refusals(caplog)
        assert member_refusal.grant_id == str(grant.id)
        assert role_refusal.role == RoleEnum.DATA_ANALYST.value

    def test_authorise_prefixes_arguments_named_like_reserved_log_fields(self, caplog):
        # `extra=` raises KeyError for a `LogRecord` attribute (eg `name`), and would overwrite `check` silently
        def check_with_clashing_parameter_names(name: RoleEnum, reason: uuid.UUID):
            return False

        resource_id = uuid.uuid4()

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(check_with_clashing_parameter_names, name=RoleEnum.MEMBER, reason=resource_id)

        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "check_with_clashing_parameter_names"
        assert refusal.arg_name == RoleEnum.MEMBER.value
        assert refusal.arg_reason == str(resource_id)

    @pytest.mark.parametrize(
        "name",
        [
            name
            for name, member in vars(AuthorisationHelper).items()
            if isinstance(member, staticmethod) and not name.startswith("_")
        ],
    )
    def test_every_public_check_signature_can_be_read_for_the_refusal_log(self, name):
        # Without `Format.STRING` a TYPE_CHECKING-only annotation raises NameError, so every refusal by that check would
        # log an exception (a Sentry issue) and lose its log fields
        _signature(getattr(AuthorisationHelper, name))

    @pytest.mark.parametrize("answer", [1, "yes", object(), None])
    def test_authorise_refuses_anything_but_a_literal_true(self, answer, caplog):
        def returns_a_truthy_non_bool() -> bool:
            return answer  # ty: ignore[invalid-return-type]

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(returns_a_truthy_non_bool)

        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "returns_a_truthy_non_bool"

    def test_authorise_still_logs_and_refuses_if_the_log_fields_cannot_be_collected(self, factories, mocker, caplog):
        mocker.patch("app.common.auth.authorisation_helper._refusal_fields", side_effect=RuntimeError("bug"))

        with caplog.at_level(logging.WARNING), pytest.raises(AccessRefused):
            authorise(AuthorisationHelper.is_platform_admin, factories.user.build())

        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "is_platform_admin"
        assert any(record.levelno == logging.ERROR and record.exc_info for record in caplog.records)

    def test_authorise_blocks_the_auto_commit_when_it_refuses(self, app, factories, mocker):
        db = mocker.patch.object(auto_commit_after_request, "_db")

        with app.test_request_context("/"):
            g._fs_should_auto_commit = True
            with pytest.raises(AccessRefused):
                authorise(AuthorisationHelper.is_platform_admin, factories.user.build())
            # A 302, as if `refusal_redirects_to` had turned the refusal into a redirect: a 3xx is normally committed
            auto_commit_after_request._commit_session(Response(status=302))

        db.session.commit.assert_not_called()
        db.session.rollback.assert_called_once()

    def test_authorise_does_not_block_the_auto_commit_when_it_passes(self, app, factories, mocker):
        db = mocker.patch.object(auto_commit_after_request, "_db")
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN])

        with app.test_request_context("/"):
            g._fs_should_auto_commit = True
            authorise(AuthorisationHelper.is_platform_admin, user)
            auto_commit_after_request._commit_session(Response(status=200))

        db.session.commit.assert_called_once()


class TestRefusalRedirectsTo:
    def test_redirects_back_to_the_current_page_without_its_query_string(self, app, factories, caplog):
        grant_id = uuid.uuid4()

        with (
            app.test_request_context(f"/deliver/grant/{grant_id}/reports?delete={uuid.uuid4()}"),
            caplog.at_level(logging.WARNING),
            pytest.raises(RedirectException) as exc_info,
            refusal_redirects_to(),
        ):
            authorise(AuthorisationHelper.is_platform_admin, factories.user.build())

        assert exc_info.value.url == f"/deliver/grant/{grant_id}/reports"
        assert len(get_access_refusals(caplog)) == 1

    def test_redirects_to_the_given_url(self, app, factories):
        with (
            app.test_request_context("/"),
            pytest.raises(RedirectException) as exc_info,
            refusal_redirects_to("/somewhere-else"),
        ):
            authorise(AuthorisationHelper.is_platform_admin, factories.user.build())

        assert exc_info.value.url == "/somewhere-else"

    def test_does_nothing_when_the_check_passes(self, app, factories):
        user = factories.user.build()
        factories.user_role.build(user=user, permissions=[RoleEnum.ADMIN])

        with app.test_request_context("/"), refusal_redirects_to("/somewhere-else"):
            authorise(AuthorisationHelper.is_platform_admin, user)

    def test_lets_other_errors_through(self, app):
        with app.test_request_context("/"), pytest.raises(ValueError), refusal_redirects_to("/somewhere-else"):
            raise ValueError


class TestNewAuthorisationChecks:
    @pytest.mark.parametrize(
        "auth_method, expected",
        [
            (AuthMethodEnum.SSO, True),
            (AuthMethodEnum.MAGIC_LINK, False),
            (None, False),
        ],
    )
    def test_is_signed_in_with_sso(self, app, auth_method, expected):
        with app.test_request_context():
            if auth_method is not None:
                session["auth"] = auth_method
            assert AuthorisationHelper.is_signed_in_with_sso() is expected

    @pytest.mark.parametrize(
        "email, expected",
        [
            ("test@communities.gov.uk", True),
            ("test@test.communities.gov.uk", True),
            ("test@example.com", False),
            ("test@communities.gov.uk.example.com", False),
        ],
    )
    def test_has_internal_email_domain(self, factories, email, expected):
        user = factories.user.build(email=email)
        assert AuthorisationHelper.has_internal_email_domain(user) is expected

    def test_has_internal_email_domain_rejects_anonymous(self):
        assert AuthorisationHelper.has_internal_email_domain(AnonymousUserMixin()) is False

    @pytest.mark.parametrize("number_of_grant_recipients, expected", [(0, False), (1, True), (2, True)])
    def test_has_access_grant_recipients(self, factories, mocker, number_of_grant_recipients, expected):
        user = factories.user.build()
        grant_recipients = factories.grant_recipient.build_batch(number_of_grant_recipients)
        mocker.patch.object(user, "get_grant_recipients", return_value=grant_recipients)
        assert AuthorisationHelper.has_access_grant_recipients(user) is expected

    def test_has_access_grant_recipients_rejects_anonymous(self):
        assert AuthorisationHelper.has_access_grant_recipients(AnonymousUserMixin()) is False

    def test_is_submission_creator(self, factories):
        creator = factories.user.build()
        submission = factories.submission.build(created_by=creator)
        assert AuthorisationHelper.is_submission_creator(submission, creator) is True

    def test_is_submission_creator_rejects_another_user(self, factories):
        submission = factories.submission.build(created_by=factories.user.build())
        assert AuthorisationHelper.is_submission_creator(submission, factories.user.build()) is False

    def test_is_submission_creator_rejects_anonymous(self, factories):
        submission = factories.submission.build()
        assert AuthorisationHelper.is_submission_creator(submission, AnonymousUserMixin()) is False
