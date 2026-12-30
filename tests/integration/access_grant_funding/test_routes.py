import datetime
import logging
import uuid
from unittest.mock import call, patch

import pytest
from bs4 import BeautifulSoup
from flask import url_for
from flask_login import login_user
from sqlalchemy import select

from app.access_grant_funding.forms import EligibleOrganisationSelectionForm
from app.access_grant_funding.session_models import MatchedOrganisationSession
from app.common.collections.forms import build_question_form
from app.common.collections.types import YesNoAnswer
from app.common.data.interfaces.collections import add_component_condition, add_component_eligibility
from app.common.data.models import GrantRecipient, Submission
from app.common.data.models_audit import AuditEvent as AuditEventModel
from app.common.data.models_user import Invitation, User, UserRole
from app.common.data.types import (
    AuditEventType,
    AuthMethodEnum,
    CollectionStatusEnum,
    GrantRecipientModeEnum,
    GrantRecipientStatusEnum,
    GrantStatusEnum,
    OrganisationModeEnum,
    QuestionDataType,
    QuestionPresentationOptions,
    RoleEnum,
    SubmissionEventType,
    SubmissionModeEnum,
)
from app.common.expressions import ExpressionContext
from app.common.expressions.managed import GreaterThan, IsNo, IsYes
from app.common.expressions.references import ExpressionReference
from app.common.helpers.collections import get_or_create_unclaimed_submission
from app.metrics import MetricAttributeName, MetricEventName
from tests.models import FactoryAnswer
from tests.utils import get_access_refusals, get_form_data, get_h1_text, get_h2_text


class TestIndex:
    def test_get_index_just_one_grant_recipient_redirects(self, authenticated_grant_recipient_member_client):
        response = authenticated_grant_recipient_member_client.get(url_for("access_grant_funding.index"))
        assert response.status_code == 302
        assert response.location == (
            f"/access/organisation/{authenticated_grant_recipient_member_client.organisation.id}"
            f"/grants/{authenticated_grant_recipient_member_client.grant.id}/forms"
        )

    def test_get_index_two_grant_recipients_same_org_redirects(
        self, authenticated_grant_recipient_member_client, factories
    ):
        user = authenticated_grant_recipient_member_client.user
        grant = factories.grant.create()
        organisation = authenticated_grant_recipient_member_client.organisation

        factories.grant_recipient.create(grant=grant, organisation=organisation)
        factories.user_role.create(
            user=user, organisation=organisation, grant=grant, permissions=[RoleEnum.DATA_PROVIDER]
        )

        response = authenticated_grant_recipient_member_client.get(url_for("access_grant_funding.index"))
        assert response.status_code == 302
        assert (
            response.location
            == f"/access/organisation/{authenticated_grant_recipient_member_client.organisation.id}/grants"
        )

    def test_get_index_two_grant_recipient_orgs_redirects(self, authenticated_grant_recipient_member_client, factories):
        user = authenticated_grant_recipient_member_client.user
        grant = authenticated_grant_recipient_member_client.grant
        organisation = factories.organisation.create()

        factories.grant_recipient.create(grant=grant, organisation=organisation)
        factories.user_role.create(
            user=user, organisation=organisation, grant=grant, permissions=[RoleEnum.DATA_PROVIDER]
        )

        response = authenticated_grant_recipient_member_client.get(url_for("access_grant_funding.index"))
        assert response.status_code == 302
        assert response.location == "/access/organisations"

    def test_get_index_403_if_no_permissions(self, authenticated_no_role_client, caplog):
        with caplog.at_level(logging.WARNING):
            response = authenticated_no_role_client.get(url_for("access_grant_funding.index"), follow_redirects=True)

        assert response.status_code == 403
        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "has_access_grant_recipients"
        assert any(
            record.levelno == logging.ERROR
            and record.getMessage() == "Authorised user has no access to organisation or grants"
            for record in caplog.records
        )


class TestListGrants:
    def test_get_list_grants_404(self, authenticated_grant_recipient_member_client, factories, client):
        response = authenticated_grant_recipient_member_client.get(
            url_for("access_grant_funding.list_grants", organisation_id=uuid.uuid4())
        )
        assert response.status_code == 404

    @pytest.mark.parametrize(
        "client_fixture, can_access",
        (
            ("authenticated_no_role_client", False),
            ("authenticated_grant_recipient_member_client", True),
        ),
    )
    def test_get_list_grants(self, factories, client, request, client_fixture, can_access):
        client = request.getfixturevalue(client_fixture)
        organisation = client.organisation or factories.organisation.create(can_manage_grants=False)
        response = client.get(
            url_for(
                "access_grant_funding.list_grants",
                organisation_id=organisation.id,
            )
        )
        if can_access:
            assert response.status_code == 200
            soup = BeautifulSoup(response.data, "html.parser")
            assert get_h1_text(soup) == "Select a grant"
        else:
            assert response.status_code == 403


class TestListOrganisations:
    @pytest.mark.parametrize(
        "client_fixture, can_access",
        (
            ("authenticated_no_role_client", False),
            ("authenticated_grant_recipient_member_client", True),
        ),
    )
    def test_get_list_organisations(self, factories, client, request, client_fixture, can_access):
        client = request.getfixturevalue(client_fixture)
        if can_access:
            user = client.user
            grant = client.grant
            second_organisation = factories.organisation.create()
            factories.grant_recipient.create(organisation=second_organisation, grant=grant)
            factories.user_role.create(
                user=user, permissions=[RoleEnum.MEMBER], organisation=second_organisation, grant=grant
            )
        response = client.get(url_for("access_grant_funding.list_organisations"))
        if can_access:
            assert response.status_code == 200
            soup = BeautifulSoup(response.data, "html.parser")
            assert get_h1_text(soup) == "Select an organisation"
        else:
            assert response.status_code == 403

    def test_get_list_organisations_redirects_when_only_one_org(self, authenticated_grant_recipient_member_client):
        organisation = authenticated_grant_recipient_member_client.organisation
        response = authenticated_grant_recipient_member_client.get(
            url_for("access_grant_funding.list_organisations"), follow_redirects=False
        )
        assert response.status_code == 302
        assert response.location == url_for("access_grant_funding.list_grants", organisation_id=organisation.id)


