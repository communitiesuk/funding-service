"""
A module containing FactoryBoy definitions for our DB models. Do not use these classes directly - they should be
accessed through fixtures such as `grant_factory`, which can ensure the Flask app and DB are properly instrumented
for transactional isolation.
"""

import dataclasses
import datetime
import decimal
import random
import secrets
from dataclasses import field
from typing import Any, cast
from uuid import uuid4

import factory
import factory.fuzzy
import faker
from factory.alchemy import SQLAlchemyModelFactory
from flask import url_for
from sqlalchemy.exc import NoResultFound

from app import DATA_SET_EXTERNAL_ID_COLUMN_HEADER, DATA_SET_GRANT_RECIPIENT_COLUMN_HEADER, SubmissionStatusEnum
from app.common.audit import DatabaseModelChange
from app.common.collections.types import (
    AllAnswerTypes,
    DateAnswer,
    DecimalAnswer,
    EmailAnswer,
    FileUploadAnswer,
    IntegerAnswer,
    MultipleChoiceFromListAnswer,
    SingleChoiceFromListAnswer,
    TextMultiLineAnswer,
    TextSingleLineAnswer,
    YesNoAnswer,
)
from app.common.data.interfaces.collections import _validate_and_sync_component_references, update_submission_data
from app.common.data.models import (
    Collection,
    DataSource,
    DataSourceItem,
    DataSourceOrganisationItem,
    Expression,
    Form,
    Grant,
    GrantRecipient,
    Group,
    Organisation,
    Question,
    ReleaseNote,
    Submission,
    SubmissionEvent,
)
from app.common.data.models_audit import AuditEvent
from app.common.data.models_user import Invitation, MagicLink, User, UserRole
from app.common.data.types import (
    AuditEventType,
    CollectionType,
    ConditionsOperator,
    DataSourceFileMetadata,
    DataSourceSchema,
    DataSourceSchemaColumn,
    DataSourceType,
    ExpressionType,
    GrantRecipientModeEnum,
    GrantRecipientStatusEnum,
    GrantStatusEnum,
    NumberTypeEnum,
    OrganisationModeEnum,
    OrganisationType,
    QuestionDataOptions,
    QuestionDataType,
    QuestionPresentationOptions,
    RoleEnum,
    SubmissionEventType,
    SubmissionModeEnum,
    SubmissionVisibilityEnum,
)
from app.common.data.utils import generate_submission_reference
from app.common.expressions import ExpressionContext
from app.common.expressions.managed import AnyOf, GreaterThan, Specifically
from app.common.expressions.references import EvaluationStatement, ExpressionReference, InterpolationStatement
from app.common.helpers.collections import SubmissionHelper
from app.common.helpers.submission_events import SubmissionEventHelper
from app.extensions import db
from app.types import TRadioItem


def _required() -> None:
    raise ValueError("Value must be set explicitly for tests")


def _get_grant_managing_organisation() -> Organisation:
    """
    Get or create an organisation that can manage grants.

    When we remove the block on >1 org.can_manage_grants, this should be removed.

    In integration tests: returns the existing org with can_manage_grants=True from the DB.
    In unit tests: creates a new in-memory org instance (no DB access).
    """
    try:
        # Now query the database - this will work in integration tests
        org = db.session.query(Organisation).where(Organisation.can_manage_grants.is_(True)).one()
        return org
    except NoResultFound:
        org = Organisation(
            name="MHCLG",
            can_manage_grants=True,
            external_id="GB-GOV-27",
            type=OrganisationType.CENTRAL_GOVERNMENT,
            iati_id="GB-GOV-27",
        )
        db.session.add(org)
        db.session.commit()
        return org
    except RuntimeError:
        # DB access blocked or we're using factory.build() - we're in unit tests or building in-memory
        # Create an in-memory organisation instance directly without using the factory
        # to avoid triggering session access in the factory's Meta class
        return Organisation(
            id=uuid4(),
            name="Test Organisation",
            can_manage_grants=True,
        )


class _GrantFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Grant
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    ggis_number = factory.Sequence(lambda n: f"GGIS-{n:06d}")
    name = factory.Sequence(lambda n: "Grant %d" % n)
    slug = factory.Sequence(lambda n: "grant-%d" % n)
    code = factory.Sequence(lambda n: f"GRANT-{n}")
    status = GrantStatusEnum.ONBOARDING
    description = factory.Faker("text", max_nb_chars=200)
    primary_contact_name = factory.Faker("name")
    primary_contact_email = factory.Faker("email")
    organisation_id = factory.LazyAttribute(lambda o: o.organisation.id)
    organisation = factory.LazyFunction(_get_grant_managing_organisation)


class _UserFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = User
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    name = factory.Faker("name")
    email = factory.Faker("email")
    azure_ad_subject_id = factory.fuzzy.FuzzyText(length=25)
    last_logged_in_at_utc = factory.LazyFunction(lambda: datetime.datetime.now())


def _typed_id_for_org(org_type: OrganisationType, external_id: str) -> str:
    prefix = org_type.external_id_prefix
    if prefix and external_id.startswith(prefix):
        return external_id.removeprefix(prefix)
    return external_id


def _make_external_id(org_type: OrganisationType, base_id: str) -> str:
    prefix = org_type.external_id_prefix
    if prefix and not base_id.startswith(prefix):
        return f"{prefix}{base_id}"
    return base_id


def _generate_base_id(org_type: OrganisationType, n: int) -> str:
    field = org_type.typed_id_field
    if field == "iati_id":
        return f"GB-GOV-{n + 100}"
    if field == "ons_lad_id":
        return f"E{n:08d}"
    return f"{n:09d}"


