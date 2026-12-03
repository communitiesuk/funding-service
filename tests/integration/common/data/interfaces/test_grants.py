from datetime import datetime

import pytest
from _pytest._code import ExceptionInfo
from sqlalchemy.exc import NoResultFound

from app.common.data.interfaces.exceptions import GrantCannotBeUpdatedWhenLiveError, StateTransitionError
from app.common.data.interfaces.grants import (
    DuplicateValueError,
    create_grant,
    get_all_deliver_grants_by_user,
    get_all_grants,
    get_grant,
    get_grant_by_slug,
    grant_name_exists,
    set_grant_status,
    update_grant,
)
from app.common.data.models import Grant
from app.common.data.types import CollectionType, GrantStatusEnum, RoleEnum


class TestGetGrant:
    def test_get_grant(self, factories):
        g = factories.grant.create()
        result = get_grant(g.id)

        assert result is not None

    def test_get_grant_orders_collection_by_type_and_date_by_default(self, factories):
        grant = factories.grant.create()

        factories.collection.create(
            name="Collection one",
            grant=grant,
            type=CollectionType.MONITORING_REPORT,
            created_at_utc=datetime(2025, 1, 2),
        )
        factories.collection.create(
            name="Collection two",
            grant=grant,
            type=CollectionType.MONITORING_REPORT,
            created_at_utc=datetime(2025, 1, 1),
        )
        factories.collection.create(
            name="Collection three",
            grant=grant,
            type=CollectionType.APPLICATION,
            created_at_utc=datetime(2025, 1, 3),
        )

        result = get_grant(grant.id)

        assert result.collections[0].name == "Collection three"  # APPLICATION type is first
        assert result.collections[1].name == "Collection one"  # MONITORING_REPORT next; newest first
        assert result.collections[2].name == "Collection two"  # oldest MONITORING_REPORT type is last

    def test_get_grant_with_all_collections_maintains_default_relation_order(self, factories):
        grant = factories.grant.create()

        factories.collection.create(grant=grant, type=CollectionType.MONITORING_REPORT)
        factories.collection.create(grant=grant, type=CollectionType.MONITORING_REPORT)
        factories.collection.create(grant=grant, type=CollectionType.APPLICATION)

        result = get_grant(grant.id, with_all_collections=True)

        assert result.collections[0].type == CollectionType.APPLICATION  # APPLICATION type is 1st


class TestGetGrantBySlug:
    def test_get_grant_by_slug(self, factories):
        grant = factories.grant.create(slug="my-grant")
        result = get_grant_by_slug("my-grant")

        assert result.id == grant.id

    def test_get_grant_by_slug_not_found(self, factories):
        with pytest.raises(NoResultFound):
            get_grant_by_slug("not-a-real-slug")


class TestGetAllDeliverGrantsByUser:
    def test_get_all_grants_platform_admin(self, factories, authenticated_platform_admin_client):
        factories.grant.create_batch(5)
        result = get_all_deliver_grants_by_user(authenticated_platform_admin_client.user)
        assert len(result) == 6  # admin client creates one grant itself

    def test_deliver_org_admin(self, factories, authenticated_org_admin_client):
        factories.grant.create_batch(2, organisation=authenticated_org_admin_client.organisation)
        result = get_all_deliver_grants_by_user(authenticated_org_admin_client.user)
        assert len(result) == 2

    @pytest.mark.xfail
    def test_deliver_org_admin_cannot_see_grants_from_another_org(self, factories, authenticated_org_admin_client):
        raise NotImplementedError("we don't support multiple orgs with can_manage_grants=True yet")

    def test_deliver_org_member(self, factories, authenticated_org_member_client, db_session):
        factories.grant.create_batch(2, organisation=authenticated_org_member_client.organisation)
        result = get_all_deliver_grants_by_user(authenticated_org_member_client.user)
        assert len(result) == 2

    @pytest.mark.xfail
    def test_deliver_org_member_cannot_see_grants_from_another_org(self, factories, authenticated_org_member_client):
        raise NotImplementedError("we don't support multiple orgs with can_manage_grants=True yet")

    def test_get_all_grants_grant_admin(self, factories, authenticated_grant_admin_client):
        factories.grant.create_batch(5)
        result = get_all_deliver_grants_by_user(authenticated_grant_admin_client.user)
        assert result == [authenticated_grant_admin_client.grant]

    def test_get_all_grants_grant_member(self, factories, authenticated_grant_member_client):
        factories.grant.create_batch(5)
        result = get_all_deliver_grants_by_user(authenticated_grant_member_client.user)
        assert result == [authenticated_grant_member_client.grant]


class TestGetAllGrants:
    def test_get_all_grants(self, factories):
        factories.grant.create_batch(5)
        result = get_all_grants()
        assert len(result) == 5

    def test_get_all_grants_by_status(self, factories):
        draft_grants = factories.grant.create_batch(2)
        live_grants = factories.grant.create_batch(2, status=GrantStatusEnum.LIVE)

        result = get_all_grants(statuses=[GrantStatusEnum.DRAFT])
        assert set(result) == set(draft_grants)

        result = get_all_grants(statuses=[GrantStatusEnum.LIVE])
        assert set(result) == set(live_grants)


def test_create_grant(app, db_session) -> None:
    result = create_grant(
        ggis_number="GGIS-12345",
        name="Test Grant",
        code="TG",
        description="This is a test grant.",
        primary_contact_name="John Doe",
        primary_contact_email="johndoe@example.com",
    )
    assert result is not None
    assert result.id is not None

    from_db = db_session.get(Grant, result.id)
    assert from_db is not None
    assert from_db.organisation.name == app.config["PLATFORM_DEPARTMENT_ORGANISATION_CONFIG"]["name"]
    assert from_db.code == "TG"
    assert from_db.slug == "test-grant"


