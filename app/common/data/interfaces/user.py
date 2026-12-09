import datetime
import uuid
from collections.abc import Sequence
from itertools import groupby
from typing import Any, cast

from flask import current_app
from flask_login import current_user
from sqlalchemy import and_, func, or_, update
from sqlalchemy.dialects.postgresql import insert as postgresql_upsert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from sqlalchemy.sql.expression import delete, select

from app.common.audit import (
    UserInvitationCancelled,
    UserInvited,
    UserPermissionsAdded,
    UserPermissionsRemoved,
)
from app.common.data.interfaces.audit import track_audit_event
from app.common.data.interfaces.exceptions import InvalidUserRoleError, flush_and_rollback_on_exceptions
from app.common.data.interfaces.grant_recipients import get_grant_recipient_or_none, get_grant_recipients
from app.common.data.interfaces.grants import get_grant
from app.common.data.interfaces.organisations import get_organisations
from app.common.data.models import Grant, GrantRecipient, Organisation, Submission, SubmissionEvent
from app.common.data.models_user import Invitation, User, UserRole
from app.common.data.types import GrantRecipientModeEnum, OrganisationModeEnum, RoleEnum
from app.extensions import db
from app.types import NOT_PROVIDED, TNotProvided


# todo: move this thing somewhere else
def get_current_user() -> User:
    user = cast(User, current_user)
    return user


def get_user(id_: str | uuid.UUID) -> User | None:
    return db.session.get(User, id_)


def get_user_by_email(email_address: str) -> User | None:
    return db.session.execute(select(User).where(User.email == email_address)).scalar_one_or_none()


def get_user_by_azure_ad_subject_id(azure_ad_subject_id: str) -> User | None:
    return db.session.execute(select(User).where(User.azure_ad_subject_id == azure_ad_subject_id)).scalar_one_or_none()


def get_users_with_permission(
    permission: RoleEnum,
    organisation_id: uuid.UUID | None | TNotProvided = NOT_PROVIDED,
    grant_id: uuid.UUID | None | TNotProvided = NOT_PROVIDED,
    organisation_mode: OrganisationModeEnum | TNotProvided = NOT_PROVIDED,
) -> Sequence[User]:
    """Finds all users in the system with the given permission and matching organisation and/or grant.

    NOTE: If you pass a grant but don't pass an organisation, this will only return users with the permission
          *specifically* for that grant. It will not return users who have that permission in the grant through an
          org-level permission (ie UserRole.grant_id IS NULL)
    """
    stmt = select(User).join(UserRole)
    filters = [UserRole.permissions.contains([permission])]

    if organisation_mode is not NOT_PROVIDED:
        stmt = stmt.join(Organisation)
        filters.append(Organisation.mode == organisation_mode)

    if organisation_id is not NOT_PROVIDED:
        filters.append(UserRole.organisation_id == organisation_id)

    if grant_id is not NOT_PROVIDED:
        filters.append(UserRole.grant_id == grant_id)

    stmt = stmt.where(*filters)

    return db.session.scalars(stmt).unique().all()


def get_users_covering_grant_role(
    role: RoleEnum,
    grant: Grant,
    organisation: Organisation,
    *,
    exclude_user_id: uuid.UUID | None = None,
) -> Sequence[User]:
    """Users with `role` on `grant` via the access-grant-funding `organisation`.

    `organisation` must be a non-grant-managing recipient on `grant`. Matches either an exact
    (organisation, grant) UserRole or an org-level UserRole (grant_id IS NULL) on the same organisation.
    """
    stmt = (
        select(User)
        .join(UserRole)
        .where(
            UserRole.organisation_id == organisation.id,
            UserRole.permissions.contains([role]),
            or_(UserRole.grant_id == grant.id, UserRole.grant_id.is_(None)),
        )
    )
    if exclude_user_id is not None:
        stmt = stmt.where(User.id != exclude_user_id)
    return db.session.scalars(stmt).unique().all()


@flush_and_rollback_on_exceptions
def set_user_last_logged_in_at_utc(user: User) -> User:
    user.last_logged_in_at_utc = func.now()
    return user


@flush_and_rollback_on_exceptions
def set_user_name(user: User, name: str) -> User:
    user.name = name
    return user