class _OrganisationFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Organisation
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        exclude = ["_seq"]

    id = factory.LazyFunction(uuid4)
    _seq = factory.Sequence(lambda n: n)
    external_id = factory.LazyAttribute(lambda o: _make_external_id(o.type, _generate_base_id(o.type, o._seq)))
    name = factory.Sequence(lambda n: "Organisation %d" % n)
    can_manage_grants = False

    mode = OrganisationModeEnum.LIVE
    type = OrganisationType.UNITARY_AUTHORITY

    iati_id = factory.LazyAttribute(
        lambda o: _typed_id_for_org(o.type, o.external_id) if o.type.typed_id_field == "iati_id" else None
    )
    ons_lad_id = factory.LazyAttribute(
        lambda o: _typed_id_for_org(o.type, o.external_id) if o.type.typed_id_field == "ons_lad_id" else None
    )
    companies_house_number = factory.LazyAttribute(
        lambda o: (
            _typed_id_for_org(o.type, o.external_id) if o.type.typed_id_field == "companies_house_number" else None
        )
    )
    charity_commission_number = factory.LazyAttribute(
        lambda o: (
            _typed_id_for_org(o.type, o.external_id) if o.type.typed_id_field == "charity_commission_number" else None
        )
    )
    custom_code = factory.LazyAttribute(
        lambda o: _typed_id_for_org(o.type, o.external_id) if o.type.typed_id_field == "custom_code" else None
    )

    @factory.post_generation
    def with_matching_test_org(obj: Organisation, create: bool, extracted: bool, **kwargs: Any) -> None:
        if not extracted or obj.mode != OrganisationModeEnum.LIVE:
            return

        test_org = _OrganisationFactory.build(
            external_id=obj.external_id,
            name=Organisation.make_test_name(obj.name),
            status=obj.status,
            type=obj.type,
            active_date=obj.active_date,
            retirement_date=obj.retirement_date,
            can_manage_grants=obj.can_manage_grants,
            mode=OrganisationModeEnum.TEST,
        )
        if create:
            db.session.add(test_org)
            db.session.commit()


class _GrantRecipientFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = GrantRecipient
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    grant_id = factory.LazyAttribute(lambda o: o.grant.id)
    grant = factory.SubFactory(_GrantFactory)
    organisation_id = factory.LazyAttribute(lambda o: o.organisation.id)
    organisation = factory.SubFactory(_OrganisationFactory, can_manage_grants=False)

    mode = GrantRecipientModeEnum.LIVE
    status = GrantRecipientStatusEnum.AWARDED


class _UserRoleFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = UserRole
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    user_id = factory.LazyAttribute(lambda o: o.user.id)
    user = factory.SubFactory(_UserFactory)
    organisation_id = factory.LazyAttribute(
        lambda o: o.organisation.id if o.organisation else o.grant.organisation.id if o.grant else None
    )
    # NOTE: if no organisation set explicitly, will default to the grant's org - ie a deliver grant funding role
    organisation = factory.LazyAttribute(lambda o: o.grant.organisation if o.grant else None)
    grant_id = factory.LazyAttribute(lambda o: o.grant.id if o.grant else None)
    grant = None
    permissions = None  # This needs to be overridden when initialising the factory

    class Params:
        has_organisation = factory.Trait(
            organisation_id=factory.LazyAttribute(lambda o: o.organisation.id),
            organisation=factory.SubFactory(_OrganisationFactory),
        )
        has_grant = factory.Trait(
            organisation_id=factory.LazyAttribute(lambda o: o.grant.organisation.id),
            organisation=factory.LazyAttribute(lambda o: o.grant.organisation),
            grant_id=factory.LazyAttribute(lambda o: o.grant.id),
            grant=factory.SubFactory(_GrantFactory),
        )

    @classmethod
    def _adjust_kwargs(cls, **kwargs: Any) -> Any:
        if kwargs["permissions"] is None:
            kwargs["permissions"] = []
        if RoleEnum.MEMBER not in kwargs["permissions"]:
            kwargs["permissions"].append(RoleEnum.MEMBER)
        return kwargs


class _MagicLinkFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = MagicLink
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    code = factory.LazyFunction(lambda: secrets.token_urlsafe(12))
    user_id = factory.LazyAttribute(lambda o: o.user.id if o.user else None)  # noqa: E731
    user = None
    collection_id = factory.LazyAttribute(lambda o: o.collection.id if o.collection else None)  # noqa: E731
    collection = None
    email = factory.Faker("email")
    redirect_to_path = factory.LazyFunction(lambda: url_for("deliver_grant_funding.list_grants"))
    expires_at_utc = factory.LazyFunction(lambda: datetime.datetime.now() + datetime.timedelta(minutes=15))
    claimed_at_utc = None