class TestListGrantTeam:
    def test_get_list_grant_team(self, authenticated_grant_recipient_data_provider_client, factories):
        organisation = authenticated_grant_recipient_data_provider_client.organisation
        grant = authenticated_grant_recipient_data_provider_client.grant
        other_user = factories.user.create(name="Other User")
        factories.user_role.create(
            user=other_user, organisation=organisation, grant=grant, permissions=[RoleEnum.DATA_PROVIDER]
        )

        response = authenticated_grant_recipient_data_provider_client.get(
            url_for("access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant.id)
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h1_text(soup) == "Team"
        assert any(
            authenticated_grant_recipient_data_provider_client.user.name in td.get_text() for td in soup.find_all("td")
        )
        assert any("Action" in th.get_text() for th in soup.find_all("th"))

        current_user_row = next(
            row
            for row in soup.find_all("tr")
            if authenticated_grant_recipient_data_provider_client.user.name in row.get_text()
        )
        assert "Remove" not in current_user_row.get_text()

        remove_link = next((link for link in soup.find_all("a") if "Remove" in link.get_text()), None)
        assert remove_link is not None
        assert remove_link.get("href") == url_for(
            "access_grant_funding.remove_grant_team_member",
            organisation_id=organisation.id,
            grant_id=grant.id,
            user_id=other_user.id,
        )

    def test_get_list_grant_team_shows_pending_invitations(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        factories.invitation.create(
            email="user@hastings.gov.uk",
            name="My User",
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )
        factories.invitation.create(
            email="claimed@hastings.gov.uk",
            name="Claimed Person",
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.DATA_PROVIDER],
            is_claimed=True,
        )

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "Invited" in [h2.get_text(strip=True) for h2 in soup.find_all("h2")]
        assert "Team members have 7 days to accept their invitation." in soup.get_text()
        invited_row = next(row for row in soup.find_all("tr") if "user@hastings.gov.uk" in row.get_text())
        assert "My User" in invited_row.get_text()
        assert "Can edit and submit" in invited_row.get_text()
        assert "claimed@hastings.gov.uk" not in response.text

    def test_get_list_grant_team_hides_invited_section_without_pending_invitations(
        self, authenticated_grant_recipient_data_provider_client
    ):
        client = authenticated_grant_recipient_data_provider_client

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "Invited" not in [h2.get_text(strip=True) for h2 in soup.find_all("h2")]

    def test_get_list_grant_team_shows_multiple_permissions(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        user = authenticated_grant_recipient_data_provider_client.user
        organisation = authenticated_grant_recipient_data_provider_client.organisation
        grant = authenticated_grant_recipient_data_provider_client.grant

        factories.user_role.create(user=user, organisation=organisation, grant=None, permissions=[RoleEnum.CERTIFIER])

        response = authenticated_grant_recipient_data_provider_client.get(
            url_for("access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant.id)
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h1_text(soup) == "Team"
        assert any("Can certify" in td.get_text() for td in soup.find_all("td"))
        assert any("Can edit and submit" in td.get_text() for td in soup.find_all("td"))

    def test_add_team_member_button_shown_for_data_provider(self, authenticated_grant_recipient_data_provider_client):
        client = authenticated_grant_recipient_data_provider_client

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        add_team_member_link = soup.find(
            "a",
            href=url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
        )
        assert add_team_member_link is not None
        assert add_team_member_link.get_text(strip=True) == "Add team member"
        h2_texts = [h2.get_text(strip=True) for h2 in soup.find_all("h2")]
        assert "Certifier access" in h2_texts
        assert "Changing access and permissions" not in h2_texts

    def test_add_team_member_button_hidden_for_member(self, authenticated_grant_recipient_member_client):
        client = authenticated_grant_recipient_member_client

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
            )
        )
        assert response.status_code == 200
        assert "Add team member" not in response.text
        soup = BeautifulSoup(response.data, "html.parser")
        assert not any("Action" in th.get_text() for th in soup.find_all("th"))

    def test_remove_link_hidden_for_org_wide_data_provider(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        other_user = factories.user.create(name="Other User")
        factories.user_role.create(
            user=other_user,
            organisation=client.organisation,
            grant=None,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        other_user_row = next(row for row in soup.find_all("tr") if other_user.name in row.get_text())
        assert "Remove" not in other_user_row.get_text()

    def test_remove_link_hidden_for_certifier_only_user(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        certifier = factories.user.create(name="Certifier User")
        factories.user_role.create(
            user=certifier,
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.CERTIFIER],
        )

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        certifier_row = next(row for row in soup.find_all("tr") if certifier.name in row.get_text())
        assert "Remove" not in certifier_row.get_text()

    def test_remove_link_shown_for_user_with_edit_and_certify_permissions(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        user = factories.user.create(name="Edit And Certify User")
        factories.user_role.create(
            user=user,
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.DATA_PROVIDER, RoleEnum.CERTIFIER],
        )

        response = client.get(
            url_for(
                "access_grant_funding.list_grant_team",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        user_row = next(row for row in soup.find_all("tr") if user.name in row.get_text())
        remove_link = next((link for link in user_row.find_all("a") if "Remove" in link.get_text()), None)
        assert remove_link is not None
        assert remove_link.get("href") == url_for(
            "access_grant_funding.remove_grant_team_member",
            organisation_id=client.organisation.id,
            grant_id=client.grant.id,
            user_id=user.id,
        )


class TestAddGrantTeamMember:
    def test_get_forbidden_for_member(self, authenticated_grant_recipient_member_client):
        client = authenticated_grant_recipient_member_client

        response = client.get(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )
        assert response.status_code == 403

    def test_get_forbidden_for_certifier(self, authenticated_grant_recipient_certifier_client):
        client = authenticated_grant_recipient_certifier_client

        response = client.get(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )
        assert response.status_code == 403

    def test_get_shows_form(self, authenticated_grant_recipient_data_provider_client):
        client = authenticated_grant_recipient_data_provider_client

        response = client.get(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h1_text(soup) == "Add team member details"
        assert (
            f"This team member will be able to edit and submit reports and forms for {client.grant.name}."
            in soup.get_text()
        )
        assert soup.find("input", id="full_name") is not None
        assert soup.find("input", id="email_address") is not None

    def test_post_adds_existing_user_to_team(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        existing_user = factories.user.create(name="Local user", email="user@local.gov.uk")
        grant_recipient = client.grant_recipient

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "Local user", "email_address": "user@local.gov.uk"},
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
        )

        user_role = db_session.scalar(select(UserRole).where(UserRole.user_id == existing_user.id))
        assert user_role.organisation_id == client.organisation.id
        assert user_role.grant_id == client.grant.id
        assert RoleEnum.DATA_PROVIDER in user_role.permissions

        audit_event = db_session.scalars(select(AuditEventModel)).one()
        assert audit_event.event_type == AuditEventType.USER_MANAGEMENT

        assert len(mock_notification_service_calls) == 1
        notification_call = mock_notification_service_calls[0]
        assert notification_call.args == ("user@local.gov.uk", "8741f1bd-08b0-4bf3-a9d4-eff744e12350")
        assert notification_call.kwargs["personalisation"] == {
            "organisation_name": client.organisation.name,
            "grant_name": client.grant.name,
            "is_test_data": "no",
            "grant_submission_url": (
                "http://funding.communities.gov.localhost:8080/access/organisation/"
                f"{grant_recipient.organisation.id}/grants/{grant_recipient.grant.id}/forms"
            ),
            "email_address": "user@local.gov.uk",
        }

        team_page = client.get(response.location)
        soup = BeautifulSoup(team_page.data, "html.parser")
        banner = soup.find(class_="govuk-notification-banner")
        assert banner is not None
        assert "Team member added" in banner.get_text()
        assert f"Local user can now edit and submit for {client.grant.name}." in banner.get_text()

    def test_post_does_not_update_the_name_of_an_existing_user(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        existing_user = factories.user.create(name="Local user", email="user@local.gov.uk")

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "Local user updated", "email_address": "user@local.gov.uk"},
        )
        assert response.status_code == 302

        db_session.refresh(existing_user)
        assert existing_user.name == "Local user"

        team_page = client.get(response.location)
        banner = BeautifulSoup(team_page.data, "html.parser").find(class_="govuk-notification-banner")
        assert "Local user can now edit and submit" in banner.get_text()
        assert "Local user updated" not in banner.get_text()

    @pytest.mark.parametrize("existing_name", [None, ""])
    def test_post_sets_the_name_of_an_existing_user_with_no_name(
        self,
        authenticated_grant_recipient_data_provider_client,
        factories,
        db_session,
        mock_notification_service_calls,
        existing_name,
    ):
        client = authenticated_grant_recipient_data_provider_client
        existing_user = factories.user.create(name=existing_name, email="user@local.gov.uk")

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "Local user", "email_address": "user@local.gov.uk"},
        )
        assert response.status_code == 302

        db_session.refresh(existing_user)
        assert existing_user.name == "Local user"

        user_role = db_session.scalar(select(UserRole).where(UserRole.user_id == existing_user.id))
        assert RoleEnum.DATA_PROVIDER in user_role.permissions

        team_page = client.get(response.location)
        banner = BeautifulSoup(team_page.data, "html.parser").find(class_="govuk-notification-banner")
        assert f"Local user can now edit and submit for {client.grant.name}." in banner.get_text()

    def test_post_shows_error_when_person_is_already_a_team_member(
        self, authenticated_grant_recipient_data_provider_client, db_session
    ):
        client = authenticated_grant_recipient_data_provider_client
        expected_error = f"This user already has access to {client.grant.name}"

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": client.user.name, "email_address": client.user.email},
        )
        assert response.status_code == 200
        assert db_session.scalars(select(AuditEventModel)).all() == []

        soup = BeautifulSoup(response.data, "html.parser")
        error_summary = soup.find("div", class_="govuk-error-summary")
        assert error_summary is not None
        error_summary_link = error_summary.find("a", href="#email_address")
        assert error_summary_link is not None
        assert expected_error in error_summary_link.get_text()

        email_error = soup.find(id="email_address-error")
        assert email_error is not None
        assert expected_error in email_error.get_text()
        email_input = soup.find("input", id="email_address")
        assert email_input is not None
        assert "govuk-input--error" in email_input["class"]

    @pytest.mark.parametrize("certifier_is_org_wide", [True, False])
    def test_post_shows_error_and_does_not_grant_edit_and_submit_to_a_certifier(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, certifier_is_org_wide
    ):
        client = authenticated_grant_recipient_data_provider_client
        expected_error = f"This user already has access to {client.grant.name}"
        certifier = factories.user.create(name="Sarah Certifier", email="scertifier@hastings.gov.uk")
        factories.user_role.create(
            user=certifier,
            permissions=[RoleEnum.MEMBER, RoleEnum.CERTIFIER],
            organisation=client.organisation,
            grant=None if certifier_is_org_wide else client.grant,
        )

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "Sarah Certifier", "email_address": "scertifier@hastings.gov.uk"},
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        error_summary = soup.find("div", class_="govuk-error-summary")
        assert error_summary is not None
        error_summary_link = error_summary.find("a", href="#email_address")
        assert error_summary_link is not None
        assert expected_error in error_summary_link.get_text()

        email_error = soup.find(id="email_address-error")
        assert email_error is not None
        assert expected_error in email_error.get_text()
        email_input = soup.find("input", id="email_address")
        assert email_input is not None
        assert "govuk-input--error" in email_input["class"]

        db_session.refresh(certifier)
        assert all(RoleEnum.DATA_PROVIDER not in role.permissions for role in certifier.roles)
        assert db_session.scalars(select(AuditEventModel)).all() == []

    def test_post_invites_person_without_an_account(
        self, authenticated_grant_recipient_data_provider_client, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        grant_recipient = client.grant_recipient

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "My User", "email_address": "user@hastings.gov.uk"},
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_grant_team", organisation_id=client.organisation.id, grant_id=client.grant.id
        )

        assert db_session.scalar(select(User).where(User.email == "user@hastings.gov.uk")) is None
        invitation = db_session.scalars(select(Invitation)).one()
        assert invitation.email == "user@hastings.gov.uk"
        assert invitation.name == "My User"
        assert invitation.organisation_id == client.organisation.id
        assert invitation.grant_id == client.grant.id
        assert set(invitation.permissions) == {RoleEnum.MEMBER, RoleEnum.DATA_PROVIDER}
        assert invitation.is_usable is True

        audit_event = db_session.scalars(select(AuditEventModel)).one()
        assert audit_event.event_type == AuditEventType.USER_MANAGEMENT
        assert audit_event.user_id == client.user.id
        assert audit_event.data["action"] == "user_invited"
        assert audit_event.data["invitation_id"] == str(invitation.id)
        assert audit_event.data["grant_recipient_id"] == str(client.grant_recipient.id)

        assert len(mock_notification_service_calls) == 1
        notification_call = mock_notification_service_calls[0]
        assert notification_call.args == ("user@hastings.gov.uk", "ae3b6d9c-0e20-4510-84fb-d3406cf1e18c")
        assert notification_call.kwargs["personalisation"] == {
            "organisation_name": client.organisation.name,
            "grant_name": client.grant.name,
            "is_test_data": "no",
            "email_address": "user@hastings.gov.uk",
            "grant_submission_url": url_for(
                "access_grant_funding.list_collections",
                organisation_id=grant_recipient.organisation_id,
                grant_id=grant_recipient.grant_id,
                _external=True,
            ),
            "service_desk_url": client.application.config["ACCESS_SERVICE_DESK_URL"],
        }

        team_page = client.get(response.location)
        soup = BeautifulSoup(team_page.data, "html.parser")
        banner = soup.find(class_="govuk-notification-banner")
        assert banner is not None
        assert "Team member invited" in banner.get_text()
        assert (
            f"We’ve emailed My User an invite to {client.organisation.name}’s {client.grant.name}." in banner.get_text()
        )
        invited_row = next(row for row in soup.find_all("tr") if "user@hastings.gov.uk" in row.get_text())
        assert "My User" in invited_row.get_text()
        assert "Can edit and submit" in invited_row.get_text()

    def test_post_reinvites_person_with_a_pending_invitation(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        earlier_invitation = factories.invitation.create(
            email="user@hastings.gov.uk",
            name="My User",
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "My Full User", "email_address": "user@hastings.gov.uk"},
        )
        assert response.status_code == 302

        db_session.refresh(earlier_invitation)
        assert earlier_invitation.is_usable is False
        usable_invitation = db_session.scalars(select(Invitation).where(Invitation.is_usable.is_(True))).one()
        assert usable_invitation.name == "My Full User"
        assert len(mock_notification_service_calls) == 1

    def test_post_with_invalid_email_shows_error(self, authenticated_grant_recipient_data_provider_client):
        client = authenticated_grant_recipient_data_provider_client

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "Local user", "email_address": "not-an-email"},
        )
        assert response.status_code == 200
        assert "Enter an email address in the correct format, like name@example.com" in response.text

    def test_post_with_missing_fields_shows_errors(self, authenticated_grant_recipient_data_provider_client):
        client = authenticated_grant_recipient_data_provider_client

        response = client.post(
            url_for(
                "access_grant_funding.add_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
            ),
            data={"full_name": "", "email_address": ""},
        )
        assert response.status_code == 200
        assert "Enter the team member’s full name" in response.text
        assert "Enter the team member’s email address" in response.text


