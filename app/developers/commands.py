import csv
import hashlib
import json
import logging
import uuid
from collections import defaultdict
from difflib import SequenceMatcher
from io import BytesIO, StringIO
from itertools import groupby
from pathlib import Path
from typing import Any, TextIO, TypedDict, cast
from uuid import UUID

import click
from flask import current_app
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import NoResultFound
from werkzeug.datastructures import FileStorage, MultiDict

from app.common.collections.forms import build_question_form
from app.common.data.interfaces.collections import (
    _validate_and_sync_component_references,
    create_submission,
    get_collection,
    get_submissions_by_grant_recipient_collection,
)
from app.common.data.interfaces.grant_recipients import (
    create_grant_recipients,
    get_grant_recipient,
    get_grant_recipients,
)
from app.common.data.interfaces.grants import get_all_grants
from app.common.data.interfaces.organisations import get_organisations
from app.common.data.interfaces.temporary import delete_grant
from app.common.data.interfaces.user import (
    get_or_create_system_user,
    get_unused_test_grant_recipient_roles,
    get_user_by_email,
    remove_permissions_from_user,
)
from app.common.data.models import (
    Collection,
    Component,
    ComponentReference,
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
    Submission,
    SubmissionEvent,
)
from app.common.data.models_user import User, UserRole
from app.common.data.types import (
    ComponentType,
    DataSourceFileMetadata,
    DataSourceSchema,
    DataSourceType,
    GrantRecipientModeEnum,
    OrganisationModeEnum,
    QuestionDataOptions,
    QuestionPresentationOptions,
    SubmissionModeEnum,
)
from app.common.exceptions import SubmissionAnswerConflict
from app.common.expressions import ExpressionContext
from app.common.helpers.collections import SubmissionHelper
from app.common.utils import slugify, to_dict
from app.developers import developers_blueprint
from app.extensions import db, notification_service, s3_service
from app.services.notify import NotificationError

logger = logging.getLogger(__name__)

export_path = Path.cwd() / "app" / "developers" / "data" / "grants.json"

# The export process anonymises user data, but if any users need to be consistent
# across environments (eg SSO test users), their emails can be added here and they will not be anonymised.
USERS_NOT_TO_ANONYMISE = ["fsd-post-award@levellingup.gov.uk", "john.cheese@communities.gov.uk"]


class GrantExport(TypedDict):
    grant: dict[str, Any]
    grant_recipients: list[Any]
    collections: list[Any]
    forms: list[Any]
    # intentionally leaving this as questions for now to avoid
    # transitioning to a new schema, we can change this to components for
    # clarity when everything is settled if we need to
    questions: list[Any]
    expressions: list[Any]
    data_sources: list[Any]
    data_source_items: list[Any]
    data_source_organisation_items: list[Any]
    component_references: list[Any]


class ExportData(TypedDict):
    grants: list[GrantExport]
    users: list[Any]
    user_roles: list[Any]
    organisations: list[Any]


def _sort_export_data_in_place(export_data: ExportData) -> None:
    export_data["users"].sort(key=lambda u: u["email"])
    export_data["user_roles"].sort(
        key=lambda ur: (
            str(ur["user_id"]),
            str(ur.get("organisation_id", "")),
            str(ur.get("grant_id", "")),
            ur["permissions"],
        )
    )

    # Grant-managing orgs first, then by name
    export_data["organisations"].sort(key=lambda o: (not o["can_manage_grants"], o["name"]))
    export_data["grants"].sort(key=lambda gd: (gd["grant"]["name"], gd["grant"]["id"]))

    for grants_data in export_data["grants"]:
        for k, v in grants_data.items():
            if k == "grant":
                continue

            v.sort(key=lambda u: u["id"])  # ty: ignore[missing-attribute]


def __replace_id(export_data: ExportData, old_id: str, new_id: str) -> ExportData:
    export_json = current_app.json.dumps(export_data, sort_keys=True)
    export_json = export_json.replace(old_id, new_id)
    return cast(ExportData, current_app.json.loads(export_json))


def _handle_org_ids_for_export(export_data: ExportData) -> ExportData:
    """When exporting organisations, the MHCLG org doesn't have a stable internal ID, so let's switch it to a stable
    representation.
    """
    for organisation in export_data["organisations"]:
        if organisation["can_manage_grants"] is True:
            export_data = __replace_id(export_data, str(organisation["id"]), f"<UUID:{organisation['external_id']}>")

    return export_data


def _import_organisations_and_handle_org_ids(export_data: ExportData) -> ExportData:
    """Try to map organisations in the export to any organisations that exist in the database already.

    This lets the import work without having to start with an empty database each time.

    We do the inverse mapping from above to convert MHCLG's stable org identifier back to a PK ID where needed.
    """
    for organisation_data in export_data["organisations"]:
        matched_org: Organisation | None = db.session.scalar(
            select(Organisation).where(
                (Organisation.name == organisation_data["name"])
                if organisation_data["can_manage_grants"]
                else or_(
                    Organisation.id == organisation_data["id"],
                    Organisation.name == organisation_data["name"],
                )
            )
        )
        if matched_org:
            export_data = __replace_id(export_data, organisation_data["id"], str(matched_org.id))
        else:
            matched_org = Organisation(**organisation_data)
            db.session.add(matched_org)
            db.session.flush()

        export_data = __replace_id(export_data, f"<UUID:{organisation_data['external_id']}>", str(matched_org.id))

    return export_data