class _CollectionFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Collection
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    name = factory.Sequence(lambda n: "Collection %d" % n)
    slug = factory.Sequence(lambda n: "collection-%d" % n)
    type = CollectionType.MONITORING_REPORT
    requires_certification = True  # note: this'll need to change when we have more than just monitoring reports
    allow_submission_reopening = True
    allow_edits_after_submission_deadline = True
    allow_public_sign_up = False
    send_deadline_reminder_emails = True
    send_overdue_emails = True

    created_by_id = factory.LazyAttribute(lambda o: o.created_by.id)
    created_by = factory.SubFactory(_UserFactory)

    grant_id = factory.LazyAttribute(lambda o: o.grant.id)
    grant = factory.SubFactory(_GrantFactory)

    submission_visibility = factory.LazyAttribute(
        lambda o: (
            SubmissionVisibilityEnum.REQUIRES_CLOSED_COLLECTION
            if o.allow_public_sign_up
            else SubmissionVisibilityEnum.ALWAYS_VISIBLE
        )
    )

    @factory.post_generation
    def create_completed_submissions_conditional_question(
        obj: Collection,
        create,
        extracted,
        preview: bool = False,
        test: bool = False,
        live: bool = False,
        **kwargs,
    ) -> None:
        if not live and not test and not preview:
            return

        form = _FormFactory.create(collection=obj, title="Export test form", slug="export-test-form")

        # Create a conditional branch of questions
        q1 = _QuestionFactory.create(
            name="Number of cups of tea",
            form=form,
            data_type=QuestionDataType.NUMBER,
            text="How many cups of tea do you drink in a week?",
        )
        q2 = _QuestionFactory.create(
            name="Tea bag pack size",
            form=form,
            data_type=QuestionDataType.NUMBER,
            text="What size pack of teabags do you usually buy?",
            expressions=[
                Expression.from_evaluatable_expression(
                    GreaterThan(subject_reference=ExpressionReference.from_question(q1), minimum_value=30),
                    ExpressionType.CONDITION,
                    _UserFactory.create(),
                )
            ],
        )
        q3 = _QuestionFactory.create(
            name="Favourite dunking biscuit",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is your favourite biscuit to dunk?",
        )

        def _create_submission(mode: SubmissionModeEnum, complete_question_2: bool = False) -> None:
            sub = _SubmissionFactory.create(collection=obj, mode=mode)
            sub.data_manager.set(q1, IntegerAnswer(value=(40 if complete_question_2 else 20)))
            if complete_question_2:
                sub.data_manager.set(q2, IntegerAnswer(value=80))
            sub.data_manager.set(q3, TextSingleLineAnswer("digestive"))

            if create:
                update_submission_data(sub)
            else:
                sub._data = sub.data_manager.data

        if preview:
            _create_submission(SubmissionModeEnum.PREVIEW, complete_question_2=True)
            _create_submission(SubmissionModeEnum.PREVIEW, complete_question_2=False)
        if test:
            _create_submission(SubmissionModeEnum.TEST, complete_question_2=True)
            _create_submission(SubmissionModeEnum.TEST, complete_question_2=False)
        if live:
            _create_submission(SubmissionModeEnum.LIVE, complete_question_2=True)
            _create_submission(SubmissionModeEnum.LIVE, complete_question_2=False)

        if create:
            db.session.commit()

    @factory.post_generation
    def create_completed_submissions_conditional_question_random(
        obj: Collection,
        create,
        extracted,
        preview: int = 0,
        test: int = 0,
        live: int = 0,
        **kwargs,
    ) -> None:
        if not live and not test and not preview:
            return

        form = _FormFactory.create(collection=obj, title="Export test form", slug="export-test-form")

        # Create a conditional branch of questions
        q1 = _QuestionFactory.create(
            name="Number of cups of tea",
            form=form,
            data_type=QuestionDataType.NUMBER,
            text="How many cups of tea do you drink in a week?",
        )
        q2 = _QuestionFactory.create(
            name="Buy teabags in bulk",
            form=form,
            data_type=QuestionDataType.YES_NO,
            text="Do you buy teabags in bulk?",
            expressions=[
                Expression.from_evaluatable_expression(
                    GreaterThan(subject_reference=ExpressionReference.from_question(q1), minimum_value=30),
                    ExpressionType.CONDITION,
                    _UserFactory.create(),
                )
            ],
        )
        q3 = _QuestionFactory.create(
            name="Favourite dunking biscuit",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is your favourite biscuit to dunk?",
        )
        q4 = _QuestionFactory.create(
            name="Favourite brand of teabags",
            form=form,
            data_type=QuestionDataType.RADIOS,
            text="What is your favourite brand of teabags?",
        )
        q5 = _QuestionFactory.create(
            name="Favourite brand of teabags (Other)",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is your favourite brand of teabags (Other)?",
            expressions=[
                Expression.from_evaluatable_expression(
                    AnyOf(
                        subject_reference=ExpressionReference.from_question(q4),
                        items=[
                            cast(
                                TRadioItem, {"key": q4.data_source.items[0].key, "label": q4.data_source.items[0].label}
                            )
                        ],
                    ),
                    ExpressionType.CONDITION,
                    _UserFactory.create(),
                )
            ],
        )
        q6 = _QuestionFactory.create(
            name="Favourite types of cheese",
            form=form,
            data_type=QuestionDataType.CHECKBOXES,
            text="What are your favourite types of cheese?",
        )
        q7 = _QuestionFactory.create(
            name="Favourite type of cheese (Other)",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is your type of cheese (Other)?",
            expressions=[
                Expression.from_evaluatable_expression(
                    Specifically(
                        subject_reference=ExpressionReference.from_question(q4),
                        item=cast(
                            TRadioItem, {"key": q4.data_source.items[0].key, "label": q4.data_source.items[0].label}
                        ),
                    ),
                    ExpressionType.CONDITION,
                    _UserFactory.create(),
                )
            ],
        )

        def _create_submission(mode: SubmissionModeEnum, count: int = 0) -> None:
            for _ in range(count):
                sub = _SubmissionFactory.create(collection=obj, mode=mode)
                sub.data_manager.set(q1, IntegerAnswer(value=faker.Faker().random_int(min=0, max=60)))
                sub.data_manager.set(q2, YesNoAnswer(random.choice([True, False])))
                sub.data_manager.set(q3, TextSingleLineAnswer(faker.Faker().word()))
                item_choice = faker.Faker().random_int(min=0, max=2)
                sub.data_manager.set(
                    q4,
                    SingleChoiceFromListAnswer(
                        key=q4.data_source.items[item_choice].key, label=q4.data_source.items[item_choice].label
                    ),
                )
                sub.data_manager.set(q5, TextSingleLineAnswer(faker.Faker().word()))
                sub.data_manager.set(
                    q6,
                    MultipleChoiceFromListAnswer(
                        choices=[
                            {"key": q6.data_source.items[0].key, "label": q6.data_source.items[0].label},
                            {"key": q6.data_source.items[-1].key, "label": q6.data_source.items[-1].label},
                        ]
                    ),
                )
                sub.data_manager.set(q7, TextSingleLineAnswer(faker.Faker().word()))

        _create_submission(SubmissionModeEnum.PREVIEW, preview)
        _create_submission(SubmissionModeEnum.TEST, test)
        _create_submission(SubmissionModeEnum.LIVE, live)

    @factory.post_generation
    def create_completed_submissions_each_question_type(
        obj: Collection,
        create,
        extracted,
        preview: int = 0,
        test: int = 0,
        live: int = 0,
        use_random_data: bool = True,
        **kwargs,
    ) -> None:
        if not test and not live and not preview:
            return
        form = _FormFactory.create(collection=obj, title="Export test form", slug="export-test-form")

        # Assertion to remind us to add more question types here when we start supporting them
        assert len(QuestionDataType) == 10, "If you have added a new question type, please update this factory."

        # Create a question of each supported type
        q1 = _QuestionFactory.create(
            name="Your name", form=form, data_type=QuestionDataType.TEXT_SINGLE_LINE, text="What is your name?"
        )
        q2 = _QuestionFactory.create(
            name="Your quest", form=form, data_type=QuestionDataType.TEXT_MULTI_LINE, text="What is your quest?"
        )
        q3 = _QuestionFactory.create(
            name="Airspeed velocity",
            form=form,
            data_type=QuestionDataType.NUMBER,
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.INTEGER),
            text="What is the airspeed velocity of an unladen swallow?",
        )
        q3a = _QuestionFactory.create(
            name="Dog price",
            form=form,
            data_type=QuestionDataType.NUMBER,
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.DECIMAL, max_decimal_places=2),
            text="How much is that doggy in the window?",
        )
        q4 = _QuestionFactory.create(
            form=form,
            data_type=QuestionDataType.RADIOS,
            text="What is the best option?",
            name="Best option",
        )
        q5 = _QuestionFactory.create(
            form=form, data_type=QuestionDataType.YES_NO, text="Do you like cheese?", name="Like cheese"
        )
        q6 = _QuestionFactory.create(
            form=form, data_type=QuestionDataType.EMAIL, text="What is your email address?", name="Email address"
        )
        q7 = _QuestionFactory.create(
            form=form, data_type=QuestionDataType.URL, text="What is your website address?", name="Website address"
        )
        q8 = _QuestionFactory.create(
            form=form,
            data_type=QuestionDataType.CHECKBOXES,
            text="What are your favourite cheeses?",
            name="Favourite cheeses",
            data_source__items=[],
        )

        q8.data_source.items = [
            _DataSourceItemFactory.build(data_source=q8.data_source, key=key, label=label)
            for key, label in [("cheddar", "Cheddar"), ("brie", "Brie"), ("stilton", "Stilton")]
        ]
        q9 = _QuestionFactory.create(
            name="Last cheese purchase date",
            form=form,
            data_type=QuestionDataType.DATE,
            text="When did you last buy some cheese?",
        )
        q10 = _QuestionFactory.create(
            name="Supporting document",
            form=form,
            data_type=QuestionDataType.FILE_UPLOAD,
            text="Upload a supporting document",
        )

        def _create_submission_of_type(submission_mode: SubmissionModeEnum, count: int) -> None:
            for _ in range(0, count):
                item_choice = faker.Faker().random_int(min=0, max=2) if use_random_data else 0
                sub = _SubmissionFactory.create(
                    collection=obj,
                    mode=submission_mode,
                )
                sub.data_manager.set(
                    q1,
                    TextSingleLineAnswer(faker.Faker().name() if use_random_data else "test name"),
                )
                sub.data_manager.set(
                    q2,
                    TextMultiLineAnswer(
                        "\r\n".join(faker.Faker().sentences(nb=3)) if use_random_data else "Line 1\r\nline2\r\nline 3"
                    ),
                )
                sub.data_manager.set(
                    q3,
                    IntegerAnswer(value=(faker.Faker().random_number(2) if use_random_data else 123)),
                )
                sub.data_manager.set(
                    q3a,
                    DecimalAnswer(
                        value=(
                            decimal.Decimal(f"{faker.Faker().random_number(2)}.{faker.Faker().random_number(2)}")
                            if use_random_data
                            else decimal.Decimal("456.78")
                        )
                    ),
                )
                sub.data_manager.set(
                    q4,
                    SingleChoiceFromListAnswer(
                        key=q4.data_source.items[item_choice].key, label=q4.data_source.items[item_choice].label
                    ),
                )
                sub.data_manager.set(
                    q5,
                    YesNoAnswer(random.choice([True, False]) if use_random_data else True),
                )
                sub.data_manager.set(
                    q6,
                    TextSingleLineAnswer(faker.Faker().email() if use_random_data else "test@email.com"),
                )
                sub.data_manager.set(
                    q7,
                    TextSingleLineAnswer(
                        faker.Faker().url()
                        if use_random_data
                        else "https://www.gov.uk/government/organisations/ministry-of-housing-communities-local-government"
                    ),
                )
                sub.data_manager.set(
                    q8,
                    MultipleChoiceFromListAnswer(
                        choices=[
                            {"key": q8.data_source.items[0].key, "label": q8.data_source.items[0].label},
                            {"key": q8.data_source.items[-1].key, "label": q8.data_source.items[-1].label},
                        ]
                    ),
                )
                sub.data_manager.set(
                    q9,
                    DateAnswer(
                        answer=datetime.datetime.strptime(faker.Faker().date(), "%Y-%m-%d").date()
                        if use_random_data
                        else datetime.date(2025, 1, 1)
                    ),
                )
                sub.data_manager.set(
                    q10,
                    FileUploadAnswer(
                        filename=faker.Faker().file_name(extension="pdf") if use_random_data else "test-document.pdf",
                        size=0,
                        mime_type="application/pdf",
                    ),
                )
                sub.status = SubmissionStatusEnum.IN_PROGRESS

                if create:
                    update_submission_data(sub)
                else:
                    sub._data = sub.data_manager.data

        _create_submission_of_type(SubmissionModeEnum.PREVIEW, preview)
        _create_submission_of_type(SubmissionModeEnum.TEST, test)
        _create_submission_of_type(SubmissionModeEnum.LIVE, live)

        if create:
            db.session.commit()

    @factory.post_generation
    def create_submissions(
        obj: Collection,
        create,
        extracted,
        preview: int = 0,
        test: int = 0,
        live: int = 0,
        **kwargs,
    ) -> None:
        """
        Uses this pattern https://factoryboy.readthedocs.io/en/stable/reference.html#post-generation-hooks to create
        submissions for the collection of different types.
        Doesn't use a sub/related factory because of circular import problems.
        :param create:
        :param extracted:
        :param test: Number of test submissions to create
        :param live: Number of live submissions to create
        :param kwargs:
        :return:
        """
        for _ in range(0, preview):
            _SubmissionFactory.create(collection=obj, mode=SubmissionModeEnum.PREVIEW)
        for _ in range(0, test):
            _SubmissionFactory.create(collection=obj, mode=SubmissionModeEnum.TEST)
        for _ in range(0, live):
            _SubmissionFactory.create(collection=obj, mode=SubmissionModeEnum.LIVE)

    @factory.post_generation
    def create_completed_submissions_add_another_nested_group(
        obj: Collection,
        create,
        extracted,
        preview: int = 0,
        test: int = 0,
        live: int = 0,
        use_random_data: bool = True,
        number_of_add_another_answers: int = 5,
        **kwargs,
    ) -> None:
        if not test and not live and not preview:
            return
        form = _FormFactory.create(
            collection=obj, title="Add another nested group test form", slug="add-another-nested-group-test-form"
        )

        # Create a form with a nested add another group
        q1 = _QuestionFactory.create(
            name="Your name", form=form, data_type=QuestionDataType.TEXT_SINGLE_LINE, text="What is your name?"
        )
        g1 = _GroupFactory.create(
            name="Organisation details test group",
            text="Organisation details test group",
            slug="org-details-test-group",
            form=form,
        )
        q2 = _QuestionFactory.create(
            name="Organisation name",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is your organisation name?",
            parent=g1,
        )
        g2 = _GroupFactory.create(
            name="Organisation contacts test group",
            text="Organisation contacts test group",
            slug="org-contacts-test-group",
            parent=g1,
            add_another=True,
            form=form,
        )
        q3 = _QuestionFactory.create(
            name="Contact name",
            form=form,
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            text="What is the name of this person?",
            parent=g2,
        )
        q4 = _QuestionFactory.create(
            form=form,
            data_type=QuestionDataType.EMAIL,
            text="What is this person's email address?",
            name="Contact email",
            parent=g2,
        )
        q5 = _QuestionFactory.create(
            name="Length of service",
            form=form,
            data_type=QuestionDataType.NUMBER,
            text="How many years have you worked here?",
        )

        def _create_submission_of_type(submission_mode: SubmissionModeEnum, count: int) -> None:
            for _ in range(0, count):
                sub = _SubmissionFactory.create(collection=obj, mode=submission_mode)
                sub.data_manager.set(
                    q1,
                    TextSingleLineAnswer(faker.Faker().name() if use_random_data else "test name"),
                )
                sub.data_manager.set(
                    q2,
                    TextSingleLineAnswer(faker.Faker().name() if use_random_data else "test org name"),
                )
                for i in range(0, number_of_add_another_answers):
                    sub.data_manager.set(
                        q3,
                        TextSingleLineAnswer(faker.Faker().name() if use_random_data else f"test name {i}"),
                        add_another_index=i,
                    )
                    sub.data_manager.set(
                        q4,
                        EmailAnswer(faker.Faker().company_email() if use_random_data else f"test_user_{i}@email.com"),
                        add_another_index=i,
                    )
                sub.data_manager.set(
                    q5,
                    IntegerAnswer(value=random.randint(0, 10) if use_random_data else 3),
                )
                sub.status = SubmissionStatusEnum.IN_PROGRESS

                if create:
                    update_submission_data(sub)
                else:
                    sub._data = sub.data_manager.data

        _create_submission_of_type(SubmissionModeEnum.PREVIEW, preview)
        _create_submission_of_type(SubmissionModeEnum.TEST, test)
        _create_submission_of_type(SubmissionModeEnum.LIVE, live)

        if create:
            db.session.commit()

    @factory.post_generation
    def commit_the_things_to_clean_the_session(obj, create, extracted, **kwargs):
        # Runs after all of the other post_generation hooks (hopefully) and commits anything created to the DB,
        # so that our clean-session-tracking logic has a clean session again.
        if create:
            _CollectionFactory._meta.sqlalchemy_session_factory().commit()  # ty: ignore[missing-attribute]