class TestRemoveGrantTeamMember:
    def test_get_forbidden_for_member(self, authenticated_grant_recipient_member_client, factories):
        client = authenticated_grant_recipient_member_client
        user = factories.user.create()
        factories.user_role.create(
            user=user, organisation=client.organisation, grant=client.grant, permissions=[RoleEnum.DATA_PROVIDER]
        )

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 403

    def test_get_remove_grant_team_member_page(self, authenticated_grant_recipient_data_provider_client, factories):
        client = authenticated_grant_recipient_data_provider_client
        organisation = client.organisation
        grant = client.grant
        user = factories.user.create(name="Test User", email="test.user@communities.gov.uk")
        factories.user_role.create(
            user=user, organisation=organisation, grant=grant, permissions=[RoleEnum.DATA_PROVIDER]
        )

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=organisation.id,
                grant_id=grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h1_text(soup) == f"Remove {user.name} from {grant.name}?"
        assert f"{user.name} ({user.email}) will lose access to {organisation.name}’s {grant.name}." in soup.get_text()
        assert soup.find("button", string=lambda text: text and "Confirm and remove team member" in text) is not None
        cancel_link = soup.find("a", string="Cancel")
        assert cancel_link is not None
        assert cancel_link.get("href") == url_for(
            "access_grant_funding.list_grant_team",
            organisation_id=organisation.id,
            grant_id=grant.id,
        )

    def test_get_remove_grant_team_member_page_returns_404_for_current_user(
        self, authenticated_grant_recipient_data_provider_client
    ):
        client = authenticated_grant_recipient_data_provider_client

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
                user_id=client.user.id,
            )
        )

        assert response.status_code == 404

    def test_get_remove_grant_team_member_page_returns_404_for_user_not_on_grant(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        organisation = client.organisation
        grant = client.grant
        user = factories.user.create()

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=organisation.id,
                grant_id=grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 404

    def test_get_remove_grant_team_member_page_returns_404_for_org_wide_data_provider(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        user = factories.user.create()
        factories.user_role.create(
            user=user,
            organisation=client.organisation,
            grant=None,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 404

    def test_get_remove_grant_team_member_page_returns_404_for_certifier_only_user(
        self, authenticated_grant_recipient_data_provider_client, factories
    ):
        client = authenticated_grant_recipient_data_provider_client
        user = factories.user.create()
        factories.user_role.create(
            user=user,
            organisation=client.organisation,
            grant=client.grant,
            permissions=[RoleEnum.CERTIFIER],
        )

        response = client.get(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=client.organisation.id,
                grant_id=client.grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 404

    def test_post_removes_edit_access_but_keeps_certifier_access(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        organisation = client.organisation
        grant = client.grant
        user = factories.user.create(name="Test User", email="test.user@communities.gov.uk")
        factories.user_role.create(
            user=user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.MEMBER, RoleEnum.DATA_PROVIDER, RoleEnum.CERTIFIER],
        )

        response = client.post(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=organisation.id,
                grant_id=grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 302

        user_role = db_session.scalar(
            select(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        )
        assert user_role is not None
        assert RoleEnum.DATA_PROVIDER not in user_role.permissions
        assert RoleEnum.CERTIFIER in user_role.permissions
        assert RoleEnum.MEMBER in user_role.permissions

        audit_event = db_session.scalars(select(AuditEventModel)).one()
        assert audit_event.event_type == AuditEventType.USER_MANAGEMENT

        assert len(mock_notification_service_calls) == 1
        email = mock_notification_service_calls[0]
        assert email.args == (user.email, "df45b766-9af8-4cde-a336-f84ea2e50542")
        assert email.kwargs["personalisation"] == {
            "email_address": user.email,
            "is_test_data": "no",
            "grant_name": grant.name,
            "organisation_name": organisation.name,
        }

    def test_post_removes_user_access_and_redirects_to_grant_team_page(
        self, authenticated_grant_recipient_data_provider_client, factories, db_session, mock_notification_service_calls
    ):
        client = authenticated_grant_recipient_data_provider_client
        organisation = client.organisation
        grant = client.grant
        user = factories.user.create(name="Test User", email="test.user@communities.gov.uk")
        factories.user_role.create(
            user=user, organisation=organisation, grant=grant, permissions=[RoleEnum.MEMBER, RoleEnum.DATA_PROVIDER]
        )

        response = client.post(
            url_for(
                "access_grant_funding.remove_grant_team_member",
                organisation_id=organisation.id,
                grant_id=grant.id,
                user_id=user.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_grant_team", organisation_id=organisation.id, grant_id=grant.id
        )

        removed_user_role = db_session.scalar(
            select(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        )
        assert removed_user_role is None

        audit_event = db_session.scalars(select(AuditEventModel)).one()
        assert audit_event.event_type == AuditEventType.USER_MANAGEMENT

        assert len(mock_notification_service_calls) == 1
        email = mock_notification_service_calls[0]
        assert email.args == (user.email, "df45b766-9af8-4cde-a336-f84ea2e50542")
        assert email.kwargs["personalisation"] == {
            "email_address": user.email,
            "is_test_data": "no",
            "grant_name": grant.name,
            "organisation_name": organisation.name,
        }

        team_page = client.get(response.location)
        soup = BeautifulSoup(team_page.data, "html.parser")
        banner = soup.find(class_="govuk-notification-banner")
        assert banner is not None
        assert "Team member removed" in banner.get_text()
        assert (
            f"{user.name} was removed from {grant.name}. They can no longer edit and submit for this grant on "
            f"behalf of {organisation.name}."
        ) in banner.get_text()
        assert user.name not in [td.get_text(strip=True) for td in soup.find_all("td")]


class TestCookieBanner:
    def test_access_loads_with_invisible_cookie_banner(
        self, authenticated_grant_recipient_data_provider_client, grant_recipient
    ):
        response = authenticated_grant_recipient_data_provider_client.get(
            url_for(
                "access_grant_funding.list_collections",
                organisation_id=grant_recipient.organisation.id,
                grant_id=grant_recipient.grant.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h2_text(soup) == "Cookies on Access grant funding"

        # as no JS has run, the cookie banner should be hidden
        assert soup.find_all("div", class_="govuk-cookie-banner")[0].attrs.get("hidden", None) is not None


class TestPublicSignUpStartPage:
    def test_404_when_grant_slug_unknown(self, anonymous_client, factories):
        collection = factories.collection.create(
            grant__status=GrantStatusEnum.LIVE,
            status=CollectionStatusEnum.OPEN,
            allow_public_sign_up=True,
            slug="collection-slug",
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 404

    def test_404_when_collection_slug_unknown(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up, expected_status",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, True, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False, 404),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True, 404),
        ),
    )
    def test_anonymous_access_depends_on_status_and_allow_public_sign_up(
        self,
        anonymous_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
        expected_status,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == expected_status

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == expected_status

    def test_page_content_with_prospectus_url(self, anonymous_client, factories):
        grant = factories.grant.create(
            status=GrantStatusEnum.LIVE, name="Test grant name", slug="grant-slug", description="Some grant description"
        )
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
            prospectus_url="https://example.com/prospectus",
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert get_h1_text(soup) == f"Apply for the {grant.name}"
        assert "Some grant description" in soup.get_text()
        assert soup.find("meta", attrs={"name": "robots"})["content"] == "noindex, nofollow"
        assert soup.find("a", href="https://example.com/prospectus") is not None

    def test_page_content_without_prospectus_url(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
            prospectus_url=None,
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "prospectus" not in soup.get_text().lower()

    def test_page_content_with_submission_deadline(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
            submission_period_end_date=datetime.date(2026, 8, 30),
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "Deadline for applications" in soup.get_text()
        assert "30 August 2026" in soup.get_text()

    def test_page_content_with_hard_submission_deadline(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
            allow_edits_after_submission_deadline=False,
            submission_period_end_date=datetime.date(2026, 8, 30),
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "Deadline for applications" in soup.get_text()
        assert "30 August 2026 at 2pm" in soup.get_text()

    def test_page_content_without_submission_deadline(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
            submission_period_end_date=None,
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "Deadline for applications" not in soup.get_text()

    def test_page_start_button(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )
        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        form = soup.find("form")
        assert form is not None
        assert form.get("method", "").lower() == "post"
        start_button = form.find("button", {"class": "govuk-button"})
        assert start_button is not None
        assert "Start now" in start_button.get_text(strip=True)

    def test_post_sets_signing_up_session_flag_and_redirects(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )

        response = anonymous_client.post(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "auth.collection_request_a_link_to_public_sign_up", grant_slug=grant.slug, collection_slug=collection.slug
        )

        with anonymous_client.session_transaction() as flask_session:
            assert flask_session["signing_up_for_collection_id"] == collection.id

    def test_post_as_member_deliver_user_skips_magic_link_and_redirects_to_sign_up_router(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )

        response = authenticated_grant_member_client.post(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_router", grant_slug=grant.slug, collection_slug=collection.slug
        )

        with authenticated_grant_member_client.session_transaction() as flask_session:
            assert "signing_up_for_collection_id" not in flask_session

    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_does_not_emit_started_metric(self, mock_count, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 200
        mock_count.assert_not_called()

    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_emits_started_metric(self, mock_count, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        response = anonymous_client.post(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        mock_count.assert_called_once_with(
            MetricEventName.PUBLIC_SIGN_UP_STARTED,
            grant_recipient=None,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_twice_for_the_same_collection_only_emits_started_metric_once(
        self, mock_count, anonymous_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        url = url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )
        first_response = anonymous_client.post(url)
        second_response = anonymous_client.post(url)

        assert first_response.status_code == 302
        assert second_response.status_code == 302
        mock_count.assert_called_once_with(
            MetricEventName.PUBLIC_SIGN_UP_STARTED,
            grant_recipient=None,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_as_deliver_user_testing_access_does_not_emit_metric(
        self, mock_count, authenticated_platform_admin_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        response = authenticated_platform_admin_client.post(
            url_for(
                "access_grant_funding.public_sign_up_start_page",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        mock_count.assert_not_called()


class TestPublicSignUpRouter:
    def test_get_404s_for_unknown_grant(self, authenticated_no_role_client, factories):
        collection = factories.collection.create(slug="collection-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 404

    def test_get_404s_for_unknown_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up, expected_status",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, True, 302),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False, 404),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True, 404),
        ),
    )
    def test_anonymous_access_depends_on_status_and_allow_public_sign_up(
        self,
        anonymous_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
        expected_status,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == expected_status

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 302),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 302),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 302),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 302),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 302),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == expected_status

    def test_get_redirects_to_eligible_to_apply_when_no_eligibility_form(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_redirects_to_eligible_to_apply_when_eligibility_form_has_no_questions(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        factories.form.create(collection=collection, is_eligibility_section=True)

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_returns_400_for_invalid_destination(self, authenticated_grant_member_client, factories):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                destination="middle",
            )
        )

        assert response.status_code == 400

    def test_get_eligibility_question_unknown_question_404s(self, authenticated_grant_member_client, factories):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        factories.question.create(form=eligibility_form)

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    def test_get_redirects_to_first_eligibility_question_by_default(self, authenticated_grant_member_client, factories):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form)

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question.id,
        )

    def test_get_redirects_to_first_eligibility_question_even_when_form_already_completed(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form)

        unclaimed_submission = get_or_create_unclaimed_submission(
            authenticated_grant_member_client.user, collection, SubmissionModeEnum.TEST
        ).submission
        factories.submission_event.create(
            submission=unclaimed_submission,
            event_type=SubmissionEventType.FORM_RUNNER_FORM_COMPLETED,
            related_entity_id=eligibility_form.id,
        )

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question.id,
        )

    def test_get_redirects_to_last_eligibility_question_when_destination_is_end(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        factories.question.create(form=eligibility_form)
        last_question = factories.question.create(form=eligibility_form)

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                destination="end",
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=last_question.id,
        )

    def test_get_skips_last_eligibility_question_when_currently_hidden(
        self, authenticated_grant_member_client, factories
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant,
            status=CollectionStatusEnum.OPEN,
            slug="collection-slug",
            allow_public_sign_up=True,
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        trigger_question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO)
        conditional_question = factories.question.create(form=eligibility_form)
        add_component_condition(
            conditional_question,
            authenticated_grant_member_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(trigger_question)),
        )

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.TEST,
            created_by=authenticated_grant_member_client.user,
            grant_recipient=None,
            answers=[FactoryAnswer(trigger_question, YesNoAnswer(False))],
        )

        response = authenticated_grant_member_client.get(
            url_for(
                "access_grant_funding.public_sign_up_router",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                destination="end",
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=trigger_question.id,
        )


class TestEligibleToApplyPage:
    def test_get_redirects_when_not_authenticated(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        response = anonymous_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_404s_for_unknown_grant(self, authenticated_no_role_client, factories):
        collection = factories.collection.create(slug="collection-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.eligible_to_apply",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
            )
        )

        assert response.status_code == 404

    def test_get_404s_for_unknown_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.eligible_to_apply",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True),
        ),
    )
    def test_get_depends_on_status_and_allow_public_sign_up(
        self,
        authenticated_no_role_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )
        factories.organisation.create(
            name="Test Organisation",
            domains=[user.email.split("@")[-1]],
            mode=OrganisationModeEnum.TEST,
        )

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        response = anonymous_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == expected_status

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_redirects_to_first_eligibility_question_when_not_passed(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            GreaterThan(minimum_value=3, subject_reference=ExpressionReference.from_question(question)),
        )
        factories.organisation.create(name="Test Organisation", domains=["example-org.com"], can_manage_grants=False)
        db_session.commit()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question.id,
        )

    def test_get_redirects_to_group_summary_when_first_component_is_a_group(
        self, authenticated_no_role_client, factories
    ):
        # Scenario:
        #   group (first and only content in the eligibility form, nothing answered)
        #     question_one
        #     question_two
        #
        # Checks that an incomplete add_another entry redirects to the group's summary page when the
        # group is the eligibility form's first component.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, order=0)
        question_one = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        factories.question.create(form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question_one.id,
        )

    def test_get_redirects_to_first_question_when_group_is_not_first(self, authenticated_no_role_client, factories):
        # Scenario:
        #   preceding_question             (unanswered, comes before the group)
        #   group
        #     question_one
        #     question_two
        #
        # Checks that an incomplete eligibility form redirects to the first question of the form.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        preceding_question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.TEXT_SINGLE_LINE, order=0
        )
        group = factories.group.create(form=eligibility_form, order=1)
        factories.question.create(form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0)
        factories.question.create(form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=preceding_question.id,
        )

    @pytest.mark.authenticate_as("test@no-matching-org.com")
    def test_get_back_link_goes_to_sign_up_router_when_eligibility_form_exists(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            GreaterThan(minimum_value=3, subject_reference=ExpressionReference.from_question(question)),
        )
        db_session.commit()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        FormCls = build_question_form([question], ExpressionContext(), ExpressionContext())
        form = FormCls(data={question.safe_qid: "10"})
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            ),
            data=get_form_data(form),
            follow_redirects=False,
        )

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_back_url = url_for(
            "access_grant_funding.public_sign_up_router",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
        )
        assert expected_back_url.encode() in response.data

    @pytest.mark.authenticate_as("test@no-matching-org.com")
    def test_get_back_link_goes_to_start_page_when_no_eligibility_form(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_back_url = url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )
        assert expected_back_url.encode() in response.data

    @pytest.mark.authenticate_as("test@no-matching-org.com")
    def test_get_shows_create_org_button_when_no_organisation_matches_email_domain(
        self, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        assert b"Create an organisation" in response.data

    @pytest.mark.authenticate_as("test@no-matching-org.com")
    def test_post_with_no_matched_orgs_seeds_session_and_redirects_to_create_organisation(
        self, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"submit": "y"},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.create_organisation_type", grant_slug=grant.slug, collection_slug=collection.slug
        )
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert flask_session["create_organisation"]["collection_id"] == str(collection.id)

    @pytest.mark.authenticate_as("test@shared-domain.com")
    def test_post_new_organisation_radio_seeds_session_and_redirects_to_create_organisation(
        self, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.organisation.create(name="Org A", domains=["shared-domain.com"])
        factories.organisation.create(name="Org B", domains=["shared-domain.com"])

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": EligibleOrganisationSelectionForm.SIGN_UP_NEW_ORGANISATION_VALUE, "submit": "y"},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.create_organisation_type", grant_slug=grant.slug, collection_slug=collection.slug
        )
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert flask_session["create_organisation"]["collection_id"] == str(collection.id)

    @pytest.mark.authenticate_as("test@shared-domain.com")
    def test_get_shows_organisation_options_when_multiple_organisations_match_email_domain(
        self, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.organisation.create(name="Org A", domains=["shared-domain.com"])
        factories.organisation.create(name="Org B", domains=["shared-domain.com"])

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        assert b"Org A" in response.data
        assert b"Org B" in response.data
        assert b"Apply on behalf of another organisation" in response.data

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_with_known_grant_and_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.organisation.create(name="Test Organisation", domains=["example-org.com"], can_manage_grants=False)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "You are eligible to apply" in get_h1_text(soup)
        assert "Test grant name" in soup.text
        assert "Test Organisation" in soup.text

    @pytest.mark.authenticate_as("test@no-matching-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_emits_eligible_metric_but_no_matched_metrics_when_no_organisations_match(
        self, mock_count, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        mock_count.assert_called_once_with(
            MetricEventName.PUBLIC_SIGN_UP_ELIGIBLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_emits_matched_by_email_domain_metric(self, mock_count, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.organisation.create(name="Test Organisation", domains=["example-org.com"])

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_attributes = {MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)}
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_ELIGIBLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_EMAIL_DOMAIN_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_EXISTING_ORGANISATION_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        assert (
            call(
                MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_ORGANISATION_ROLE_AVAILABLE,
                grant_recipient=None,
                collection=collection,
                custom_attributes=expected_attributes,
            )
            not in mock_count.call_args_list
        )
        assert mock_count.call_count == 3

    @pytest.mark.authenticate_as("test@no-matching-domain.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_emits_matched_by_organisation_role_metric(self, mock_count, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Test Organisation", domains=["a-different-domain.com"])
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_attributes = {MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)}
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_ORGANISATION_ROLE_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        assert (
            call(
                MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_EMAIL_DOMAIN_AVAILABLE,
                grant_recipient=None,
                collection=collection,
                custom_attributes=expected_attributes,
            )
            not in mock_count.call_args_list
        )
        assert mock_count.call_count == 3

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_emits_all_matched_metrics_when_matched_by_both_role_and_domain(
        self, mock_count, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Test Organisation", domains=["example-org.com"])
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_attributes = {MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)}
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_ELIGIBLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_ORGANISATION_ROLE_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_EMAIL_DOMAIN_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_EXISTING_ORGANISATION_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        assert mock_count.call_count == 4

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_as_deliver_user_testing_access_emits_metrics_tagged_as_test_mode(
        self, mock_count, authenticated_platform_admin_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], mode=OrganisationModeEnum.TEST
        )

        with authenticated_platform_admin_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_platform_admin_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        expected_attributes = {MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.TEST)}
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_ELIGIBLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_BY_EMAIL_DOMAIN_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_EXISTING_ORGANISATION_AVAILABLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes=expected_attributes,
        )
        assert mock_count.call_count == 3

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_excludes_role_matched_managed_organisation(self, authenticated_no_role_client, factories, db_session):
        from tests.models import _get_grant_managing_organisation

        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        managed_org = _get_grant_managing_organisation()
        managed_org.name = "Should Not Be Matched Organisation"
        db_session.commit()
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=managed_org,
            grant=None,
            permissions=[RoleEnum.MEMBER],
        )
        factories.organisation.create(
            name="Test Organisation",
            domains=["example-org.com"],
            can_manage_grants=False,
            mode=OrganisationModeEnum.TEST,
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "Test Organisation" in soup.text
        assert managed_org.name not in soup.text
        assert soup.find("input", attrs={"value": str(managed_org.id)}) is None

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_excludes_domain_matched_managed_organisation(
        self, authenticated_no_role_client, factories, db_session
    ):
        from tests.models import _get_grant_managing_organisation

        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        managed_org = _get_grant_managing_organisation()
        managed_org.name = "Should Not Be Matched Organisation"
        managed_org.domains = ["example-org.com"]
        db_session.commit()
        factories.organisation.create(name="Test Organisation", domains=["example-org.com"], can_manage_grants=False)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug)
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "Test Organisation" in soup.text
        assert managed_org.name not in soup.text
        assert soup.find("input", attrs={"value": str(managed_org.id)}) is None

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_creates_grant_recipient_and_grants_data_provider_role(
        self, authenticated_no_role_client, factories, db_session, mock_notification_service_calls
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation",
            domains=["example-org.com"],
            external_id="org-1",
            mode=OrganisationModeEnum.LIVE,
        )
        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_collections",
            organisation_id=organisation.id,
            grant_id=grant.id,
        )

        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).one()
        assert grant_recipient.status == GrantRecipientStatusEnum.APPLYING
        assert grant_recipient.mode == GrantRecipientModeEnum.LIVE

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_no_role_client.user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        ).one()
        assert RoleEnum.DATA_PROVIDER in user_role.permissions

        # We clear the public sign-up session state
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert "signing_up_for_collection_id" not in flask_session
            assert "create_organisation" not in flask_session

        assert len(mock_notification_service_calls) == 1
        notification_call = mock_notification_service_calls[0]
        assert notification_call.args == (
            authenticated_no_role_client.user.email,
            "bede86cd-b956-4dad-8f28-17a797788811",
        )
        assert notification_call.kwargs["personalisation"]["submission_name"] == collection.name
        assert notification_call.kwargs["personalisation"]["organisation_name"] == "Test Organisation"
        assert notification_call.kwargs["personalisation"]["grant_name"] == "Test grant name"

        # Success banner shows on the forms page
        followed_response = authenticated_no_role_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "Success" in soup.text
        assert "Added to organisation" in soup.text
        assert "You've been added to Test Organisation. You can now apply for Test grant name." in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_emits_matched_organisation_application_created_metric(
        self, mock_count, authenticated_no_role_client, factories, db_session, mock_notification_service_calls
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Test Organisation", domains=["example-org.com"])

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).one()
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_ORGANISATION_APPLICATION_CREATED,
            grant_recipient=grant_recipient,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @pytest.mark.parametrize(
        "has_existing_grant_recipient, has_role, expected_event",
        (
            (False, False, MetricEventName.PUBLIC_SIGN_UP_MATCHED_ORGANISATION_APPLICATION_CREATED),
            (True, False, MetricEventName.PUBLIC_SIGN_UP_MATCHED_ORGANISATION_ALREADY_APPLYING),
            (True, True, MetricEventName.PUBLIC_SIGN_UP_ALREADY_HAS_ACCESS),
        ),
    )
    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_as_deliver_user_testing_access_emits_matched_organisation_metric_tagged_as_test_mode(
        self,
        mock_count,
        authenticated_platform_admin_client,
        factories,
        db_session,
        mock_notification_service_calls,
        has_existing_grant_recipient,
        has_role,
        expected_event,
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], mode=OrganisationModeEnum.TEST
        )
        if has_existing_grant_recipient:
            factories.grant_recipient.create(grant=grant, organisation=organisation, mode=GrantRecipientModeEnum.TEST)
        if has_role:
            factories.user_role.create(
                user=authenticated_platform_admin_client.user,
                organisation=organisation,
                grant=grant,
                permissions=[RoleEnum.DATA_PROVIDER],
            )

        response = authenticated_platform_admin_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).one()
        mock_count.assert_any_call(
            expected_event,
            grant_recipient=grant_recipient,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.TEST)},
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_rejects_organisation_not_in_matched_list(
        self, authenticated_no_role_client, factories, db_session, mocker, caplog
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        # Org with domain that matches the user's email
        factories.organisation.create(
            name="Matched Organisation",
            domains=["example-org.com"],
            external_id="org-1",
            mode=OrganisationModeEnum.LIVE,
        )
        # Org with domain that doesn't match the user's email
        unmatched_organisation = factories.organisation.create(
            name="Unmatched Organisation",
            domains=["other-org.com"],
            external_id="org-2",
            mode=OrganisationModeEnum.LIVE,
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # WTForms would already reject this before our explicit check runs - bypass it here
        # Form would already throw an "Error: Not a valid choice."
        mocker.patch.object(EligibleOrganisationSelectionForm, "validate_on_submit", lambda self: True)

        with caplog.at_level(logging.WARNING):
            response = authenticated_no_role_client.post(
                url_for(
                    "access_grant_funding.eligible_to_apply",
                    grant_slug=grant.slug,
                    collection_slug=collection.slug,
                ),
                data={"organisation": str(unmatched_organisation.id)},
            )

        assert response.status_code == 403
        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "user_has_matched_organisation"

        grant_recipients = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id,
                GrantRecipient.organisation_id == unmatched_organisation.id,
            )
        ).all()
        assert grant_recipients == []

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_reuses_existing_grant_recipient_when_user_already_has_role(
        self, authenticated_no_role_client, factories, db_session, mock_notification_service_calls
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )
        existing_grant_recipient = factories.grant_recipient.create(grant=grant, organisation=organisation)
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302

        grant_recipients = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).all()

        assert len(grant_recipients) == 1
        assert grant_recipients[0].id == existing_grant_recipient.id

        assert mock_notification_service_calls == []

        # We clear the public sign-up session state
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert "signing_up_for_collection_id" not in flask_session
            assert "create_organisation" not in flask_session

        # "Already have access" banner shown on the forms page, not the "added to organisation" one
        followed_response = authenticated_no_role_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "Important" in soup.text
        assert "You already have access to this grant" in soup.text
        assert "In the future you can access this grant directly using this link" in soup.text
        assert "Added to organisation" not in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_emits_already_has_access_metric_when_user_already_has_role(
        self, mock_count, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Test Organisation", domains=["example-org.com"])
        existing_grant_recipient = factories.grant_recipient.create(grant=grant, organisation=organisation)
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_ALREADY_HAS_ACCESS,
            grant_recipient=existing_grant_recipient,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_redirects_to_already_applying_when_grant_recipient_exists_and_user_has_no_role(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )
        # A colleague from the same email domain has already applied, but this user has no role on it yet
        factories.grant_recipient.create(grant=grant, organisation=organisation)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.already_applying",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            organisation_id=organisation.id,
        )

        grant_recipients = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).all()
        assert len(grant_recipients) == 1

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_no_role_client.user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        ).one_or_none()
        assert user_role is None

        # The signing_up_for_collection_id session exists because flag is only cleared on successful sign-up
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert flask_session["signing_up_for_collection_id"] == collection.id

        # already-applying page actually renders when followed
        followed_response = authenticated_no_role_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "Your organisation is already applying" in get_h1_text(soup)

    @pytest.mark.authenticate_as("test@example-org.com")
    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_post_emits_already_applying_metric_when_grant_recipient_exists_and_user_has_no_role(
        self, mock_count, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Test Organisation", domains=["example-org.com"])
        grant_recipient = factories.grant_recipient.create(grant=grant, organisation=organisation)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        mock_count.assert_any_call(
            MetricEventName.PUBLIC_SIGN_UP_MATCHED_ORGANISATION_ALREADY_APPLYING,
            grant_recipient=grant_recipient,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_asks_for_the_users_name_when_we_hold_none(self, authenticated_no_role_client, factories, db_session):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.eligible_to_apply_user_name",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
        )

        # the organisation they picked is held for the name page to sign them up against
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert flask_session["matched_organisation"] == {
                "collection_id": str(collection.id),
                "organisation_id": str(organisation.id),
            }

        # nothing is signed up until they have given us a name
        assert db_session.scalars(select(GrantRecipient)).all() == []

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_does_not_ask_for_the_users_name_if_org_is_already_applying(
        self, authenticated_no_role_client, factories, db_session
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )

        # A colleague from the same email domain has already applied, but this user has no role on it yet
        factories.grant_recipient.create(grant=grant, organisation=organisation)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.already_applying",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            organisation_id=organisation.id,
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_as_deliver_user_redirects_to_submission_page(self, authenticated_grant_member_client, factories):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.question.create(form__collection=collection)
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], mode=OrganisationModeEnum.TEST
        )
        factories.grant_recipient.create(grant=grant, organisation=organisation, mode=GrantRecipientModeEnum.TEST)
        factories.user_role.create(
            user=authenticated_grant_member_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        response = authenticated_grant_member_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        # Redirects to the forms page
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_collections",
            organisation_id=organisation.id,
            grant_id=grant.id,
        )

        # Checking submission page loads correctly
        followed_response = authenticated_grant_member_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "Testing grant recipient journey" in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_as_deliver_user_without_existing_grant_recipient_creates_one(
        self, authenticated_grant_member_client, factories, db_session, mock_notification_service_calls
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], mode=OrganisationModeEnum.TEST
        )
        # The user has no role at all on the matched organisation, and no TEST grant recipient exists yet

        response = authenticated_grant_member_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        # Redirects to the forms page
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_collections",
            organisation_id=organisation.id,
            grant_id=grant.id,
        )

        # A TEST grant recipient is auto-created for the tester, along with the DATA_PROVIDER role
        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).one()
        assert grant_recipient.status == GrantRecipientStatusEnum.APPLYING
        assert grant_recipient.mode == GrantRecipientModeEnum.TEST

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_grant_member_client.user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        ).one()
        assert RoleEnum.DATA_PROVIDER in user_role.permissions

        assert len(mock_notification_service_calls) == 1
        notification_call = mock_notification_service_calls[0]
        assert notification_call.args == (
            authenticated_grant_member_client.user.email,
            "bede86cd-b956-4dad-8f28-17a797788811",
        )

        # Submission page now loads successfully, with the "added to organisation" banner shown
        followed_response = authenticated_grant_member_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "Added to organisation" in soup.text
        assert f"You've been added to {organisation.name}. You can now apply for {grant.name}." in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_as_deliver_user_without_access_to_existing_grant_recipient_redirects_to_already_applying(
        self, authenticated_grant_member_client, factories, db_session
    ):
        grant = authenticated_grant_member_client.grant
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], mode=OrganisationModeEnum.TEST
        )
        # A TEST grant recipient already exists for this organisation and grant, but the user has no role on it
        factories.grant_recipient.create(grant=grant, organisation=organisation, mode=GrantRecipientModeEnum.TEST)

        response = authenticated_grant_member_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.already_applying",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            organisation_id=organisation.id,
        )

        # No new grant recipient or role was created for the user
        grant_recipients = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).all()
        assert len(grant_recipients) == 1

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_grant_member_client.user.id,
                UserRole.organisation_id == organisation.id,
                UserRole.grant_id == grant.id,
            )
        ).one_or_none()
        assert user_role is None

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_claims_unclaimed_submission_when_new_grant_recipient_created(
        self, authenticated_no_role_client, factories, db_session, mock_notification_service_calls
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )

        unclaimed_submission = get_or_create_unclaimed_submission(
            authenticated_no_role_client.user, collection, SubmissionModeEnum.LIVE
        ).submission
        db_session.commit()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302

        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == grant.id, GrantRecipient.organisation_id == organisation.id
            )
        ).one()

        db_session.refresh(unclaimed_submission)
        assert unclaimed_submission.grant_recipient_id == grant_recipient.id

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_claims_unclaimed_submission_when_reusing_existing_grant_recipient(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )
        existing_grant_recipient = factories.grant_recipient.create(grant=grant, organisation=organisation)
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        unclaimed_submission = get_or_create_unclaimed_submission(
            authenticated_no_role_client.user, collection, SubmissionModeEnum.LIVE
        ).submission
        db_session.commit()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302

        db_session.refresh(unclaimed_submission)
        assert unclaimed_submission.grant_recipient_id == existing_grant_recipient.id

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_discards_unclaimed_submission_when_grant_recipient_already_has_a_submission(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )
        existing_grant_recipient = factories.grant_recipient.create(grant=grant, organisation=organisation)
        # Creates submission for existing user+collection+gr
        factories.submission.create(
            collection=collection, mode=SubmissionModeEnum.LIVE, grant_recipient=existing_grant_recipient
        )
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=organisation,
            grant=grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )

        unclaimed_submission = get_or_create_unclaimed_submission(
            authenticated_no_role_client.user, collection, SubmissionModeEnum.LIVE
        ).submission
        unclaimed_submission_id = unclaimed_submission.id
        db_session.commit()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.post(
            url_for("access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug),
            data={"organisation": str(organisation.id)},
        )

        assert response.status_code == 302
        assert db_session.get(Submission, unclaimed_submission_id) is None


class TestEligibleToApplyUserNamePage:
    @pytest.fixture()
    def sign_up_collection(self, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        return factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

    @pytest.fixture()
    def matched_organisation(self, factories):
        return factories.organisation.create(
            name="Test Organisation", domains=["example-org.com"], can_manage_grants=False
        )

    def _seed_session(self, client, collection, organisation=None, collection_id=None):
        with client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id
            if organisation is not None:
                flask_session["matched_organisation"] = MatchedOrganisationSession(
                    collection_id=collection_id or collection.id, organisation_id=organisation.id
                ).to_session_dict()

    def _url(self, collection):
        return url_for(
            "access_grant_funding.eligible_to_apply_user_name",
            grant_slug=collection.grant.slug,
            collection_slug=collection.slug,
        )

    def _eligible_to_apply_url(self, collection):
        return url_for(
            "access_grant_funding.eligible_to_apply",
            grant_slug=collection.grant.slug,
            collection_slug=collection.slug,
        )

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_renders_the_question(
        self, authenticated_no_role_client, sign_up_collection, matched_organisation, db_session
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        self._seed_session(authenticated_no_role_client, sign_up_collection, matched_organisation)

        response = authenticated_no_role_client.get(self._url(sign_up_collection))

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "What is your full name?" in get_h1_text(soup)
        assert "Create an account" in soup.text
        assert soup.select_one("a.govuk-back-link")["href"] == self._eligible_to_apply_url(sign_up_collection)

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_without_session_redirects(self, authenticated_no_role_client, sign_up_collection, db_session):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        self._seed_session(authenticated_no_role_client, sign_up_collection)

        response = authenticated_no_role_client.get(self._url(sign_up_collection))

        assert response.status_code == 302
        assert response.location == self._eligible_to_apply_url(sign_up_collection)

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_with_session_for_another_collection_redirects(
        self, authenticated_no_role_client, sign_up_collection, matched_organisation, db_session
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        self._seed_session(
            authenticated_no_role_client, sign_up_collection, matched_organisation, collection_id=uuid.uuid4()
        )

        response = authenticated_no_role_client.get(self._url(sign_up_collection))

        assert response.status_code == 302
        assert response.location == self._eligible_to_apply_url(sign_up_collection)

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_skips_the_step_when_we_already_hold_a_name(
        self, authenticated_no_role_client, sign_up_collection, matched_organisation
    ):
        self._seed_session(authenticated_no_role_client, sign_up_collection, matched_organisation)

        response = authenticated_no_role_client.get(self._url(sign_up_collection))

        assert authenticated_no_role_client.user.name
        assert response.status_code == 302
        assert response.location == self._eligible_to_apply_url(sign_up_collection)

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_sets_the_name_and_creates_grant_recipient_and_data_provider_role(
        self,
        authenticated_no_role_client,
        sign_up_collection,
        matched_organisation,
        db_session,
        mock_notification_service_calls,
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        self._seed_session(authenticated_no_role_client, sign_up_collection, matched_organisation)

        response = authenticated_no_role_client.post(
            self._url(sign_up_collection), data={"user_name": "  Test applicant  ", "submit": "y"}
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.list_collections",
            organisation_id=matched_organisation.id,
            grant_id=sign_up_collection.grant.id,
        )

        db_session.refresh(authenticated_no_role_client.user)
        assert authenticated_no_role_client.user.name == "Test applicant"

        grant_recipient = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == sign_up_collection.grant.id,
                GrantRecipient.organisation_id == matched_organisation.id,
            )
        ).one()
        assert grant_recipient.status == GrantRecipientStatusEnum.APPLYING
        assert grant_recipient.mode == GrantRecipientModeEnum.LIVE

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_no_role_client.user.id,
                UserRole.organisation_id == matched_organisation.id,
                UserRole.grant_id == sign_up_collection.grant.id,
            )
        ).one()
        assert RoleEnum.DATA_PROVIDER in user_role.permissions

        assert len(mock_notification_service_calls) == 1
        notification_call = mock_notification_service_calls[0]
        assert notification_call.args == (
            authenticated_no_role_client.user.email,
            "bede86cd-b956-4dad-8f28-17a797788811",
        )

        # We clear the public sign-up session state
        with authenticated_no_role_client.session_transaction() as flask_session:
            assert "signing_up_for_collection_id" not in flask_session
            assert "matched_organisation" not in flask_session

        # Success banner shows on the forms page
        followed_response = authenticated_no_role_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "You've been added to Test Organisation. You can now apply for Test grant name." in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_reuses_existing_grant_recipient_when_user_already_has_role(
        self,
        authenticated_no_role_client,
        sign_up_collection,
        matched_organisation,
        factories,
        db_session,
        mock_notification_service_calls,
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        existing_grant_recipient = factories.grant_recipient.create(
            grant=sign_up_collection.grant, organisation=matched_organisation
        )
        factories.user_role.create(
            user=authenticated_no_role_client.user,
            organisation=matched_organisation,
            grant=sign_up_collection.grant,
            permissions=[RoleEnum.DATA_PROVIDER],
        )
        self._seed_session(authenticated_no_role_client, sign_up_collection, matched_organisation)

        response = authenticated_no_role_client.post(
            self._url(sign_up_collection), data={"user_name": "Test applicant", "submit": "y"}
        )

        assert response.status_code == 302

        db_session.refresh(authenticated_no_role_client.user)
        assert authenticated_no_role_client.user.name == "Test applicant"

        grant_recipients = db_session.scalars(
            select(GrantRecipient).where(
                GrantRecipient.grant_id == sign_up_collection.grant.id,
                GrantRecipient.organisation_id == matched_organisation.id,
            )
        ).all()
        assert len(grant_recipients) == 1
        assert grant_recipients[0].id == existing_grant_recipient.id

        assert mock_notification_service_calls == []

        # "Already have access" banner shown on the forms page, not the "added to organisation" one
        followed_response = authenticated_no_role_client.get(response.location, follow_redirects=True)
        assert followed_response.status_code == 200
        soup = BeautifulSoup(followed_response.data, "html.parser")
        assert "You already have access to this grant" in soup.text
        assert "Added to organisation" not in soup.text

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_redirects_to_already_applying_when_grant_recipient_exists_and_user_has_no_role(
        self, authenticated_no_role_client, sign_up_collection, matched_organisation, factories, db_session
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        # A colleague from the same email domain has already applied, but this user has no role on it yet
        factories.grant_recipient.create(grant=sign_up_collection.grant, organisation=matched_organisation)
        self._seed_session(authenticated_no_role_client, sign_up_collection, matched_organisation)

        response = authenticated_no_role_client.post(
            self._url(sign_up_collection), data={"user_name": "Test applicant", "submit": "y"}
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.already_applying",
            grant_slug=sign_up_collection.grant.slug,
            collection_slug=sign_up_collection.slug,
            organisation_id=matched_organisation.id,
        )

        user_role = db_session.scalars(
            select(UserRole).where(
                UserRole.user_id == authenticated_no_role_client.user.id,
                UserRole.organisation_id == matched_organisation.id,
                UserRole.grant_id == sign_up_collection.grant.id,
            )
        ).one_or_none()
        assert user_role is None

        # name has been persisted and won't be asked for again
        db_session.refresh(authenticated_no_role_client.user)
        assert authenticated_no_role_client.user.name == "Test applicant"

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_post_rejects_organisation_not_in_matched_list(
        self, authenticated_no_role_client, sign_up_collection, factories, db_session, caplog
    ):
        authenticated_no_role_client.user.name = None
        db_session.commit()

        unmatched_organisation = factories.organisation.create(name="Unmatched Organisation", domains=["other-org.com"])
        self._seed_session(authenticated_no_role_client, sign_up_collection, unmatched_organisation)

        with caplog.at_level(logging.WARNING):
            response = authenticated_no_role_client.post(
                self._url(sign_up_collection), data={"user_name": "Test applicant", "submit": "y"}
            )

        assert response.status_code == 403
        [refusal] = get_access_refusals(caplog)
        assert refusal.reason == "user_has_matched_organisation"

        db_session.refresh(authenticated_no_role_client.user)
        assert authenticated_no_role_client.user.name is None
        assert db_session.scalars(select(GrantRecipient)).all() == []


class TestAlreadyApplyingPage:
    def test_get_404s_for_unknown_grant(self, authenticated_no_role_client, factories):
        collection = factories.collection.create(slug="collection-slug")
        organisation = factories.organisation.create()

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 404

    def test_get_404s_for_unknown_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        organisation = factories.organisation.create()

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 404

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_404s_for_unknown_organisation(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True),
        ),
    )
    def test_get_depends_on_status_and_allow_public_sign_up(
        self,
        authenticated_no_role_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )
        organisation = factories.organisation.create()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )
        organisation = factories.organisation.create(name="Test Organisation")
        factories.grant_recipient.create(grant=grant, organisation=organisation)

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == expected_status

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_404s_when_no_grant_recipient_exists_for_organisation(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        # Organisation exists, but has no grant recipient for this grant
        organisation = factories.organisation.create()

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 404

    @pytest.mark.authenticate_as("test@example-org.com")
    def test_get_renders_already_applying_content(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create(name="Eastbourne Borough Council")
        factories.grant_recipient.create(grant=grant, organisation=organisation)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 200

        soup = BeautifulSoup(response.data, "html.parser")
        assert "Your organisation is already applying" in get_h1_text(soup)
        assert "Test grant name" in soup.text
        assert "Eastbourne Borough Council" in soup.text

    def test_get_redirects_when_not_authenticated(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create()

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_redirects_when_no_session_set(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        organisation = factories.organisation.create()

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.already_applying",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                organisation_id=organisation.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )


class TestPublicSignUpIneligiblePage:
    def test_get_404s_for_unknown_grant(self, authenticated_no_role_client, factories):
        collection = factories.collection.create(slug="collection-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    def test_get_404s_for_unknown_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up, expected_status",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, True, 302),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False, 404),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True, 404),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True, 404),
        ),
    )
    def test_anonymous_access_depends_on_status_and_allow_public_sign_up(
        self,
        anonymous_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
        expected_status,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == expected_status

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO)
        add_component_eligibility(
            question,
            user,
            IsNo(subject_reference=ExpressionReference.from_question(question)),
        )
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.TEST,
            created_by=user,
            grant_recipient=None,
            answers=[FactoryAnswer(question, YesNoAnswer(False))],
        )

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == expected_status

    def test_get_redirects_when_not_signed_up(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_redirects_to_router_when_no_unclaimed_submission(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # No unclaimed submission has been created for this user/collection
        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_router", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_shows_answer_for_specific_add_another_entry(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, add_another=True)
        question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, text="Are you an eagle?"
        )
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            IsNo(subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.LIVE,
            created_by=authenticated_no_role_client.user,
            grant_recipient=None,
            answers=[
                # entry 0 passes eligibility, entry 1 fails - the page should show entry 1's answer specifically
                FactoryAnswer(question, YesNoAnswer(True), add_another_index=0),
                FactoryAnswer(question, YesNoAnswer(False), add_another_index=1),
            ],
        )

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
                add_another_index=1,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "This is because you answered ‘No’ for ‘Are you an eagle?’." in soup.text

    def test_get_404s_for_unknown_question_id(self, authenticated_no_role_client, factories, db_session):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        get_or_create_unclaimed_submission(authenticated_no_role_client.user, collection, SubmissionModeEnum.LIVE)
        db_session.commit()

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    def test_get_with_known_grant_and_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.YES_NO, text="Are you eligible?"
        )
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            IsNo(subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.LIVE,
            created_by=authenticated_no_role_client.user,
            grant_recipient=None,
            answers=[FactoryAnswer(question, YesNoAnswer(False))],
        )

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "You are not eligible to apply" in soup.text
        assert "Test grant name" in soup.text
        reason_paragraph = next(p for p in soup.find_all("p") if "This is because" in p.get_text())
        assert reason_paragraph.get_text() == "This is because you answered ‘No’ for ‘Are you eligible?’."

    @patch("app.access_grant_funding.helpers.emit_metric_count")
    def test_get_emits_ineligible_metric(self, mock_count, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.YES_NO, text="Are you eligible?"
        )
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            IsNo(subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.LIVE,
            created_by=authenticated_no_role_client.user,
            grant_recipient=None,
            answers=[FactoryAnswer(question, YesNoAnswer(False))],
        )

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_ineligible",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 200
        mock_count.assert_called_once_with(
            MetricEventName.PUBLIC_SIGN_UP_INELIGIBLE,
            grant_recipient=None,
            collection=collection,
            custom_attributes={MetricAttributeName.SUBMISSION_MODE: str(SubmissionModeEnum.LIVE)},
        )