@developers_blueprint.cli.command("export-grants", help="Export configured grants to consistently seed environments")
@click.argument("grant_ids", nargs=-1, type=click.UUID)
@click.option("--output", type=click.Choice(["file", "stdout", "email"]), default="file")
@click.option("--email", "email_address", help="Email address to send the export to. Required when --output=email.")
@click.option(
    "--exclude-users/--no-exclude-users",
    default=None,
    help="Replace all user associations when exporting with a single placeholder user. Forced on for production.",
)
def export_grants(  # noqa: C901
    grant_ids: list[uuid.UUID], output: str, email_address: str | None, exclude_users: bool | None
) -> None:
    from faker import Faker

    if current_app.config["IS_PRODUCTION"]:
        if exclude_users is False:
            logger.warning("--no-exclude-users is ignored in production; user data will be stripped.")
        exclude_users = True
    else:
        exclude_users = bool(exclude_users)

    if output == "email" and not email_address:
        raise click.ClickException("--email is required when --output=email")

    if len(grant_ids) == 0:
        if not export_path.exists():
            raise click.ClickException(
                f"Could not find the exported data at {export_path}. "
                f"Make sure you're running this command from the root of the repository."
            )
        with open(export_path) as infile:
            previous_export_data = json.load(infile)
        grant_ids = [uuid.UUID(grant_data["grant"]["id"]) for grant_data in previous_export_data["grants"]]
        logger.info(
            "No grant IDs provided. Refreshing export data for previously exported grants: %(grant_ids)s",
            {"grant_ids": ",".join(str(g) for g in grant_ids)},
        )

    all_grants = get_all_grants()
    grants = [grant for grant in all_grants if grant.id in grant_ids]
    missing_grants = [str(grant_id) for grant_id in grant_ids if grant_id not in [grant.id for grant in grants]]
    if missing_grants:
        logger.warning("Could not find the following grant(s): %(grant_ids)s", {"grant_ids": ",".join(missing_grants)})
        exit(1)

    export_data: ExportData = {
        "grants": [],
        "users": [],
        "user_roles": [],
        "organisations": [],
    }

    for org in db.session.query(Organisation).where(Organisation.can_manage_grants.is_(True)).all():
        export_data["organisations"].append(to_dict(org))

    users = set()
    for grant in grants:
        # Don't persist `grant.organisation_id`, as the UUID for MHCLG is not static
        grant_export: GrantExport = {
            "grant": to_dict(grant, exclude=["organisation_id"]),
            "grant_recipients": [],
            "collections": [],
            "forms": [],
            "questions": [],
            "expressions": [],
            "data_sources": [],
            "data_source_items": [],
            "data_source_organisation_items": [],
            "component_references": [],
        }

        export_data["grants"].append(grant_export)

        for collection in grant.collections:
            grant_export["collections"].append(to_dict(collection))
            users.add(collection.created_by)

            for form in collection.forms:
                grant_export["forms"].append(to_dict(form))

                for component in form.components:
                    add_all_components_flat(component, users, grant_export)

            for ds in collection.data_sources:
                # CUSTOM data sources won't ever be tied explicitly to a collection, but if something rogue happens then
                # this avoids duplicate data sources being exported
                if ds.type == DataSourceType.CUSTOM:
                    continue
                grant_export["data_sources"].append(to_dict(ds))
                if ds.created_by:
                    users.add(ds.created_by)
                if ds.updated_by:
                    users.add(ds.updated_by)
                for org_item in ds.organisation_items:
                    org_item_dict = to_dict(org_item)
                    # _data is the DB model attribute but underscored attributes are skipped by to_dict so
                    # explicitly set it here - persisting the underscored name means no need for explicit handling
                    # when seeding the grants
                    org_item_dict["_data"] = org_item._data
                    grant_export["data_source_organisation_items"].append(org_item_dict)

        for gr in grant.grant_recipients:
            if gr.organisation_id not in [o["id"] for o in export_data["organisations"]]:
                export_data["organisations"].append(to_dict(gr.organisation))

            grant_export["grant_recipients"].append(to_dict(gr))

            for user in gr.users:
                users.add(user)

        for user in grant.grant_team_users:
            users.add(user)

    if exclude_users:
        placeholder_user = User(
            id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            email="placeholder@communities.test.gov.localhost",
            name="Placeholder User",
        )

        for user in users:
            export_data = __replace_id(export_data, str(user.id), str(placeholder_user.id))

        export_data["users"] = [to_dict(placeholder_user)]
        export_data["user_roles"] = []

    else:
        org_ids = {org["id"] for org in export_data["organisations"]}
        for user in users:
            if user.id in [u["id"] for u in export_data["users"]]:
                continue

            user_data = to_dict(user)

            # Anonymise the user, but in a consistent way.
            if user.email not in USERS_NOT_TO_ANONYMISE:
                faker = Faker()
                faker.seed_instance(int(hashlib.md5(str(user_data["id"]).encode()).hexdigest(), 16))
                first_name = faker.first_name()
                last_name = faker.last_name()
                user_data["email"] = f"{first_name.lower()}.{last_name.lower()}@test.communities.gov.uk"
                user_data["name"] = f"{first_name} {last_name}"

            export_data["users"].append(user_data)

            for role in user.roles:
                if (role.organisation_id and role.organisation_id not in org_ids) or (
                    role.grant_id and role.grant_id not in grant_ids
                ):
                    continue

                export_data["user_roles"].append(to_dict(role))

    # Replace unstable IDs (eg the grant-managing org's, which changes each time an environment is seeded) before
    # sorting, so that the export ordering doesn't depend on per-environment UUIDs.
    export_data = _handle_org_ids_for_export(export_data)
    _sort_export_data_in_place(export_data)

    export_json = current_app.json.dumps(export_data, indent=2, sort_keys=True)
    match output:
        case "file":
            with open(export_path, "w") as outfile:
                outfile.write(export_json + "\n")

            logger.info("Written %(count)s grants to %(path)s", {"count": len(grants), "path": str(export_path)})

        case "stdout":
            logger.info("Writing %(count)s grants to stdout", {"count": len(grants)})
            click.echo("\n\n\n")
            click.echo(export_json)
            click.echo("\n\n\n")
            logger.info("Written %(count)s grants to stdout", {"count": len(grants)})

        case "email":
            assert email_address is not None
            try:
                notification_service.send_grant_export(
                    email_address,
                    export_json=export_json,
                    filename="grants.json",
                )
            except (ValueError, NotificationError) as e:
                raise click.ClickException(f"Failed to send grant export: {e}") from e

            logger.info("Emailed %(count)s grants to the given email address", {"count": len(grants)})