@flush_and_rollback_on_exceptions
def upsert_user_by_email(
    email_address: str,
    *,
    name: str | TNotProvided = NOT_PROVIDED,
    azure_ad_subject_id: str | TNotProvided = NOT_PROVIDED,
) -> User:
    # This feels like it should be a `on_conflict_do_nothing`, except in that case the DB won't return any rows
    # So we use `on_conflict_do_update` with a noop change, so that this upsert will always return the User regardless
    # of if its doing an insert or an 'update'.
    on_conflict_set = {"email": email_address}

    # doesn't let us remove the name or azure_ad_subject_id, but that doesn't feel like a super valid usecase,
    # so ignoring for now.
    if name is not NOT_PROVIDED:
        on_conflict_set["name"] = name
    # TODO: FSPT-515 - remove the azure_ad_subject_id field from this upsert, this is only added to cover the current
    # behaviour of grant team members being added directly to the database but not yet having signed in
    if azure_ad_subject_id is not NOT_PROVIDED:
        on_conflict_set["azure_ad_subject_id"] = azure_ad_subject_id

    user = db.session.scalars(
        postgresql_upsert(User)
        .values(**on_conflict_set)
        .on_conflict_do_update(index_elements=["email"], set_=on_conflict_set)
        .returning(User),
        execution_options={"populate_existing": True},
    ).one()

    return user


@flush_and_rollback_on_exceptions
def upsert_user_by_azure_ad_subject_id(
    azure_ad_subject_id: str,
    *,
    email_address: str | TNotProvided = NOT_PROVIDED,
    name: str | TNotProvided = NOT_PROVIDED,
) -> User:
    # This feels like it should be a `on_conflict_do_nothing`, except in that case the DB won't return any rows
    # So we use `on_conflict_do_update` with a noop change, so that this upsert will always return the User regardless
    # of if its doing an insert or an 'update'.
    on_conflict_set = {"azure_ad_subject_id": azure_ad_subject_id}

    # doesn't let us remove the name or email, but that doesn't feel like a super valid usecase, so ignoring for now.
    if email_address is not NOT_PROVIDED:
        on_conflict_set["email"] = email_address

    if name is not NOT_PROVIDED:
        on_conflict_set["name"] = name

    user = db.session.scalars(
        postgresql_upsert(User)
        .values(**on_conflict_set)
        .on_conflict_do_update(index_elements=["azure_ad_subject_id"], set_=on_conflict_set)
        .returning(User),
        execution_options={"populate_existing": True},
    ).one()

    return user


def get_or_create_system_user() -> User:
    """Return the funding-service system user, creating it on first use.

    Used as the acting user on audit events emitted by automated processes (e.g. permission removal
    triggered by a GOV.UK Notify permanent-failure callback)."""
    system_user_email = current_app.config["SYSTEM_USER_EMAIL"]
    return get_user_by_email(system_user_email) or upsert_user_by_email(
        email_address=system_user_email,
        name=current_app.config["SYSTEM_USER_NAME"],
    )


def get_user_role(user: User, organisation_id: uuid.UUID | None, grant_id: uuid.UUID | None) -> UserRole | None:
    return db.session.scalar(
        select(UserRole).where(
            UserRole.user_id == user.id, UserRole.organisation_id == organisation_id, UserRole.grant_id == grant_id
        )
    )


@flush_and_rollback_on_exceptions(coerce_exceptions=[(IntegrityError, InvalidUserRoleError)])
def _upsert_user_role(
    user: User,
    permissions: list[RoleEnum],
    organisation_id: uuid.UUID | None = None,
    grant_id: uuid.UUID | None = None,
) -> UserRole:
    # As with the `get_or_create_user` function, this feels like it should be a `on_conflict_do_nothing`,
    # except in that case the DB won't return any rows. So we use the same behaviour as above to ensure we always get a
    # result back regardless of if its doing an insert or an 'update'.

    if organisation_id is None and grant_id is not None:
        raise ValueError("If specifying grant_id, must also specify organisation_id")

    user_role = db.session.scalars(
        postgresql_upsert(UserRole)
        .values(
            user_id=user.id,
            organisation_id=organisation_id,
            grant_id=grant_id,
            permissions=permissions,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "organisation_id", "grant_id"],
            set_={
                "permissions": permissions,
            },
        )
        .returning(UserRole),
        execution_options={"populate_existing": True},
    ).one()
    db.session.flush()
    db.session.expire(user)
    return user_role


