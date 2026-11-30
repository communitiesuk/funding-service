import secrets
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from email_validator import validate_email
from free_email_domains import whitelist as SHARED_EMAIL_DOMAINS
from pytz import utc
from sqlalchemy import CheckConstraint, ColumnElement, ForeignKey, Index, Join, UniqueConstraint, func, join
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.common.data.base import BaseModel, CIStr
from app.common.data.types import OrganisationModeEnum, RoleEnum

if TYPE_CHECKING:
    from app.common.data.models import Collection, Grant, GrantRecipient, Organisation, Submission


# `secondary` joins for the User relationships below. SQLAlchemy calls these when it configures the mappers, by which
# point `app.common.data.models` (which imports this module) can be imported.
def _user_role_joined_to_organisation() -> Join:
    from app.common.data.models import Organisation

    return join(UserRole, Organisation, UserRole.organisation_id == Organisation.id)


def _user_role_joined_to_organisation_and_grant_recipient() -> Join:
    from app.common.data.models import GrantRecipient

    return join(
        _user_role_joined_to_organisation(),
        GrantRecipient,
        GrantRecipient.organisation_id == UserRole.organisation_id,
        isouter=True,
    )


class User(BaseModel):
    __tablename__ = "user"

    name: Mapped[str] = mapped_column(nullable=True)
    email: Mapped[CIStr] = mapped_column(unique=True)
    azure_ad_subject_id: Mapped[str] = mapped_column(nullable=True, unique=True)

    magic_links: Mapped[list[MagicLink]] = relationship("MagicLink", back_populates="user")
    invitations: Mapped[list[Invitation]] = relationship(
        "Invitation", back_populates="user", foreign_keys="Invitation.user_id", cascade="all, delete-orphan"
    )
    roles: Mapped[list[UserRole]] = relationship("UserRole", back_populates="user", cascade="all, delete-orphan")
    submissions: Mapped[list[Submission]] = relationship("Submission", back_populates="created_by")

    # These relationships need Organisation table as part of the join for filtering
    # Using string expressions to allow forward references to work properly. `secondary` is the exception: as a string
    # it can only be a table name (SQLAlchemy 2.1+), so its joins come from the functions above.
    # NOTE: This does not account for platform admin privileges; this is specifically for normal users
    deliver_grants: Mapped[list[Grant]] = relationship(
        "Grant",
        secondary=_user_role_joined_to_organisation,
        primaryjoin="User.id == UserRole.user_id",
        secondaryjoin="""and_(
            or_(
                Grant.id == UserRole.grant_id,
                and_(
                    Grant.organisation_id == UserRole.organisation_id,
                    UserRole.grant_id.is_(None)
                )
            ),
            Organisation.can_manage_grants == True
        )""",
        viewonly=True,
        order_by="Grant.name",
    )

    # For access_grants, we need to join through GrantRecipient for organization-level access
    # The logic is:
    # - Direct: Grant.id == UserRole.grant_id, OR
    # - Org-level: exists(GrantRecipient where GrantRecipient.grant_id == Grant.id
    #              AND GrantRecipient.organisation_id == UserRole.organisation_id)
    # We also filter by Organisation.can_manage_grants == False
    # NOTE: This does not account for platform admin privileges; this is specifically for normal users
    access_grants: Mapped[list[Grant]] = relationship(
        "Grant",
        secondary=_user_role_joined_to_organisation_and_grant_recipient,
        primaryjoin="User.id == UserRole.user_id",
        secondaryjoin="""and_(
            or_(
                Grant.id == UserRole.grant_id,
                and_(
                    Grant.id == GrantRecipient.grant_id,
                    UserRole.grant_id.is_(None)
                )
            ),
            Organisation.can_manage_grants == False
        )""",
        viewonly=True,
        order_by="Grant.name",
    )

    # this has some overlap with access_grants above but is most interested in the organisation you
    # have access to
    _grant_recipients: Mapped[list[GrantRecipient]] = relationship(
        "GrantRecipient",
        secondary=_user_role_joined_to_organisation,
        primaryjoin="User.id == UserRole.user_id",
        secondaryjoin="""and_(
            GrantRecipient.organisation_id == UserRole.organisation_id,
            or_(
                GrantRecipient.grant_id == UserRole.grant_id,
                UserRole.grant_id.is_(None)
            ),
            Organisation.can_manage_grants == False
        )""",
        viewonly=True,
        order_by="Organisation.name",
    )

    # Organisations the user has a role for, either directly on the organisation or via a grant on it.
    # Filtered to non-managed orgs, as we don't allow acting on behalf of managed orgs on Access.
    _access_organisations: Mapped[list[Organisation]] = relationship(
        "Organisation",
        secondary=_user_role_joined_to_organisation,
        primaryjoin="User.id == UserRole.user_id",
        secondaryjoin="""and_(
            Organisation.id == UserRole.organisation_id,
            Organisation.can_manage_grants == False
        )""",
        viewonly=True,
        order_by="Organisation.name",
    )

    def get_organisations(self, *, mode: OrganisationModeEnum = OrganisationModeEnum.LIVE) -> list[Organisation]:
        return [organisation for organisation in self._access_organisations if organisation.mode == mode]

    def get_grant_recipients(
        self, *, limit_to_organisation_id: uuid.UUID | None = None, limit_to_grant_id: uuid.UUID | None = None
    ) -> list[GrantRecipient]:
        return [
            gr
            for gr in self._grant_recipients
            if (gr.organisation.id == limit_to_organisation_id if limit_to_organisation_id is not None else True)
            and (gr.grant_id == limit_to_grant_id if limit_to_grant_id is not None else True)
        ]

    def get_grant_recipient(self, *, organisation_id: uuid.UUID, grant_id: uuid.UUID) -> GrantRecipient | None:
        return next(
            (gr for gr in self._grant_recipients if gr.organisation.id == organisation_id and gr.grant_id == grant_id),
            None,
        )

    last_logged_in_at_utc: Mapped[datetime | None] = mapped_column(nullable=True)

    # START: Flask-Login attributes
    # These ideally might be provided by UserMixin, except that breaks our type hinting when using this class in
    # SQLAlchemy queries. So we've just lifted the key attributes here directly.
    @property
    def is_active(self) -> bool:
        return True

    @property
    def is_authenticated(self) -> bool:
        return self.is_active

    @property
    def is_anonymous(self) -> bool:
        return False

    def get_id(self) -> str | None:
        return str(self.id)

    @property
    def email_domain(self) -> str:
        return validate_email(self.email, check_deliverability=False).domain

    @property
    def can_share_email_domain(self) -> bool:
        """Excludes commonly used and shared email providers, to avoid accidentally sharing more widely
        than the user would expect. Intended to avoid mistakes but will need monitoring.
        """
        return self.email_domain.casefold() not in SHARED_EMAIL_DOMAINS