@developers_blueprint.cli.command("seed-grants", help="Load exported grants into the database")
@click.option(
    "--file",
    "file",
    type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
    default=export_path,
    show_default=True,
    help="Path to the exported grants JSON file to load.",
)
@click.option(
    "--s3-key",
    "s3_key",
    help="S3 object key (excluding s3:// protocol and bucket name) to load the exported grants JSON from.",
)
def seed_grants(file: Path, s3_key: str | None = None) -> None:  # noqa: C901
    if current_app.config["IS_PRODUCTION"]:
        raise click.ClickException("seed-grants must not be run in production; it deletes and recreates grants.")

    if s3_key:
        raw_export_json = s3_service.download_file(s3_key).decode("utf-8")
    else:
        with open(file) as infile:
            raw_export_json = infile.read()

    export_data: ExportData = json.loads(raw_export_json)

    for user in export_data["users"]:
        user = User(**user)
        db.session.merge(user)
    db.session.flush()

    export_data = _import_organisations_and_handle_org_ids(export_data)

    # Lookup MHCLG (the only 'grant managing' org) in the DB and re-associate all grants to it; we don't freeze
    # its org UUID so it will change every time.
    grant_owning_org = db.session.query(Organisation).filter_by(can_manage_grants=True).one()
    db.session.flush()

    for grant_data in export_data["grants"]:
        # Collection.submission_name_question points at components, which don't exist until later - so we have to do
        # a bit of a dance to clear this out and then write it back after the components are created.
        collection_submission_name_question_ids = {}

        grant_data["grant"]["id"] = uuid.UUID(grant_data["grant"]["id"])

        try:
            relevant_submissions = (
                select(Submission.id)
                .join(Submission.collection)
                .where(Collection.grant_id == grant_data["grant"]["id"])
            )

            db.session.execute(delete(SubmissionEvent).where(SubmissionEvent.submission_id.in_(relevant_submissions)))
            db.session.execute(delete(Submission).where(Submission.id.in_(relevant_submissions)))
            db.session.execute(delete(GrantRecipient).where(GrantRecipient.grant_id == grant_data["grant"]["id"]))
            delete_grant(grant_data["grant"]["id"])
            db.session.flush()
        except NoResultFound:
            pass

        grant = Grant(**grant_data["grant"], organisation=grant_owning_org)
        db.session.add(grant)

        for grant_recipient in grant_data["grant_recipients"]:
            grant_recipient["id"] = uuid.UUID(grant_recipient["id"])
            grant_recipient["organisation_id"] = uuid.UUID(grant_recipient["organisation_id"])
            grant_recipient["grant_id"] = uuid.UUID(grant_recipient["grant_id"])
            db.session.add(GrantRecipient(**grant_recipient))

        db.session.flush()

        for collection in grant_data["collections"]:
            collection["id"] = uuid.UUID(collection["id"])
            collection = Collection(**collection)
            if collection.submission_name_question_id is not None:
                collection_submission_name_question_ids[collection] = collection.submission_name_question_id
                collection.submission_name_question_id = None
            db.session.add(collection)

        db.session.flush()

        for form in grant_data["forms"]:
            form["id"] = uuid.UUID(form["id"])
            form = Form(**form)
            db.session.add(form)

        db.session.flush()

        for data_source in grant_data["data_sources"]:
            data_source["id"] = uuid.UUID(data_source["id"])
            if data_source.get("schema") is not None:
                data_source["schema"] = DataSourceSchema.model_validate(data_source["schema"])
            if data_source.get("file_metadata") is not None:
                data_source["file_metadata"] = DataSourceFileMetadata.model_validate(data_source["file_metadata"])
            data_source = DataSource(**data_source)
            db.session.add(data_source)

        for data_source_item in grant_data["data_source_items"]:
            data_source_item["id"] = uuid.UUID(data_source_item["id"])
            data_source_item = DataSourceItem(**data_source_item)
            db.session.add(data_source_item)

        for organisation_item in grant_data["data_source_organisation_items"]:
            organisation_item["id"] = uuid.UUID(organisation_item["id"])
            organisation_item["data_source_id"] = uuid.UUID(organisation_item["data_source_id"])
            organisation_item = DataSourceOrganisationItem(**organisation_item)
            db.session.add(organisation_item)

        db.session.flush()

        for component in grant_data["questions"]:
            component["id"] = uuid.UUID(component["id"])
            if "presentation_options" in component:
                component["presentation_options"] = QuestionPresentationOptions(**component["presentation_options"])

            if "data_options" in component:
                component["data_options"] = QuestionDataOptions(**component["data_options"])
            match component["type"]:
                case ComponentType.QUESTION:
                    component = Question(**component)
                case ComponentType.GROUP:
                    component = Group(**component)
                case _:
                    raise Exception(f"Seed command does not know the type {component.type}")
            db.session.add(component)

        for expression in grant_data["expressions"]:
            expression["id"] = uuid.UUID(expression["id"])
            expression = Expression(**expression)
            db.session.add(expression)

        for component_reference in grant_data["component_references"]:
            component_reference["id"] = uuid.UUID(component_reference["id"])
            component_reference = ComponentReference(**component_reference)
            db.session.add(component_reference)

        for collection, submission_name_question_id in collection_submission_name_question_ids.items():
            collection.submission_name_question_id = submission_name_question_id
        db.session.flush()

    for role in export_data["user_roles"]:
        role["id"] = uuid.UUID(role["id"])
        db_role = db.session.scalar(
            select(UserRole).where(
                UserRole.user_id == role.get("user_id"),
                UserRole.organisation_id == role.get("organisation_id"),
                UserRole.grant_id == role.get("grant_id"),
            )
        )
        if db_role:
            db_role.permissions = role["permissions"]
        else:
            role_data = {**role, "permissions": role["permissions"]}
            db_role = UserRole(**role_data)
            db.session.add(db_role)

        db.session.flush()
        db.session.refresh(db_role)

    db.session.commit()
    logger.info("Loaded/synced %(count)s grant(s) into the database.", {"count": len(export_data["grants"])})