@dataclasses.dataclass
class FactoryAnswer:
    question: Question
    answer: AllAnswerTypes
    add_another_index: int | None = field(kw_only=True, default=None)


class _SubmissionFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Submission
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    mode = SubmissionModeEnum.PREVIEW
    _data = factory.LazyFunction(dict)

    created_by_id = factory.LazyAttribute(lambda o: o.created_by.id)
    created_by = factory.SubFactory(_UserFactory)

    collection = factory.SubFactory(_CollectionFactory)
    collection_id = factory.LazyAttribute(lambda o: o.collection.id)

    reference = factory.LazyAttribute(lambda o: generate_submission_reference(o.collection))

    grant_recipient = factory.LazyAttribute(
        lambda o: (
            _GrantRecipientFactory.build(grant=o.collection.grant if o.collection else None)
            if o.mode != SubmissionModeEnum.PREVIEW
            else None
        )
    )
    grant_recipient_id = factory.LazyAttribute(lambda o: o.grant_recipient.id if o.grant_recipient else None)

    status = SubmissionStatusEnum.NOT_STARTED

    @factory.post_generation
    def answers(obj: Submission, create, extracted: list[FactoryAnswer], **kwargs):
        if extracted:
            for entry in extracted:
                obj.data_manager.set(entry.question, entry.answer, add_another_index=entry.add_another_index)

        if create:
            SubmissionHelper(obj)._sync_submission_data_and_status()
            db.session.commit()
        else:
            obj._data = obj.data_manager.data

            # TODO: This could be made smarter to work out READY_TO_SUBMIT;
            if obj.status is None:
                obj.status = SubmissionStatusEnum.IN_PROGRESS if extracted else SubmissionStatusEnum.NOT_STARTED

    # TODO: Take 'events' here and process the submission status to get the right thing