class UserRole(BaseModel):
    __tablename__ = "user_role"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organisation.id", ondelete="CASCADE"), nullable=True
    )
    grant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("grant.id", ondelete="CASCADE"), nullable=True)
    permissions: Mapped[list[RoleEnum]] = mapped_column(
        postgresql.ARRAY(SqlEnum(RoleEnum, name="role_enum", validate_strings=True)),
        nullable=False,
    )

    user: Mapped[User] = relationship("User", back_populates="roles")
    organisation: Mapped[Organisation] = relationship("Organisation", back_populates="roles")
    grant: Mapped[Grant] = relationship("Grant")

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "organisation_id",
            "grant_id",
            name="uq_user_org_grant",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_user_roles_user_id", "user_id"),
        Index("ix_user_roles_organisation_id", "organisation_id"),
        Index("ix_user_roles_grant_id", "grant_id"),
        Index("ix_user_roles_user_id_organisation_id", "user_id", "organisation_id"),
        Index("ix_user_roles_user_id_grant_id", "user_id", "grant_id"),
        Index("ix_user_roles_organisation_id_role_id_grant_id", "user_id", "organisation_id", "grant_id"),
        CheckConstraint(
            "('CERTIFIER' != ALL(permissions) AND 'DATA_PROVIDER' != ALL(permissions)) OR organisation_id IS NOT NULL",
            name="non_admin_permissions_require_org",
        ),
        CheckConstraint("'MEMBER' = ANY(permissions)", name="member_permission_required"),
        CheckConstraint(
            "(organisation_id IS NULL AND grant_id IS NULL) or (organisation_id IS NOT NULL)",
            name="org_required_if_grant",
        ),
        CheckConstraint(
            (
                "('DATA_ANALYST' != ALL(permissions) AND 'GRANT_LIFECYCLE_MANAGER' != ALL(permissions)) "
                "OR (organisation_id IS NULL AND grant_id IS NULL)"
            ),
            name="platform_admin_permission_scope",
        ),
    )