@developers_blueprint.cli.command(
    "seed-grants-many-submissions", help="Load grants with 100 random submissions into the database"
)
def seed_grants_many_submissions() -> None:
    """
    This uses the test factories to seed 100 submissions for each of two test grants - one with conditional questions,
    and one without. This is useful for testing the performance of the application with a large number of submissions.

    Note: It may fail due to conflicts on the user email in the database, as faker seems to have a fixed set of
    possible emails and the more there are, the more likely we are to hit a conflict. If this happens, you can clear
    down your local database and run this command again to create the grants.
    """
    from tests.models import _CollectionFactory, _GrantFactory

    grant_names = [
        "Test Grant with 100 submissions - non-conditional questions",
        "Test Grant with 100 submissions - conditional questions",
    ]
    for name in grant_names:
        try:
            grant = db.session.query(Grant).filter(Grant.name == name).one()
            delete_grant(grant.id)
            db.session.commit()
        except NoResultFound:
            pass

    grant = _GrantFactory.create(name="Test Grant with 100 submissions - non-conditional questions")
    _CollectionFactory.create(
        grant=grant,
        name="Test Collection with 100 submissions",
        create_completed_submissions_each_question_type__test=100,
    )
    grant = _GrantFactory.create(name="Test Grant with 100 submissions - conditional questions")
    _CollectionFactory.create(
        grant=grant,
        name="Test Collection with 100 submissions",
        create_completed_submissions_conditional_question_random__test=100,
    )


def add_all_components_flat(component: Component, users: set[User], grant_export: GrantExport) -> None:
    grant_export["questions"].append(to_dict(component))

    for expression in component.expressions:
        grant_export["expressions"].append(to_dict(expression))
        users.add(expression.created_by)

    if component.data_source:
        grant_export["data_sources"].append(to_dict(component.data_source))

        for data_source_item in component.data_source.items:
            grant_export["data_source_items"].append(to_dict(data_source_item))

    for component_reference in component.owned_component_references:
        grant_export["component_references"].append(to_dict(component_reference))

    if component.is_group:
        for sub_component in component.components:
            add_all_components_flat(sub_component, users, grant_export)