class _FormFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Form
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    title = factory.Sequence(lambda n: "Form %d" % n)
    slug = factory.Sequence(lambda n: "form-%d" % n)
    order = factory.LazyAttribute(lambda o: len(o.collection.forms))

    collection = factory.SubFactory(_CollectionFactory)
    collection_id = factory.LazyAttribute(lambda o: o.collection.id)


class _DataSourceOrganisationItemFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = DataSourceOrganisationItem
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)

    _data = factory.LazyFunction(dict)
    external_id = factory.LazyFunction(_required)
    data_source_id = factory.LazyAttribute(lambda o: o.data_source.id)
    data_source = None


class _DataSourceItemFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = DataSourceItem
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    order = factory.Sequence(lambda n: n)
    key = factory.Sequence(lambda n: "key-%d" % n)
    label = factory.Sequence(lambda n: "Option %d" % n)

    data_source_id = factory.LazyAttribute(lambda o: o.data_source.id if o.data_source else None)
    data_source = None


_GRANT_RECIPIENT_DEFAULT_SCHEMA = DataSourceSchema.model_validate(
    {
        "c_allocation": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(prefix="£"),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.INTEGER),
            original_column_name="Allocation",
        )
    }
)
ALL_COLUMN_TYPE_HEADERS_LIST = [
    DATA_SET_EXTERNAL_ID_COLUMN_HEADER,
    DATA_SET_GRANT_RECIPIENT_COLUMN_HEADER,
    "British pounds",
    "Decimal number",
    "Just text",
    "Whole number",
    "Whole number prefix",
    "Whole number suffix",
]
ALL_COLUMN_TYPE_HEADERS_STR = ",".join(ALL_COLUMN_TYPE_HEADERS_LIST)
_GRANT_RECIPIENT_SCHEMA_WITH_COLUMN_OF_EACH_TYPE = DataSourceSchema.model_validate(
    {
        "c_british_pounds": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(prefix="£"),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.DECIMAL, max_decimal_places=2),
            original_column_name="British pounds",
        ),
        "c_decimal_number": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.DECIMAL, max_decimal_places=3),
            original_column_name="Decimal number",
        ),
        "c_just_text": DataSourceSchemaColumn(
            data_type=QuestionDataType.TEXT_SINGLE_LINE,
            presentation_options=QuestionPresentationOptions(),
            data_options=QuestionDataOptions(),
            original_column_name="Just text",
        ),
        "c_whole_number": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.INTEGER),
            original_column_name="Whole number",
        ),
        "c_whole_number_prefix": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(prefix="$"),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.INTEGER),
            original_column_name="Whole number prefix",
        ),
        "c_whole_number_suffix": DataSourceSchemaColumn(
            data_type=QuestionDataType.NUMBER,
            presentation_options=QuestionPresentationOptions(suffix="km"),
            data_options=QuestionDataOptions(number_type=NumberTypeEnum.INTEGER),
            original_column_name="Whole number suffix",
        ),
    }
)