def _get_access_grant_recipient_id(organisation: Organisation | None, grant: Grant | None) -> uuid.UUID | None:
    """The GrantRecipient that an Access grant funding role or invitation on `grant` for `organisation` relates to."""
    if grant is None or organisation is None or organisation.can_manage_grants:
        return None
    grant_recipient = get_grant_recipient_or_none(grant.id, organisation.id)
    return grant_recipient.id if grant_recipient else None


def _track_user_permissions_change(
    event_class: type[UserPermissionsAdded] | type[UserPermissionsRemoved],
    user: User,
    permissions_changed: list[RoleEnum],
    resulting_permissions: list[RoleEnum],
    organisation: Organisation | None,
    grant: Grant | None,
    by_user: User,
    invitation: Invitation | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    track_audit_event(
        event_class(
            user_id=by_user.id,
            target_user_id=user.id,
            organisation_id=organisation.id if organisation else None,
            grant_id=grant.id if grant else None,
            grant_recipient_id=_get_access_grant_recipient_id(organisation, grant),
            invitation_id=invitation.id if invitation else None,
            permissions=permissions_changed,
            resulting_permissions=resulting_permissions,
            context=context or {},
        ),
        by_user,
    )


@flush_and_rollback_on_exceptions
def add_permissions_to_user(
    user: User,
    permissions: list[RoleEnum],
    organisation: Organisation | None = None,
    grant: Grant | None = None,
    *,
    by_user: User,
    invitation: Invitation | None = None,
    audit_context: dict[str, Any] | None = None,
) -> UserRole:
    """Grant `permissions` to `user`; `by_user` is the user making the change, recorded on the audit event tracked
    when this changes the user's role. Pass `invitation` when the permissions come from `user` claiming it, and
    `audit_context` when the change is part of a wider workflow."""
    # We're make sure that the MEMBER role is always explicitly included (this is effectively the 'view' permission)
    # NOTE: we could infer view access from the presence of a UserRole at all, so MEMBER could be considered redundant
    #       and is up for removal in the future.
    if RoleEnum.MEMBER not in permissions:
        permissions.append(RoleEnum.MEMBER)

    organisation_id = organisation.id if organisation else None
    grant_id = grant.id if grant else None
    existing_user_role = get_user_role(user, organisation_id, grant_id)
    existing_permissions = list(existing_user_role.permissions) if existing_user_role else []
    combined_permissions = list(set(existing_permissions + permissions))

    user_role = _upsert_user_role(user, combined_permissions, organisation_id, grant_id)

    added = [p for p in user_role.permissions if p not in existing_permissions]
    if added:
        _track_user_permissions_change(
            UserPermissionsAdded,
            user,
            permissions_changed=added,
            resulting_permissions=list(user_role.permissions),
            organisation=organisation,
            grant=grant,
            by_user=by_user,
            invitation=invitation,
            context=audit_context,
        )

    return user_role


@flush_and_rollback_on_exceptions
def remove_permissions_from_user(
    user: User,
    permissions: list[RoleEnum],
    organisation: Organisation | None = None,
    grant: Grant | None = None,
    *,
    by_user: User,
) -> UserRole | None:
    """Remove `permissions` from `user`; `by_user` is the user making the change, recorded on the audit event tracked
    when this changes the user's role."""
    organisation_id = organisation.id if organisation else None
    grant_id = grant.id if grant else None
    user_role = get_user_role(user, organisation_id, grant_id)
    if not user_role:
        return None

    existing_permissions = list(user_role.permissions)
    combined_permissions = list(set(existing_permissions) - set(permissions))

    if not combined_permissions:
        db.session.delete(user_role)
        db.session.expire(user)
        resulting_user_role = None
    else:
        # We're make sure that the MEMBER role is always explicitly included (this is effectively the 'view' permission)
        # NOTE: we could infer view access from the presence of a UserRole at all, so MEMBER could be considered
        # redundant and is up for removal in the future.
        if RoleEnum.MEMBER not in combined_permissions:
            combined_permissions.append(RoleEnum.MEMBER)

        resulting_user_role = _upsert_user_role(user, combined_permissions, organisation_id, grant_id)

    resulting_permissions = list(resulting_user_role.permissions) if resulting_user_role else []
    removed = [p for p in existing_permissions if p not in resulting_permissions]
    if removed:
        _track_user_permissions_change(
            UserPermissionsRemoved,
            user,
            permissions_changed=removed,
            resulting_permissions=resulting_permissions,
            organisation=organisation,
            grant=grant,
            by_user=by_user,
        )

    return resulting_user_role


@flush_and_rollback_on_exceptions
def create_invitation(
    email: str,
    permissions: list[RoleEnum],
    grant: Grant | None = None,
    organisation: Organisation | None = None,
    *,
    name: str | None = None,
    by_user: User,
) -> Invitation:
    """Invite `email` to take on `permissions`; `by_user` is the user sending the invitation, recorded as the
    invitation's `created_by` and on the audit event tracked for it."""
    if organisation is None and grant is not None:
        raise ValueError("If specifying grant, must also specify organisation")

    if RoleEnum.MEMBER not in permissions:
        permissions.append(RoleEnum.MEMBER)

    # Expire any existing invitations for the same email, organisation, and grant,
    # filtering on NULL if org/grant not passed
    stmt = update(Invitation).where(
        and_(
            Invitation.email == email,
            Invitation.is_usable.is_(True),
            (Invitation.grant_id == grant.id) if grant else Invitation.grant_id.is_(None),
            (Invitation.organisation_id == organisation.id) if organisation else Invitation.organisation_id.is_(None),
        )
    )

    db.session.execute(stmt.values(expires_at_utc=func.now()))

    # Create a new invitation
    invitation = Invitation(
        email=email,
        name=name,
        organisation_id=organisation.id if organisation else None,
        grant_id=grant.id if grant else None,
        permissions=permissions,
        expires_at_utc=func.now() + datetime.timedelta(days=7),
        created_by=by_user,
    )
    db.session.add(invitation)
    db.session.flush()

    track_audit_event(
        UserInvited(
            user_id=by_user.id,
            invitation_id=invitation.id,
            organisation_id=organisation.id if organisation else None,
            grant_id=grant.id if grant else None,
            grant_recipient_id=_get_access_grant_recipient_id(organisation, grant),
            permissions=list(invitation.permissions),
        ),
        by_user,
    )
    return invitation


@flush_and_rollback_on_exceptions
def cancel_invitation(invitation: Invitation, *, by_user: User) -> None:
    was_usable = invitation.is_usable

    db.session.execute(
        update(Invitation)
        .where(Invitation.id == invitation.id, Invitation.is_usable.is_(True))
        .values(expires_at_utc=func.now())
    )

    if was_usable:
        track_audit_event(
            UserInvitationCancelled(
                user_id=by_user.id,
                invitation_id=invitation.id,
                organisation_id=invitation.organisation_id,
                grant_id=invitation.grant_id,
                grant_recipient_id=_get_access_grant_recipient_id(invitation.organisation, invitation.grant),
                permissions=list(invitation.permissions),
            ),
            by_user,
        )


@flush_and_rollback_on_exceptions
def remove_all_roles_from_user(user: User) -> None:
    statement = delete(UserRole).where(UserRole.user_id == user.id)
    db.session.execute(statement)
    db.session.flush()  # we still manually flush here so that we can expire the user and force a re-fetch
    db.session.expire(user)


# TODO: remove me along with the `remove-unused-test-roles` command once it has been run in all envs (FSPT-1533)
def get_unused_test_grant_recipient_roles() -> Sequence[UserRole]:
    """
    Get the roles on test grant recipients that grant team users were given automatically but never used.

    A role is included when it's on a test grant recipient that isn't an applicant, gives data provider or certifier
    permissions, and its user hasn't created a submission or submission event for that grant recipient.
    """
    user_has_created_submission = (
        select(Submission.id)
        .where(Submission.grant_recipient_id == GrantRecipient.id, Submission.created_by_id == UserRole.user_id)
        .exists()
    )
    user_has_created_submission_event = (
        select(SubmissionEvent.id)
        .join(Submission, Submission.id == SubmissionEvent.submission_id)
        .where(Submission.grant_recipient_id == GrantRecipient.id, SubmissionEvent.created_by_id == UserRole.user_id)
        .exists()
    )
    statement = (
        select(UserRole)
        .join(Organisation, Organisation.id == UserRole.organisation_id)
        .join(Grant, Grant.id == UserRole.grant_id)
        .join(
            GrantRecipient,
            and_(
                GrantRecipient.organisation_id == UserRole.organisation_id,
                GrantRecipient.grant_id == UserRole.grant_id,
            ),
        )
        .where(
            Organisation.mode == OrganisationModeEnum.TEST,
            Organisation.can_manage_grants.is_(False),
            GrantRecipient.mode == GrantRecipientModeEnum.TEST,
            ~GrantRecipient.is_applicant,
            or_(
                UserRole.permissions.contains([RoleEnum.DATA_PROVIDER]),
                UserRole.permissions.contains([RoleEnum.CERTIFIER]),
            ),
            ~user_has_created_submission,
            ~user_has_created_submission_event,
        )
        .options(joinedload(UserRole.user), joinedload(UserRole.organisation), joinedload(UserRole.grant))
        .order_by(Grant.name, Grant.id, Organisation.name, UserRole.user_id)
    )
    return db.session.scalars(statement).all()


def get_invitation(invitation_id: uuid.UUID, for_update: bool = False) -> Invitation | None:
    return db.session.get(Invitation, invitation_id, with_for_update=for_update)


def get_invitations_by_email(email: str, is_usable: bool | None = None) -> Sequence[Invitation]:
    stmt = select(Invitation).where(Invitation.email == email)
    if is_usable is not None:
        stmt = stmt.where(Invitation.is_usable.is_(is_usable))
    return db.session.scalars(stmt).all()


def get_usable_invitation(email: str, *, grant: Grant, organisation: Organisation) -> Invitation | None:
    """The pending invitation for `email` to `grant` on `organisation`, if there is one.

    `create_invitation` expires any existing usable invitation for the same email, organisation and grant, so there
    can only be one."""
    return db.session.scalars(
        select(Invitation).where(
            Invitation.email == email,
            Invitation.grant_id == grant.id,
            Invitation.organisation_id == organisation.id,
            Invitation.is_usable.is_(True),
        )
    ).one_or_none()


def get_usable_invitations_for_grant_recipient(grant_recipient: GrantRecipient) -> Sequence[Invitation]:
    """Pending invitations to `grant_recipient`, whether for its grant specifically or across its organisation."""
    return db.session.scalars(
        select(Invitation)
        .where(
            Invitation.organisation_id == grant_recipient.organisation_id,
            or_(Invitation.grant_id == grant_recipient.grant_id, Invitation.grant_id.is_(None)),
            Invitation.is_usable.is_(True),
        )
        .order_by(Invitation.name, Invitation.email)
    ).all()


@flush_and_rollback_on_exceptions
def claim_invitation(invitation: Invitation, user: User) -> Invitation:
    invitation.claimed_at_utc = func.now()
    invitation.user = user
    if not user.name and invitation.name:
        user.name = invitation.name

    db.session.add(invitation)
    return invitation


@flush_and_rollback_on_exceptions
def create_user_and_claim_invitations(
    email_address: str,
    *,
    name: str | TNotProvided = NOT_PROVIDED,
    azure_ad_subject_id: str | None = None,
) -> User:
    """Create (or update) the user for `email_address` and grant them the permissions from the usable invitations
    sent to that address, claiming each one. Invitations that public sign up claims are left alone.

    SSO users pass `azure_ad_subject_id` and are keyed by it, so their email and name follow Entra; magic link users
    are keyed by email. The azure-id branch raises if the email already belongs to a different user (see FSPT-515).
    """
    if azure_ad_subject_id is None:
        user = upsert_user_by_email(email_address=email_address, name=name)
    else:
        user = upsert_user_by_azure_ad_subject_id(
            azure_ad_subject_id=azure_ad_subject_id,
            email_address=email_address,
            name=name,
        )
    for invite in get_invitations_by_email(email=email_address, is_usable=True):
        # An invite to an Access organisation that is not yet a grant recipient is claimed by completing public sign
        # up, which is what matches the user to that organisation, so signing in must leave it usable
        if (
            invite.grant is not None
            and invite.organisation is not None
            and not invite.organisation.can_manage_grants
            and get_grant_recipient_or_none(invite.grant.id, invite.organisation.id) is None
        ):
            continue

        add_permissions_to_user(
            user=user,
            permissions=invite.permissions,
            organisation=invite.organisation,
            grant=invite.grant,
            by_user=user,
            invitation=invite,
        )
        claim_invitation(invitation=invite, user=user)
    return user


@flush_and_rollback_on_exceptions
def upsert_user_and_set_platform_admin_role(azure_ad_subject_id: str, email_address: str, name: str) -> User:
    user = upsert_user_by_azure_ad_subject_id(
        azure_ad_subject_id=azure_ad_subject_id,
        email_address=email_address,
        name=name,
    )
    # Claiming invitations here is an edge case but avoids pre-invited grant team members who might sign in for the
    # first time as a platform admin from having pending invitations in the database and Grant Team views
    invitations = get_invitations_by_email(email=email_address, is_usable=True)
    for invite in invitations:
        claim_invitation(invitation=invite, user=user)
    # Platform admin access is driven by the user's Entra roles, so the system user is recorded as making the change
    add_permissions_to_user(
        user, permissions=[RoleEnum.ADMIN], organisation=None, grant=None, by_user=get_or_create_system_user()
    )
    return user


@flush_and_rollback_on_exceptions
def add_grant_member_role_or_create_invitation(email_address: str, grant: Grant, *, by_user: User) -> None:
    existing_user = get_user_by_email(email_address=email_address)
    if existing_user:
        add_permissions_to_user(
            user=existing_user,
            permissions=[RoleEnum.MEMBER],
            organisation=grant.organisation,
            grant=grant,
            by_user=by_user,
        )
    else:
        create_invitation(
            email=email_address,
            organisation=grant.organisation,
            grant=grant,
            permissions=[RoleEnum.MEMBER],
            by_user=by_user,
        )


def get_certifiers_by_organisation() -> dict[Organisation, Sequence[User]]:
    certifiers_by_organisation: dict[Organisation, Sequence[User]] = {
        organisation: [] for organisation in get_organisations(can_manage_grants=False)
    }

    roles = db.session.scalars(
        select(UserRole).where(
            UserRole.organisation_id.isnot(None),
            UserRole.grant_id.is_(None),
            UserRole.permissions.contains([RoleEnum.CERTIFIER]),
        )
    ).all()

    roles = sorted(roles, key=lambda role: str(role.organisation_id or ""))
    for org, user_roles in groupby(roles, lambda role: role.organisation):
        certifiers_by_organisation[org] = list({ur.user for ur in user_roles})

    return certifiers_by_organisation


def get_grant_override_certifiers_by_organisation(
    grant_id: uuid.UUID, organisation_mode: OrganisationModeEnum | TNotProvided = NOT_PROVIDED
) -> dict[Organisation, Sequence[User]]:
    grant = get_grant(grant_id)
    grant_recipients = get_grant_recipients(grant=grant)

    certifiers_by_organisation: dict[Organisation, Sequence[User]] = {gr.organisation: [] for gr in grant_recipients}

    stmt = select(UserRole)
    filters = [
        UserRole.grant_id == grant_id,
        UserRole.permissions.contains([RoleEnum.CERTIFIER]),
    ]

    if organisation_mode is not NOT_PROVIDED:
        stmt = stmt.join(Organisation)
        filters.append(Organisation.mode == organisation_mode)

    roles = db.session.scalars(stmt.where(*filters)).all()

    sorted_roles = sorted(roles, key=lambda r: str(r.organisation_id or ""))
    for org, user_roles in groupby(sorted_roles, lambda role: role.organisation):
        certifiers_by_organisation[org] = list({ur.user for ur in user_roles})

    return certifiers_by_organisation