class MagicLink(BaseModel):
    __tablename__ = "magic_link"

    code: Mapped[str] = mapped_column(unique=True, default=lambda: secrets.token_urlsafe(12))
    email: Mapped[CIStr] = mapped_column(nullable=True)

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"), nullable=True)
    collection_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("collection.id"), nullable=True)
    redirect_to_path: Mapped[str]
    expires_at_utc: Mapped[datetime]
    claimed_at_utc: Mapped[datetime | None]

    user: Mapped[User] = relationship("User", back_populates="magic_links")
    collection: Mapped[Collection] = relationship("Collection", back_populates="magic_links")

    __table_args__ = (Index(None, code, unique=True, postgresql_where="claimed_at_utc IS NOT NULL"),)

    @hybrid_property
    def is_usable(self) -> bool:
        return self.claimed_at_utc is None and self.expires_at_utc > datetime.now(utc).replace(tzinfo=None)

    @is_usable.inplace.expression
    @classmethod
    def _is_usable_expression(cls) -> ColumnElement[bool]:
        return cls.claimed_at_utc.is_(None) & (cls.expires_at_utc > func.now())


class Invitation(BaseModel):
    __tablename__ = "invitation"

    email: Mapped[CIStr]
    name: Mapped[str | None] = mapped_column(nullable=True)

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user.id"), nullable=True)
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organisation.id", ondelete="CASCADE"), nullable=True
    )
    grant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("grant.id", ondelete="CASCADE"), nullable=True)
    permissions: Mapped[list[RoleEnum]] = mapped_column(
        postgresql.ARRAY(SqlEnum(RoleEnum, name="role_enum", validate_strings=True)),
        nullable=False,
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user.id"), nullable=False)

    user: Mapped[User] = relationship("User", back_populates="invitations", foreign_keys=[user_id])
    organisation: Mapped[Organisation] = relationship("Organisation")
    grant: Mapped[Grant] = relationship("Grant")
    created_by: Mapped[User] = relationship("User", foreign_keys=[created_by_id])

    expires_at_utc: Mapped[datetime] = mapped_column(nullable=False)
    claimed_at_utc: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        CheckConstraint(
            "('CERTIFIER' != ALL(permissions) AND 'DATA_PROVIDER' != ALL(permissions)) OR organisation_id IS NOT NULL",
            name="non_admin_permissions_require_org",
        ),
        CheckConstraint(
            (
                "('DATA_ANALYST' != ALL(permissions) AND 'GRANT_LIFECYCLE_MANAGER' != ALL(permissions)) "
                "OR (organisation_id IS NULL AND grant_id IS NULL)"
            ),
            name="platform_admin_permission_scope",
        ),
        CheckConstraint("'MEMBER' = ANY(permissions)", name="member_permission_required"),
    )

    @hybrid_property
    def is_usable(self) -> bool:
        return self.claimed_at_utc is None and self.expires_at_utc > datetime.now(utc).replace(tzinfo=None)

    @is_usable.inplace.expression
    @classmethod
    def _is_usable_expression(cls) -> ColumnElement[bool]:
        return cls.claimed_at_utc.is_(None) & (cls.expires_at_utc > func.now())