class _DataSourceFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = DataSource
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    class Params:
        has_column_of_each_type = factory.Trait(
            schema=_GRANT_RECIPIENT_SCHEMA_WITH_COLUMN_OF_EACH_TYPE,
        )

    id = factory.LazyFunction(uuid4)
    type = DataSourceType.CUSTOM
    name: str

    # No organisation items are created by default - tests which need them should create them explicitly and set the
    # items size to 0
    organisation_items = []
    items = factory.Maybe(
        factory.LazyAttribute(lambda o: o.type == DataSourceType.CUSTOM),
        yes_declaration=factory.RelatedFactoryList(
            _DataSourceItemFactory,
            factory_related_name="data_source",  # Triggers parent relation mapping
            size=3,
        ),
        no_declaration=[],
    )

    @classmethod
    def _adjust_kwargs(cls, **kwargs) -> dict[str, Any]:
        ds_type = kwargs.get("type", DataSourceType.CUSTOM)

        match ds_type:
            case DataSourceType.GRANT_RECIPIENT:
                kwargs.setdefault("name", "Grant allocation")
                if not kwargs.get("schema", None):
                    kwargs["schema"] = _GRANT_RECIPIENT_DEFAULT_SCHEMA

                kwargs.setdefault(
                    "file_metadata",
                    DataSourceFileMetadata.model_validate({"s3_key": "file/key", "original_filename": "test-file.csv"}),
                )
            case DataSourceType.CUSTOM:
                pass

        return kwargs

    @factory.post_generation
    def create_gr_org_items(obj: DataSource, create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if create and extracted:
            if obj.collection and obj.collection.grant:
                if not obj.schema or not len(obj.schema.root.items()) == 1 or "c_allocation" not in obj.schema.root:
                    raise ValueError("Cannot create GR org items for something other than the default schema")
                gr_data = kwargs.get("data", [])
                grant_recipients = sorted(obj.collection.grant.grant_recipients, key=lambda gr: gr.organisation.name)
                for i, gr in enumerate(grant_recipients):
                    _DataSourceOrganisationItemFactory.create(
                        data_source=obj,
                        external_id=gr.organisation.external_id,
                        _data={"c_allocation": gr_data[i] if gr_data else faker.Faker().random_int(min=1000, max=2000)},
                    )

    grant = None
    grant_id = factory.LazyAttribute(lambda o: o.grant.id if o.grant else None)

    collection = None
    collection_id = factory.LazyAttribute(lambda o: o.collection.id if o.collection else None)

    created_at_utc = factory.LazyFunction(lambda: datetime.datetime.now())
    created_by = None
    created_by_id = factory.LazyAttribute(lambda o: o.created_by.id if o.created_by else None)

    updated_at_utc = factory.LazyAttribute(
        lambda o: datetime.datetime.now() if o.updated_by is not None else o.created_at_utc
    )
    updated_by = None
    updated_by_id = factory.LazyAttribute(lambda o: o.updated_by.id if o.updated_by else None)


class _QuestionFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Question
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"
        exclude = ("needs_data_source",)

    id = factory.LazyFunction(uuid4)
    text = factory.Sequence(lambda n: InterpolationStatement("Question %d" % n))
    name = factory.Sequence(lambda n: "Question name %d" % n)
    slug = factory.Sequence(lambda n: "question-%d" % n)
    order = factory.LazyAttribute(
        lambda o: len(o.parent.components) if getattr(o, "parent", None) else len(o.form.components)
    )
    data_type = QuestionDataType.TEXT_SINGLE_LINE
    add_another = False

    form = factory.Maybe(
        decider="parent",
        yes_declaration=factory.LazyAttribute(lambda o: o.parent.form),
        no_declaration=factory.SubFactory(_FormFactory),
    )
    form_id = factory.LazyAttribute(lambda o: o.form.id)

    needs_data_source = factory.LazyAttribute(
        lambda o: o.data_type in [QuestionDataType.RADIOS, QuestionDataType.CHECKBOXES]
    )
    data_source = factory.Maybe(
        "needs_data_source",
        yes_declaration=factory.SubFactory(_DataSourceFactory),
        no_declaration=None,
    )
    data_source_id = factory.LazyAttribute(lambda o: o.data_source.id if o.data_source else None)
    parent = None
    parent_id = factory.LazyAttribute(lambda o: o.parent.id if o.parent else None)

    presentation_options = factory.LazyFunction(lambda: QuestionPresentationOptions())
    data_options = factory.LazyFunction(lambda: QuestionDataOptions())
    conditions_operator = ConditionsOperator.ALL

    @factory.post_generation
    def form_components_join(obj: Question, create: bool, extracted: list[Any], **kwargs: Any) -> None:
        # Force the update of the form list of components as the join doesn't work before this is flushed to database
        if not create:
            obj.form.components = [component for component in obj.form.components if component.parent is None]  # ty: ignore[invalid-assignment]
            obj.form.clear_caches()

    @factory.post_generation
    def expressions(obj, create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not extracted:
            return
        for expression in extracted:
            expression.question_id = obj.id
            obj.expressions.append(expression)

        if create:
            db.session.add(expression)
            db.session.commit()

    @factory.post_generation
    def _fix_interpolation(obj: "Question", create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not isinstance(obj.text, InterpolationStatement | None):
            obj.text = InterpolationStatement(obj.text)
        if not isinstance(obj.hint, InterpolationStatement | None):
            obj.hint = InterpolationStatement(obj.hint)
        if not isinstance(obj.guidance_body, InterpolationStatement | None):
            obj.guidance_body = InterpolationStatement(obj.guidance_body)

    @factory.post_generation
    def _references(obj: "Question", create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not create:
            return

        _validate_and_sync_component_references(
            obj,
            ExpressionContext.build_expression_context(collection=obj.form.collection, mode="interpolation"),
        )

        # Wipe the cache of questions on a form - because we're likely to be creating more forms/questions
        obj.form.clear_caches()
        db.session.commit()


class _GroupFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Group
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    text = factory.Sequence(lambda n: InterpolationStatement("Group %d" % n))
    name = factory.Sequence(lambda n: "Group name %d" % n)
    slug = factory.Sequence(lambda n: "group-%d" % n)
    order = factory.LazyAttribute(
        lambda o: len(o.parent.components) if getattr(o, "parent", None) else len(o.form.components)
    )

    form = factory.SubFactory(_FormFactory)
    form_id = factory.LazyAttribute(lambda o: o.form.id)
    add_another = False

    parent = None
    parent_id = factory.LazyAttribute(lambda o: o.parent.id if o.parent else None)

    presentation_options = factory.LazyFunction(lambda: QuestionPresentationOptions())
    conditions_operator = ConditionsOperator.ALL

    @factory.post_generation
    def form_components_join(obj: Group, create: bool, extracted: list[Any], **kwargs: Any) -> None:
        # Force the update of the form list of components as the join doesn't work before this is flushed to database
        if not create:
            obj.form.components = [component for component in obj.form.components if component.parent is None]  # ty: ignore[invalid-assignment]
            obj.form.clear_caches()

    @factory.post_generation
    def expressions(obj, create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not extracted:
            return
        for expression in extracted:
            expression.question_id = obj.id
            db.session.add(expression)
            obj.expressions.append(expression)

        if create:
            db.session.commit()

    @factory.post_generation
    def _fix_interpolation(obj: "Group", create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not isinstance(obj.text, InterpolationStatement | None):
            obj.text = InterpolationStatement(obj.text)
        if not isinstance(obj.hint, InterpolationStatement | None):
            obj.hint = InterpolationStatement(obj.hint)
        if not isinstance(obj.guidance_body, InterpolationStatement | None):
            obj.guidance_body = InterpolationStatement(obj.guidance_body)
        if not isinstance(obj.add_another_guidance_body, InterpolationStatement | None):
            obj.add_another_guidance_body = InterpolationStatement(obj.add_another_guidance_body)

    @factory.post_generation
    def _references(obj: "Group", create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not create:
            return

        _validate_and_sync_component_references(
            obj,
            ExpressionContext.build_expression_context(collection=obj.form.collection, mode="interpolation"),
        )

        # Wipe the cache of questions on a form - because we're likely to be creating more forms/questions
        obj.clear_caches()
        obj.form.clear_caches()
        db.session.commit()


class _SubmissionEventFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = SubmissionEvent
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    event_type = SubmissionEventType.FORM_RUNNER_FORM_COMPLETED
    submission = factory.SubFactory(_SubmissionFactory)
    related_entity_id = factory.LazyAttribute(lambda o: o.submission.id)
    created_by = factory.SubFactory(_UserFactory)

    # set this in the past as relying on now() produces inconsistent results due to when the
    # data actually gets flushed to the DB
    created_at_utc = datetime.datetime(2025, 11, 1, 12, 0, 0)

    data = factory.LazyAttribute(lambda o: SubmissionEventHelper.event_from(o.event_type))


class _ExpressionFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Expression
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    question_id = factory.LazyAttribute(lambda o: o.question.id)
    question = factory.SubFactory(_QuestionFactory)
    context = factory.LazyFunction(dict)
    created_by = factory.SubFactory(_UserFactory)
    created_by_id = factory.LazyAttribute(lambda o: o.created_by.id)

    # todo: we could actually set this based on the question sub factory to make sure the default expression
    #       makes some kind of sense for the question type
    statement = factory.LazyFunction(_required)
    type_ = factory.LazyFunction(_required)

    @factory.post_generation
    def _fix_statements(obj: "Expression", create: bool, extracted: list[Any], **kwargs: Any) -> None:
        if not isinstance(obj.statement, EvaluationStatement | None):
            obj.statement = EvaluationStatement(obj.statement)


class _InvitationFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = Invitation
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    email = factory.Faker("email")
    name = None
    user_id = None
    user = None
    organisation_id = None
    organisation = None
    grant_id = None
    grant = None
    permissions = None
    expires_at_utc = factory.LazyFunction(lambda: datetime.datetime.now() + datetime.timedelta(days=7))
    claimed_at_utc = None
    created_by = factory.SubFactory(_UserFactory)
    created_by_id = factory.LazyAttribute(lambda o: o.created_by.id)

    class Params:
        has_organisation = factory.Trait(
            organisation_id=factory.LazyAttribute(lambda o: o.organisation.id),
            organisation=factory.SubFactory(_OrganisationFactory),
        )
        has_grant = factory.Trait(
            grant_id=factory.LazyAttribute(lambda o: o.grant.id),
            grant=factory.SubFactory(_GrantFactory),
        )
        is_claimed = factory.Trait(
            claimed_at_utc=factory.LazyFunction(lambda: datetime.datetime.now()),
            user=factory.SubFactory(_UserFactory),
            user_id=factory.LazyAttribute(lambda o: o.user.id if o.user else None),
        )

    @classmethod
    def _adjust_kwargs(cls, **kwargs: Any) -> Any:
        if kwargs["permissions"] is None:
            kwargs["permissions"] = []
        if RoleEnum.MEMBER not in kwargs["permissions"]:
            kwargs["permissions"].append(RoleEnum.MEMBER)
        return kwargs


class _AuditEventFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = AuditEvent
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    event_type = AuditEventType.PLATFORM_ADMIN_DB_EVENT
    user_id = factory.LazyAttribute(lambda o: o.user.id)
    user = factory.SubFactory(_UserFactory)
    data = factory.LazyAttribute(
        lambda o: DatabaseModelChange(
            user_id=o.user.id, model_class="Grant", model_id=uuid4(), action="create", changes={}
        ).model_dump(mode="json")
    )


class _ReleaseNoteFactory(SQLAlchemyModelFactory):
    class Meta:  # ty: ignore[incompatible-attribute-override]  # https://github.com/astral-sh/ty/issues/4711
        model = ReleaseNote
        sqlalchemy_session_factory = lambda: db.session  # noqa: E731
        sqlalchemy_session_persistence = "commit"

    id = factory.LazyFunction(uuid4)
    title = factory.Sequence(lambda n: f"Release note {n}")
    content = factory.Faker("text", max_nb_chars=200)
    release_date = factory.LazyFunction(datetime.date.today)
    is_published = False