def test_create_duplicate_grant(factories) -> None:
    factories.grant.create(name="Duplicate Grant")
    with pytest.raises(DuplicateValueError) as e:
        create_grant(
            ggis_number="GGIS-12345",
            name="Duplicate Grant",
            code="DG",
            description="This is a duplicate grant.",
            primary_contact_name="Jane Doe",
            primary_contact_email="janedoe@example.com",
        )
    assert isinstance(e, ExceptionInfo)
    assert e.value.model_name == "grant"
    assert e.value.field_name == "name"


class TestUpdateGrant:
    def test_update_grant_success(self, factories) -> None:
        grant = factories.grant.create(name="test_grant")
        update_grant(
            grant=grant,
            name="test_grant_updated",
            description="Updated grant description",
            primary_contact_name="Updated primary contact name",
            primary_contact_email="Updated primary contact email",
            ggis_number="GGIS-UPDATED",
        )

        assert grant.name == "test_grant_updated"
        assert grant.slug == "testgrantupdated"
        assert grant.description == "Updated grant description"
        assert grant.primary_contact_name == "Updated primary contact name"
        assert grant.primary_contact_email == "Updated primary contact email"
        assert grant.ggis_number == "GGIS-UPDATED"

    def test_update_grant_duplicate_name(self, factories):
        grant_1 = factories.grant.create(name="test_grant")
        factories.grant.create(name="test_grant_2")
        with pytest.raises(DuplicateValueError):
            update_grant(grant=grant_1, name="test_grant_2")

    def test_update_grant_slug_when_live_throws_error(self, factories):
        grant_1 = factories.grant.create(name="test_grant", status=GrantStatusEnum.LIVE)
        with pytest.raises(GrantCannotBeUpdatedWhenLiveError):
            update_grant(grant=grant_1, name="new name")

    def test_updated_grant_nothing_provided(self, factories) -> None:
        grant = factories.grant.create(
            name="test_grant",
            description="Initial description",
            primary_contact_name="Initial Contact",
            primary_contact_email="Initial Email",
            ggis_number="GGIS-123456",
        )
        original_slug = grant.slug
        updated_grant = update_grant(grant=grant)

        assert updated_grant.name == "test_grant"
        assert updated_grant.slug == original_slug
        assert updated_grant.description == "Initial description"
        assert updated_grant.primary_contact_name == "Initial Contact"
        assert updated_grant.primary_contact_email == "Initial Email"
        assert updated_grant.ggis_number == "GGIS-123456"

    def test_update_group_status_not_enough_grant_team_users(self, factories):
        grant = factories.grant.create(name="test_grant", privacy_policy_markdown="hello")
        factories.user_role.create(grant=grant, permissions=[RoleEnum.MEMBER])

        with pytest.raises(StateTransitionError):
            update_grant(grant=grant, status=GrantStatusEnum.LIVE)

        factories.user_role.create(grant=grant, permissions=[RoleEnum.MEMBER])
        updated_grant = update_grant(grant=grant, status=GrantStatusEnum.LIVE)

        assert updated_grant.status == GrantStatusEnum.LIVE

    def test_update_grant_invalid_state_transition(self, factories):
        grant = factories.grant.create(name="test_grant")

        with pytest.raises(StateTransitionError) as e:
            update_grant(grant=grant, status="invalid-state")

        assert str(e.value) == "Unsupported state transition for grant from draft to invalid-state"

    def test_update_grant_cannot_move_onboarding_grant_to_test(self, factories):
        grant = factories.grant.create(name="test_grant", status=GrantStatusEnum.ONBOARDING)

        with pytest.raises(StateTransitionError) as e:
            update_grant(grant=grant, status=GrantStatusEnum.TEST)

        assert str(e.value) == "Unsupported state transition for grant from onboarding to test"

    @pytest.mark.parametrize("from_status", [status for status in GrantStatusEnum if status != GrantStatusEnum.LIVE])
    @pytest.mark.parametrize("to_status", list(GrantStatusEnum))
    def test_set_grant_status_allows_any_status_for_non_live_grants(self, factories, from_status, to_status):
        grant = factories.grant.create(status=from_status)

        set_grant_status(grant, status=to_status)

        assert grant.status == to_status

    def test_set_grant_status_cannot_change_live_grant(self, factories):
        grant = factories.grant.create(status=GrantStatusEnum.LIVE)

        with pytest.raises(StateTransitionError):
            set_grant_status(grant, status=GrantStatusEnum.DRAFT)


class TestGrantNameExists:
    def test_grant_name_exists_true(self, factories):
        factories.grant.create(name="Existing Grant")

        result = grant_name_exists("Existing Grant")
        assert result is True

    def test_grant_name_exists_false(self, factories):
        result = grant_name_exists("Non-existent Grant")
        assert result is False

    def test_grant_name_exists_case_insensitive(self, factories):
        factories.grant.create(name="Existing Grant")

        result = grant_name_exists("existing grant")
        assert result is True

    def test_grant_name_exists_exclude_current_grant(self, factories):
        grant = factories.grant.create(name="Test Grant")

        # Should return False when excluding the current grant
        assert grant_name_exists("Test Grant", exclude_grant_id=grant.id) is False

        # Should return True when not excluding
        assert grant_name_exists("Test Grant") is True