def _get_component_reference_keys(component_ids: list[UUID]) -> set[tuple[Any, ...]]:
    rows = db.session.execute(
        select(
            ComponentReference.component_id,
            ComponentReference.expression_id,
            ComponentReference.depends_on_component_id,
            ComponentReference.depends_on_data_source_item_id,
            ComponentReference.depends_on_data_source_id,
            ComponentReference.depends_on_column_name,
        ).where(ComponentReference.component_id.in_(component_ids))
    ).all()
    return {tuple(row) for row in rows}


def _describe_component_reference_key(key: tuple[Any, ...], component_names: dict[UUID, str]) -> str:
    component_id, expression_id, depends_on_component_id, _, depends_on_data_source_id, depends_on_column_name = key

    if depends_on_component_id:
        target = f"'{component_names.get(depends_on_component_id, depends_on_component_id)}'"
    else:
        target = f"data source {depends_on_data_source_id} column '{depends_on_column_name}'"

    via = ""
    if expression_id:
        expression = db.session.get(Expression, expression_id)
        via = f" (via {expression.type_.value.lower()})" if expression else " (via unknown expression)"

    return f"'{component_names.get(component_id, component_id)}' depends on {target}{via}"


@developers_blueprint.cli.command(
    "sync-component-references", help="Scan all components and expressions and denormalise their references into the DB"
)
@click.option("--commit", is_flag=True, help="Actually commit changes proposed by this command; defaults to a dry run")
def sync_component_references(commit: bool) -> None:
    if not commit:
        logger.info("Dry run:")

    logger.info("Syncing component references, one collection at a time.")

    total_refs_before = db.session.query(ComponentReference).count()
    logger.info("There are %(count)s component references in the database.", {"count": total_refs_before})

    total_added, total_deleted = 0, 0
    collection_ids = db.session.query(Collection.id).all()
    for collection_id in collection_ids:
        collection = db.session.get(Collection, collection_id)
        if not collection:
            logger.warning("Collection %(collection_id)s does not exist.", {"collection_id": collection_id[0]})
            continue

        components = db.session.scalars(
            select(Component).join(Component.form).where(Form.collection_id == collection.id)
        ).all()
        if not components:
            continue

        component_ids = [component.id for component in components]
        component_names = {component.id: str(component.name) for component in components}
        refs_before = _get_component_reference_keys(component_ids)

        expression_context = ExpressionContext.build_expression_context(collection=collection, mode="interpolation")
        for component in components:
            _validate_and_sync_component_references(component, expression_context)
        db.session.flush()

        refs_after = _get_component_reference_keys(component_ids)
        added = sorted(refs_after - refs_before, key=str)
        deleted = sorted(refs_before - refs_after, key=str)

        if added or deleted:
            logger.info(
                "%(grant_name)s / %(collection_name)s:",
                {"grant_name": collection.grant.name, "collection_name": collection.name},
            )
            for key in added:
                logger.info(" + %(reference)s", {"reference": _describe_component_reference_key(key, component_names)})
            for key in deleted:
                logger.info(" - %(reference)s", {"reference": _describe_component_reference_key(key, component_names)})

        total_added += len(added)
        total_deleted += len(deleted)

        if commit:
            db.session.commit()
        else:
            db.session.rollback()

    if commit:
        total_refs_after = db.session.query(ComponentReference).count()
        logger.info(
            "Done. Added %(added)s and deleted %(deleted)s component references (%(before)s -> %(after)s in total).",
            {"added": total_added, "deleted": total_deleted, "before": total_refs_before, "after": total_refs_after},
        )
    else:
        logger.info(
            "Dry run complete. Would add %(added)s and delete %(deleted)s component references "
            "(%(before)s -> %(after)s in total).",
            {
                "added": total_added,
                "deleted": total_deleted,
                "before": total_refs_before,
                "after": total_refs_before + total_added - total_deleted,
            },
        )


# TODO: remove me after this has been executed in all envs as part of https://github.com/communitiesuk/funding-service/pull/1344
@developers_blueprint.cli.command(
    "create-test-organisations", help="Create test organisations based on all live organisations"
)
@click.option("--commit", is_flag=True, help="Actually commit changes proposed by this command; defaults to a dry run")
def create_test_organisation_from_live(commit: bool) -> None:
    if not commit:
        logger.info("Dry run:")

    logger.info("Creating test organisations based on all live organisations.")

    live_organisations = (
        db.session.query(Organisation)
        .where(Organisation.mode == OrganisationModeEnum.LIVE, Organisation.can_manage_grants.is_(False))
        .all()
    )

    created = 0
    for organisation in live_organisations:
        if get_organisations(mode=OrganisationModeEnum.TEST, with_external_ids=[organisation.external_id]):
            continue

        created += 1
        db.session.add(
            Organisation(
                external_id=organisation.external_id,
                name=Organisation.make_test_name(organisation.name),
                status=organisation.status,
                type=organisation.type,
                active_date=organisation.active_date,
                retirement_date=organisation.retirement_date,
                can_manage_grants=organisation.can_manage_grants,
                mode=OrganisationModeEnum.TEST,
            )
        )
        logger.info(" -> Created test organisation for %(organisation_name)s", {"organisation_name": organisation.name})

    if commit:
        db.session.commit()
        logger.info("Done. Created %(created)s test organisations.", {"created": created})
    else:
        logger.info("Dry run complete. Would create %(created)s test organisations.", {"created": created})