class TestPublicSignUpEligibilityQuestion:
    def test_get_redirects_when_not_authenticated(self, anonymous_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_404s_for_unknown_grant(self, authenticated_no_role_client, factories):
        collection = factories.collection.create(slug="collection-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug="not-a-real-grant",
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    def test_get_404s_for_unknown_collection(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug="not-a-real-collection",
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, allow_public_sign_up",
        (
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, False),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, True),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, True),
        ),
    )
    def test_get_depends_on_status_and_allow_public_sign_up(
        self,
        authenticated_no_role_client,
        factories,
        grant_status,
        collection_status,
        allow_public_sign_up,
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=allow_public_sign_up,
            slug="collection-slug",
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "grant_status, collection_status, expected_status",
        (
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.DRAFT, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.DRAFT, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.ONBOARDING, CollectionStatusEnum.OPEN, 200),
            (GrantStatusEnum.LIVE, CollectionStatusEnum.CLOSED, 404),
        ),
    )
    def test_deliver_user_testing_access_allowed_for_any_status(
        self, anonymous_client, factories, user, db_session, grant_status, collection_status, expected_status
    ):
        grant = factories.grant.create(status=grant_status, slug="grant-slug")
        can_manage_grants_organisation = grant.organisation

        collection = factories.collection.create(
            grant=grant,
            status=collection_status,
            allow_public_sign_up=True,
            slug="collection-slug",
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)
        factories.user_role.create(
            user=user, organisation=can_manage_grants_organisation, grant=grant, permissions=[RoleEnum.MEMBER]
        )
        factories.organisation.create(
            name="Test Organisation",
            domains=[user.email.split("@")[-1]],
            mode=OrganisationModeEnum.TEST,
        )

        login_user(user)
        with anonymous_client.session_transaction() as flask_session:
            flask_session["auth"] = AuthMethodEnum.SSO
        db_session.commit()

        response = anonymous_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == expected_status

    def test_get_redirects_when_no_session_set(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_start_page", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_404_when_collection_has_no_eligibility_form(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=uuid.uuid4(),
            )
        )

        assert response.status_code == 404

    def test_404s_for_question_not_belonging_to_eligibility_section(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        factories.form.create(collection=collection, is_eligibility_section=True)
        application_form = factories.form.create(collection=collection, is_eligibility_section=False)
        question = factories.question.create(form=application_form, data_type=QuestionDataType.YES_NO)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 404

    def test_get_renders_question(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug", name="Test grant name")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.NUMBER, text="How many years experience do you have?"
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            )
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "How many years experience do you have?" in soup.text

    def test_get_redirects_when_question_no_longer_visible(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        trigger_question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO)
        conditional_question = factories.question.create(form=eligibility_form)
        add_component_condition(
            conditional_question,
            authenticated_no_role_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(trigger_question)),
        )

        factories.submission.create(
            collection=collection,
            mode=SubmissionModeEnum.LIVE,
            created_by=authenticated_no_role_client.user,
            grant_recipient=None,
            answers=[FactoryAnswer(trigger_question, YesNoAnswer(False))],
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=conditional_question.id,
            )
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_router", grant_slug=grant.slug, collection_slug=collection.slug
        )

    def test_get_renders_question_with_reference_to_previous_answer(
        self, authenticated_no_role_client, factories, db_session
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        first_question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.NUMBER, text="How many years experience do you have?"
        )
        factories.question.create(
            form=eligibility_form,
            text="Confirm your experience",
            guidance_heading="Why we're asking",
            guidance_body=(
                f"You told us you have {ExpressionReference.from_question(first_question).wrapped} years experience."
            ),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        FormCls = build_question_form([first_question], ExpressionContext(), ExpressionContext())
        form = FormCls(data={first_question.safe_qid: "5"})

        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=first_question.id,
            ),
            data=get_form_data(form),
            follow_redirects=True,
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "You told us you have 5 years experience." in soup.text

    def test_post_fails_eligibility_redirects_to_ineligible(self, authenticated_no_role_client, factories, db_session):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            GreaterThan(minimum_value=3, subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        FormCls = build_question_form([question], ExpressionContext(), ExpressionContext())
        form = FormCls(data={question.safe_qid: "1"})

        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            ),
            data=get_form_data(form),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_ineligible",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question.id,
        )

    def test_post_fails_eligibility_for_add_another_entry_redirects_to_ineligible(
        self, authenticated_no_role_client, factories
    ):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, add_another=True)
        question = factories.question.create(form=eligibility_form, parent=group, data_type=QuestionDataType.NUMBER)
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            GreaterThan(minimum_value=3, subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        FormCls = build_question_form([question], ExpressionContext(), ExpressionContext())
        form = FormCls(data={question.safe_qid: "1"})

        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
                add_another_index=0,
            ),
            data=get_form_data(form),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_ineligible",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=question.id,
            add_another_index=0,
        )

    def test_post_fails_eligibility_for_question_conditional_on_sibling_in_same_add_another_entry(
        self, authenticated_no_role_client, factories
    ):
        # Scenario:
        #   group (add another)
        #     trigger_question      index 0  (answered Yes)
        #     conditional_question  index 0  (conditional on trigger_question == Yes, has its own
        #                                     eligibility requirement, answered No)
        #
        # Checks that failing conditional_question's eligibility requirement redirects to the ineligible
        # page, even though its visibility depends on a sibling in the same add_another entry.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, add_another=True)
        trigger_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        conditional_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1
        )
        add_component_condition(
            conditional_question,
            authenticated_no_role_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(trigger_question)),
        )
        add_component_eligibility(
            conditional_question,
            authenticated_no_role_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(conditional_question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # answer the trigger question, making conditional_question visible
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_question.id,
                add_another_index=0,
            ),
            data={trigger_question.safe_qid: "1", "submit": "y"},
            follow_redirects=False,
        )

        # answer conditional_question with "No", which fails its eligibility requirement
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=conditional_question.id,
                add_another_index=0,
            ),
            data={conditional_question.safe_qid: "0", "submit": "y"},
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_ineligible",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=conditional_question.id,
            add_another_index=0,
        )

    def test_post_shows_next_question_conditional_on_sibling_in_same_add_another_entry(
        self, authenticated_no_role_client, factories
    ):
        # Scenario:
        #   group (add another)
        #     trigger_question      index 0  (answered Yes)
        #     conditional_question  index 0  (conditional on trigger_question == Yes)
        #
        # Checks that answering trigger_question correctly renders conditional_question next, rather than
        # erroring when the back link computes conditional_question's visibility.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, add_another=True)
        trigger_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        conditional_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1, text="Conditional?"
        )
        add_component_condition(
            conditional_question,
            authenticated_no_role_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(trigger_question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # answer the trigger question, making conditional_question visible
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_question.id,
                add_another_index=0,
            ),
            data={trigger_question.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert "Conditional?" in soup.text

    def test_post_exiting_add_another_group_renders_summary_page_when_last_entry_is_conditional(
        self, authenticated_no_role_client, factories
    ):
        # Scenario:
        #   preceding_question                        (answered, comes before the group in the form)
        #   group (add another)
        #     trigger_question      index 0  (answered Yes)
        #     conditional_question  index 0  (conditional on trigger_question == Yes, answered)
        #
        # Checks that answering conditional_question, the last question in the group, redirects to the add
        # another summary page rather than erroring, even though conditional_question is itself conditional.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        preceding_question = factories.question.create(
            form=eligibility_form, data_type=QuestionDataType.TEXT_SINGLE_LINE, order=0
        )
        group = factories.group.create(form=eligibility_form, order=1, add_another=True)
        trigger_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        conditional_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1, text="Conditional?"
        )
        add_component_condition(
            conditional_question,
            authenticated_no_role_client.user,
            IsYes(subject_reference=ExpressionReference.from_question(trigger_question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # answer the question that comes before the group
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=preceding_question.id,
            ),
            data={preceding_question.safe_qid: "hello", "submit": "y"},
            follow_redirects=True,
        )

        # answer the trigger question, making conditional_question visible
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_question.id,
                add_another_index=0,
            ),
            data={trigger_question.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        # answer conditional_question, the last question in the group, exiting to the summary page
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=conditional_question.id,
                add_another_index=0,
            ),
            data={conditional_question.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        assert response.status_code == 200

    def test_no_back_link_when_add_another_group_is_first_in_form(self, authenticated_no_role_client, factories):
        # Scenario:
        #   group (add another, first and only thing in the form)
        #     question_one  index 0  should not show a back link
        #     question_two  index 0  should show a back link
        #     summary page          should not show a back link
        #     question_one  index 1  should show a back link (back to the summary page)
        #     question_two  index 1  should show a back link
        #     summary page          should still show no back link
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(form=eligibility_form, add_another=True)
        question_one = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        question_two = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # question_one is the form's first question, so no back link
        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_one.id,
                add_another_index=0,
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

        # answer question_one, landing on question_two, which should show a back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_one.id,
                add_another_index=0,
            ),
            data={question_one.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

        # answer question_two, exiting to the group's summary page, which should show no back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_two.id,
                add_another_index=0,
            ),
            data={question_two.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

        # say yes to add another, landing on question_one's second entry, which should show a back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_one.id,
            ),
            data={"add_another": "yes", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

        # answer question_one's second entry, landing on question_two's second entry, which should show a back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_one.id,
                add_another_index=1,
            ),
            data={question_one.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

        # answer question_two's second entry, exiting back to the summary page, which should still show no back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_two.id,
                add_another_index=1,
            ),
            data={question_two.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

    def test_back_link_shown_between_two_add_another_groups(self, authenticated_no_role_client, factories):
        # Scenario:
        #   group_one (add another)
        #     trigger_one  index 0
        #   group_two (add another)
        #     trigger_two  index 0  should show a back link
        #     summary page          should show a back link
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group_one = factories.group.create(form=eligibility_form, order=0, add_another=True)
        trigger_one = factories.question.create(
            form=eligibility_form, parent=group_one, data_type=QuestionDataType.YES_NO, order=0
        )
        group_two = factories.group.create(form=eligibility_form, order=1, add_another=True)
        trigger_two = factories.question.create(
            form=eligibility_form, parent=group_two, data_type=QuestionDataType.YES_NO, order=0
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # answer trigger_one, exiting group_one to its summary page
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_one.id,
                add_another_index=0,
            ),
            data={trigger_one.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        # decline to add another group_one entry, moving on to group_two's first question
        group_two_first_question = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_one.id,
            ),
            data={"add_another": "no", "submit": "y"},
            follow_redirects=True,
        )

        assert group_two_first_question.status_code == 200
        soup = BeautifulSoup(group_two_first_question.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

        # answer trigger_two, exiting group_two to its own summary page
        group_two_summary = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=trigger_two.id,
                add_another_index=0,
            ),
            data={trigger_two.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        assert group_two_summary.status_code == 200
        soup = BeautifulSoup(group_two_summary.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

    def test_no_back_link_when_same_page_group_is_first_in_form(self, authenticated_no_role_client, factories):
        # Scenario:
        #   group (add another, all questions shown on the same page, first and only thing in the form)
        #     question_a  index 0  should not show a back link
        #     question_b  index 0
        #     summary page          should not show a back link
        #     question_a  index 1  should show a back link (back to the summary page)
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group = factories.group.create(
            form=eligibility_form,
            add_another=True,
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
        )
        question_a = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        question_b = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # question_a/question_b's index 0 page is the form's first page, so no back link
        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_a.id,
                add_another_index=0,
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

        # answer both questions at index 0, exiting to the group's summary page, which should show no back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_a.id,
                add_another_index=0,
            ),
            data={question_a.safe_qid: "1", question_b.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

        # say yes to add another, landing on index 1, which should show a back link
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_a.id,
            ),
            data={"add_another": "yes", "submit": "y"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None

    def test_back_link_shown_between_two_same_page_groups(self, authenticated_no_role_client, factories):
        # Scenario:
        #   group_one (all questions shown on the same page, first in the form)
        #     question_a1  should not show a back link
        #     question_a2
        #   group_two (all questions shown on the same page)
        #     question_b1  should show a back link
        #     question_b2
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        group_one = factories.group.create(
            form=eligibility_form,
            order=0,
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
        )
        question_a1 = factories.question.create(
            form=eligibility_form, parent=group_one, data_type=QuestionDataType.YES_NO, order=0
        )
        question_a2 = factories.question.create(
            form=eligibility_form, parent=group_one, data_type=QuestionDataType.YES_NO, order=1
        )
        group_two = factories.group.create(
            form=eligibility_form,
            order=1,
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
        )
        question_b1 = factories.question.create(
            form=eligibility_form, parent=group_two, data_type=QuestionDataType.YES_NO, order=0
        )
        factories.question.create(form=eligibility_form, parent=group_two, data_type=QuestionDataType.YES_NO, order=1)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # group_one is first in the form, so it should show no back link
        response = authenticated_no_role_client.get(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_a1.id,
            )
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is None

        # answer both questions in group_one together, moving on to group_two
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question_a1.id,
            ),
            data={question_a1.safe_qid: "1", question_a2.safe_qid: "1", "submit": "y"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        soup = BeautifulSoup(response.data, "html.parser")
        assert soup.find(class_="govuk-back-link") is not None
        # confirm we actually landed on group_two's page, not still on group_one
        assert question_b1.safe_qid in response.data.decode()

    def test_post_revisits_incomplete_add_another_entry_instead_of_skipping_it(
        self, authenticated_no_role_client, factories
    ):
        # Scenario:
        #   earlier_question           (answered)
        #   group (add another)
        #     answered_group_question  index 0  (answered)
        #     <unnamed question>       index 0  (unanswered - entry is incomplete)
        #
        # Checks that re-submitting earlier_question routes back to the group's summary page, so the
        # incomplete entry can be finished, rather than skipping past the group entirely.
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        earlier_question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.YES_NO, order=0)
        group = factories.group.create(
            form=eligibility_form,
            order=1,
            add_another=True,
            name="Group",
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=False),
        )
        answered_group_question = factories.question.create(
            form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=0
        )
        factories.question.create(form=eligibility_form, parent=group, data_type=QuestionDataType.YES_NO, order=1)

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        # answer the earlier question
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=earlier_question.id,
            ),
            data={earlier_question.safe_qid: "1", "submit": "y"},
            follow_redirects=False,
        )

        # answer only the first group question for index 0 - the second is left incomplete
        authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=answered_group_question.id,
                add_another_index=0,
            ),
            data={answered_group_question.safe_qid: "1", "submit": "y"},
            follow_redirects=False,
        )

        # re-submitting the earlier question should route back to the group's summary page, so the
        # incomplete entry can be finished, not skip past the group entirely
        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=earlier_question.id,
            ),
            data={earlier_question.safe_qid: "1", "submit": "y"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.public_sign_up_eligibility_question",
            grant_slug=grant.slug,
            collection_slug=collection.slug,
            question_id=answered_group_question.id,
        )

        followed = authenticated_no_role_client.get(response.location, follow_redirects=False)
        assert followed.status_code == 200
        soup = BeautifulSoup(followed.data, "html.parser")
        assert "Group" in soup.text
        assert "Enter missing information" in soup.text

    def test_post_passes_eligibility_redirects_to_eligible_to_apply(self, authenticated_no_role_client, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE, slug="grant-slug")
        collection = factories.collection.create(
            grant=grant, status=CollectionStatusEnum.OPEN, slug="collection-slug", allow_public_sign_up=True
        )
        eligibility_form = factories.form.create(collection=collection, is_eligibility_section=True)
        question = factories.question.create(form=eligibility_form, data_type=QuestionDataType.NUMBER)
        add_component_eligibility(
            question,
            authenticated_no_role_client.user,
            GreaterThan(minimum_value=3, subject_reference=ExpressionReference.from_question(question)),
        )

        with authenticated_no_role_client.session_transaction() as flask_session:
            flask_session["signing_up_for_collection_id"] = collection.id

        FormCls = build_question_form([question], ExpressionContext(), ExpressionContext())
        form = FormCls(data={question.safe_qid: "10"})

        response = authenticated_no_role_client.post(
            url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=grant.slug,
                collection_slug=collection.slug,
                question_id=question.id,
            ),
            data=get_form_data(form),
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert response.location == url_for(
            "access_grant_funding.eligible_to_apply", grant_slug=grant.slug, collection_slug=collection.slug
        )

        # The eligibility form is not marked complete here - only once the submission is claimed
        unclaimed_submission = get_or_create_unclaimed_submission(
            authenticated_no_role_client.user, collection, SubmissionModeEnum.LIVE
        )
        assert unclaimed_submission.events.form_state(eligibility_form.id).is_completed is False