@developers_blueprint.cli.command(
    "sync-test-grant-recipients", help="Create test grant recipients for all live grant recipients"
)
@click.option("--commit", is_flag=True, help="Actually commit changes proposed by this command; defaults to a dry run")
def sync_test_grant_recipients(commit: bool) -> None:
    if not commit:
        logger.info("Dry run:")

    logger.info("Syncing test grant recipients for all live grant recipients.")

    grants = get_all_grants()
    created = 0
    for grant in grants:
        logger.info("Processing %(grant_name)s (%(grant_id)s)", {"grant_name": grant.name, "grant_id": grant.id})

        live_grant_recipients = get_grant_recipients(grant, mode=GrantRecipientModeEnum.LIVE, include_applicants=True)

        for live_grant_recipient in live_grant_recipients:
            matching_test_organisation = live_grant_recipient.organisation.matching_test_organisation
            if not matching_test_organisation:
                logger.warning(
                    "No test organisation found for live organisation %(organisation_name)s",
                    {"organisation_name": live_grant_recipient.organisation.name},
                )
                continue

            try:
                get_grant_recipient(live_grant_recipient.grant_id, matching_test_organisation.id)

                # The test grant recipient already exists; continue
                logger.info(
                    " -> Test grant recipient already exists for %(organisation_name)s",
                    {"organisation_name": live_grant_recipient.organisation.name},
                )
                continue
            except NoResultFound:
                # We need to create it
                created += 1
                pass

            create_grant_recipients(
                grant,
                [matching_test_organisation.id],
                status=live_grant_recipient.status,
                mode=GrantRecipientModeEnum.TEST,
            )

            logger.info(
                " -> Created test grant recipient for live organisation %(organisation_name)s",
                {"organisation_name": live_grant_recipient.organisation.name},
            )

    if commit:
        db.session.commit()
        logger.info("Done. Created %(created)s test grant recipients.", {"created": created})
    else:
        logger.info("Dry run complete. Would create %(created)s test grant recipients.", {"created": created})


@developers_blueprint.cli.command(
    "create-multi-submissions",
    help="Force creation of multiple submissions for grant recipients",
)
@click.option(
    "--collection_id",
    type=UUID,
    required=True,
    help="The collection to create submissions for",
)
@click.option(
    "--mode",
    type=click.Choice(GrantRecipientModeEnum, case_sensitive=False),
    required=True,
    help="Whether to create submissions for LIVE or TEST grant recipients",
)
@click.option(
    "--file",
    type=click.File("r"),
    required=True,
    help="Filepath to the CSV to ingest",
)
@click.option(
    "--service_user_email_address",
    required=True,
    help="Email address of service user to use for creating submissions",
)
@click.option("--commit", help="Commit changes to the database", is_flag=True)
def create_multi_submissions(  # noqa: C901
    collection_id: UUID, mode: GrantRecipientModeEnum, file: TextIO, service_user_email_address: str, commit: bool
) -> None:
    """Create submissions for a specific collection and set of grant recipients

    Takes a CSV mapping external organisation IDs to submissions that need to exist.

    Existing submissions with the same name will be skipped.
    """
    if not commit:
        logger.info("Dry run:")

    # Read and group CSV rows by organisation_external_id
    rows_by_org: dict[str, list[str]] = defaultdict(list)
    for row in csv.DictReader(file):
        rows_by_org[row["organisation_external_id"]].append(row["submission_name"])

    # Load collection with full schema
    collection = get_collection(collection_id, with_full_schema=True)
    if not collection.allow_multiple_submissions:
        logger.warning(
            "Collection %(collection_name)s does not allow multiple submissions.", {"collection_name": collection.name}
        )
        return

    question = collection.submission_name_question
    if not question:
        logger.warning("Collection does not have a submission name question configured.")
        return

    # Get grant recipients for this collection's grant
    grant_recipients = get_grant_recipients(
        collection.grant, mode=mode, with_organisations=True, include_applicants=True
    )
    gr_by_org_ext_id = {gr.organisation.external_id: gr for gr in grant_recipients}

    # Validate CSV against grant recipients
    csv_org_ids = set(rows_by_org.keys())
    gr_org_ids = set(gr_by_org_ext_id.keys())

    missing_from_csv = gr_org_ids - csv_org_ids
    if missing_from_csv:
        logger.warning(
            "%(count)s grant recipient(s) not in CSV: %(organisation_external_ids)s",
            {"count": len(missing_from_csv), "organisation_external_ids": ", ".join(sorted(missing_from_csv))},
        )

    extra_in_csv = csv_org_ids - gr_org_ids
    if extra_in_csv:
        logger.warning(
            "%(count)s CSV org(s) not matching any grant recipient: %(organisation_external_ids)s",
            {"count": len(extra_in_csv), "organisation_external_ids": ", ".join(sorted(extra_in_csv))},
        )

    orgs_to_process = csv_org_ids & gr_org_ids

    # Build shared resources
    evaluation_context = ExpressionContext.build_expression_context(collection, mode="evaluation")
    interpolation_context = ExpressionContext.build_expression_context(collection, mode="interpolation")
    user = get_user_by_email(service_user_email_address)
    if not user:
        logger.warning("Could not find a user with the given email address")
        return

    submission_mode = SubmissionModeEnum.from_similar(mode)
    form_cls = build_question_form([question], evaluation_context, interpolation_context)

    created = 0
    skipped = 0
    for org_ext_id in sorted(orgs_to_process):
        grant_recipient = gr_by_org_ext_id[org_ext_id]
        logger.info(
            "Processing %(organisation_name)s (%(organisation_external_id)s)",
            {"organisation_name": grant_recipient.organisation.name, "organisation_external_id": org_ext_id},
        )

        for raw_answer in rows_by_org[org_ext_id]:
            # Convert to data source item key format for questions that read from a data source.
            if collection.submission_name_question and collection.submission_name_question.data_source:
                answer = slugify(raw_answer)
            else:
                answer = raw_answer

            savepoint = db.session.begin_nested()
            try:
                # NOTE: `create_submission` emits metrics even in dry-run/no-commit mode. Need to let data analysts
                #       know about this discrepancy each time we run. Ideally we'd be able to delay metric emission
                #       until the `db.commit` succeeds (for most metrics).

                submission = create_submission(
                    collection=collection, created_by=user, mode=submission_mode, grant_recipient=grant_recipient
                )
                form = form_cls(formdata=MultiDict({question.safe_qid: answer}), meta={"csrf": False})
                SubmissionHelper(submission).submit_answer_for_question(question.id, form, user)
                created += 1
                logger.info("  -> Created submission '%(answer)s'", {"answer": answer})
            except SubmissionAnswerConflict:
                savepoint.rollback()
                skipped += 1
                logger.info("  -> Skipping '%(answer)s' (already exists)", {"answer": answer})

            # Whether or not we created a submission, we may need to 'backfill' section completeness.
            # If the submission name question is the only question in its section, mark it as complete.
            if question.form.cached_questions == [question]:
                helpers = [
                    SubmissionHelper(s)
                    for s in get_submissions_by_grant_recipient_collection(grant_recipient, collection.id)
                ]
                helper = next(h for h in helpers if slugify(h.submission_name) == slugify(raw_answer))
                helper.toggle_form_completed(question.form, user, is_complete=True)

    if commit:
        db.session.commit()
        logger.info(
            "Done. Created %(created)s submissions, skipped %(skipped)s.", {"created": created, "skipped": skipped}
        )
    else:
        logger.info(
            "Dry run complete. Would create %(created)s submissions, would skip %(skipped)s.",
            {"created": created, "skipped": skipped},
        )


def _render_char_diff(stored: str, generated: str) -> tuple[str, str]:
    matcher = SequenceMatcher(a=stored, b=generated, autojunk=False)
    stored_out: list[str] = []
    generated_out: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            stored_out.append(stored[i1:i2])
            generated_out.append(generated[j1:j2])
            continue
        if i1 != i2:
            stored_out.append(click.style(stored[i1:i2], fg="red", bold=True))
        if j1 != j2:
            generated_out.append(click.style(generated[j1:j2], fg="green", bold=True))
    return "".join(stored_out), "".join(generated_out)


@developers_blueprint.cli.command(
    "check-managed-statements",
    help="Diff each managed expression's stored statement against one regenerated from its ManagedExpression.",
)
@click.option("--output", type=click.Choice(["stdout", "s3"]), default="stdout")
@click.option("--s3-key", help="S3 object key to upload the report to. Required when --output=s3.")
@click.option(
    "--force-colour",
    is_flag=True,
    default=False,
    help="Force ANSI colour codes in output even when stdout is not a TTY (e.g. ECS/CloudWatch, S3).",
)
@click.pass_context
def check_managed_statements(ctx: click.Context, output: str, s3_key: str | None, force_colour: bool) -> None:
    if force_colour:
        ctx.color = True

    if output == "s3" and not s3_key:
        raise click.ClickException("--s3-key is required when --output=s3")

    buf: StringIO | None = StringIO() if output == "s3" else None

    def emit(line: str = "") -> None:
        click.echo(line)
        if buf is not None:
            click.echo(line, file=buf)

    expressions = (
        db.session.query(Expression)
        .where(Expression.managed_name.isnot(None))
        .order_by(Expression.managed_name, Expression.id)
        .all()
    )

    mismatches = 0
    errors = 0
    for expression in expressions:
        assert expression.managed_name is not None
        header = f"expression {expression.id} ({expression.managed_name.value}) on component {expression.question_id}"

        try:
            generated = expression.managed.statement
        except Exception as exc:
            errors += 1
            emit(f"{header}:")
            emit(f"  stored:    {expression.statement}")
            emit(f"  {click.style('could not regenerate: ' + type(exc).__name__ + ': ' + str(exc), fg='yellow')}")
            emit()
            continue

        stored = expression.statement
        if stored == generated:
            continue

        mismatches += 1
        stored_coloured, generated_coloured = _render_char_diff(stored, generated)
        emit(f"{header}:")
        emit(f"  - {stored_coloured}")
        emit(f"  + {generated_coloured}")
        emit()

    emit(
        f"Checked {len(expressions)} managed expressions; {mismatches} mismatch(es), {errors} reconstruction error(s)."
    )

    if buf is not None:
        assert s3_key is not None
        file_storage = FileStorage(
            stream=BytesIO(buf.getvalue().encode("utf-8")),
            filename=s3_key,
            content_type="text/plain; charset=utf-8",
        )
        s3_service.upload_file(file_storage, key=s3_key)
        bucket = current_app.config["AWS_S3_BUCKET_NAME"]
        logger.info("Report uploaded to s3://%(bucket)s/%(key)s", {"bucket": bucket, "key": s3_key})

    if mismatches or errors:
        raise click.exceptions.Exit(1)


@developers_blueprint.cli.command(
    "refresh-status-for-multi-submissions",
    help="Refresh submission statuses for multi-submission collections",
)
@click.option("--commit", is_flag=True, help="Actually commit changes proposed by this command; defaults to a dry run")
def refresh_status_for_multi_submissions(commit: bool) -> None:
    submission_ids = db.session.scalars(
        select(Submission.id).join(Collection).filter(Collection.allow_multiple_submissions.is_(True))
    ).all()
    updated = 0

    logger.info("Found %(count)s multi-submissions", {"count": len(submission_ids)})

    for submission_id in submission_ids:
        helper = SubmissionHelper.load(submission_id)
        submission = helper.submission

        last_updated_at = submission.updated_at_utc
        from_status = helper.status

        # Manually assign updated_at_utc to prevent it being automatically updated
        db.session.execute(
            update(Submission)
            .where(Submission.id == submission_id)
            .values(updated_at_utc=last_updated_at, status=helper._calculate_submission_status())
        )

        db.session.flush()
        db.session.refresh(submission)

        if submission.updated_at_utc != last_updated_at:
            logger.warning(
                "Failed to preserve updated_at_utc on submission %(submission_id)s "
                "(was %(was)s, now is %(now)s; aborting)",
                {"submission_id": submission_id, "was": last_updated_at, "now": submission.updated_at_utc},
            )
            db.session.rollback()
            raise click.exceptions.Exit(1)

        if commit:
            logger.info(
                "Updated submission %(submission_id)s from status %(from_status)s to %(to_status)s",
                {"submission_id": submission.id, "from_status": from_status, "to_status": submission.status},
            )
            db.session.commit()
        else:
            logger.info(
                "Would update submission %(submission_id)s from status %(from_status)s to %(to_status)s",
                {"submission_id": submission.id, "from_status": from_status, "to_status": submission.status},
            )
            db.session.rollback()

        updated += 1

    if commit:
        logger.info("Updated %(updated)s submissions with saved statuses", {"updated": updated})
    else:
        logger.info("Would update %(updated)s submissions with saved statuses", {"updated": updated})


# TODO: remove me after this has been executed in all envs as part of FSPT-1533
@developers_blueprint.cli.command(
    "remove-unused-test-roles",
    help="Remove test grant recipient org roles from users who have never tested as that grant recipient",
)
@click.option("--commit", is_flag=True, help="Commit changes proposed by this command. Defaults to a dry run.")
@click.option("--show-roles", is_flag=True, help="Log each role being removed, as well as the totals for each grant.")
def remove_unused_test_roles(commit: bool, show_roles: bool) -> None:
    """
    Grant policy team users used to be given roles on every test grant recipient automatically. They now choose which
    ones to test as, so this will clean up the automatically granted roles that were never used.

    See `get_unused_test_grant_recipient_roles` for which roles are removed.
    """
    if not commit:
        logger.info("Dry run:")

    roles_to_remove = get_unused_test_grant_recipient_roles()

    for grant, roles in groupby(roles_to_remove, key=lambda user_role: user_role.grant):
        grant_roles = list(roles)
        logger.info(
            "%(grant_name)s (%(grant_id)s): %(action)s %(roles)s roles for %(users)s users "
            "across %(grant_recipients)s test grant recipients",
            {
                "grant_name": grant.name,
                "grant_id": grant.id,
                "action": "removing" if commit else "would remove",
                "roles": len(grant_roles),
                "users": len({user_role.user_id for user_role in grant_roles}),
                "grant_recipients": len({user_role.organisation_id for user_role in grant_roles}),
            },
        )

        for user_role in grant_roles:
            if show_roles:
                logger.info(
                    " -> %(permissions)s for user %(user_id)s on %(organisation_name)s",
                    {
                        "permissions": ", ".join(sorted(user_role.permissions)),
                        "user_id": user_role.user_id,
                        "organisation_name": user_role.organisation.name,
                    },
                )
            if commit:
                remove_permissions_from_user(
                    user_role.user,
                    list(user_role.permissions),
                    user_role.organisation,
                    user_role.grant,
                    by_user=get_or_create_system_user(),
                )

    if commit:
        db.session.commit()
        logger.info("Done. Removed %(removed)s unused test roles.", {"removed": len(roles_to_remove)})
    else:
        logger.info("Dry run complete. Would remove %(removed)s unused test roles.", {"removed": len(roles_to_remove)})
