import csv
import datetime
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

import email_validator
from flask import current_app, flash, url_for
from flask_wtf import FlaskForm
from govuk_frontend_wtf.wtforms_widgets import (
    GovCheckboxesInput,
    GovCheckboxInput,
    GovDateInput,
    GovRadioInput,
    GovSelect,
    GovSubmitInput,
    GovTextArea,
    GovTextInput,
)
from markupsafe import Markup, escape
from wtforms import DateField, IntegerField, RadioField, SubmitField
from wtforms.fields.choices import SelectChoice, SelectField, SelectMultipleField
from wtforms.fields.simple import BooleanField, EmailField, StringField, TextAreaField
from wtforms.validators import DataRequired, Email, InputRequired, NumberRange, Optional
from xgovuk_flask_admin import GovSelectWithSearch

from app.common.data.types import (
    MONITORING_COLLECTIONS,
    PRE_AWARD_COLLECTIONS,
    GrantRecipientStatusEnum,
    OrganisationData,
    OrganisationType,
    TraceLevelEnum,
)
from app.common.data.utils import generate_organisation_custom_code
from app.common.filters import format_date_short
from app.common.helpers.request_tracing import REQUEST_TRACING_TTL
from app.common.utils import comma_join_items, uppercase_first
from app.types import NOT_PROVIDED, TNotProvided

if TYPE_CHECKING:
    from app.common.data.models import Collection, Grant, GrantRecipient, Organisation
    from app.common.data.models_user import User


class PlatformAdminSelectGrantForCollectionLifecycleForm(FlaskForm):
    grant_id = SelectField(
        "Grant",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select a grant to view its collection lifecycle")],
    )
    submit = SubmitField("Select grant", widget=GovSubmitInput())

    def __init__(self, grants: Sequence[Grant]) -> None:
        super().__init__()

        self.grant_id.choices = [SelectChoice("", "")] + [SelectChoice(str(grant.id), grant.name) for grant in grants]


class PlatformAdminSelectCollectionForm(FlaskForm):
    collection_id = SelectField(
        "Collection",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select a collection to manage")],
    )
    submit = SubmitField("Select collection", widget=GovSubmitInput())

    def __init__(self, collections: Sequence[Collection]) -> None:
        super().__init__()

        choices = [SelectChoice("", "")]
        for collection in collections:
            label = f"{collection.name} ({collection.type.value})"
            choices.append(SelectChoice(str(collection.id), label))

        self.collection_id.choices = choices


class PlatformAdminMakeGrantLiveForm(FlaskForm):
    submit = SubmitField("Make grant live", widget=GovSubmitInput())


class PlatformAdminMarkAsOnboardingForm(FlaskForm):
    submit = SubmitField("Mark as onboarding", widget=GovSubmitInput())


def build_organisation_data(
    organisation_id: str,
    name: str,
    org_type: OrganisationType,
    active_date: datetime.date | None,
    retirement_date: datetime.date | None,
    domains: list[str] | TNotProvided,
) -> OrganisationData:
    """Turn a platform admin's organisation details into the OrganisationData the organisation interfaces expect.

    Raises ValueError if an 'Other' organisation is given an ID that does not carry the Funding Service prefix.
    """
    if org_type == OrganisationType.OTHER:
        prefix = cast(str, org_type.external_id_prefix)
        if organisation_id and not organisation_id.startswith(prefix):
            raise ValueError(
                f"Organisation '{name}' has type Other but its ID '{organisation_id}'"
                f" does not start with '{prefix}'. Leave blank to auto-generate, or provide"
                f" an ID starting with '{prefix}'."
            )
        custom_code = organisation_id.removeprefix(prefix) if organisation_id else generate_organisation_custom_code()
        return OrganisationData(
            external_id=f"{prefix}{custom_code}",
            name=name,
            type=org_type,
            active_date=active_date,
            retirement_date=retirement_date,
            custom_code=custom_code,
            domains=domains,
        )

    prefix = org_type.external_id_prefix
    typed_id = organisation_id.removeprefix(prefix) if prefix else organisation_id
    return OrganisationData(
        external_id=f"{prefix}{typed_id}" if prefix else organisation_id,
        name=name,
        type=org_type,
        active_date=active_date,
        retirement_date=retirement_date,
        domains=domains,
        **{org_type.typed_id_field: typed_id},
    )


class PlatformAdminBulkCreateOrganisationsForm(FlaskForm):
    # The default structure of this data is set so that it should be easy to copy+paste from Delta's organisation export
    # when opened in Excel. Hide the irrelevant columns in Excel, then select the table contents and paste it into
    # the text box.
    organisations_data = TextAreaField(
        "Organisation TSV data",
        default="organisation-id\torganisation-name\ttype\tactive-date\tretirement-date\tdomains(optional)\n",
        validators=[DataRequired()],
        widget=GovTextArea(),
    )
    submit = SubmitField("Set up organisations", widget=GovSubmitInput())

    def validate_organisations_data(self, field: TextAreaField) -> None:
        assert field.data

        if (
            field.data.splitlines()[0]
            != "organisation-id\torganisation-name\ttype\tactive-date\tretirement-date\tdomains(optional)"
        ):
            field.errors.append(  # ty: ignore[missing-attribute]
                "The header row must be exactly: "
                "organisation-id\torganisation-name\ttype\tactive-date\tretirement-date\t"
                "domains(optional)"
            )

        try:
            self.get_normalised_organisation_data()
        except Exception as e:
            field.errors.append(f"The tab-separated data is not valid: {str(e)}")  # ty: ignore[missing-attribute]

    def get_normalised_organisation_data(self) -> list[OrganisationData]:
        assert self.organisations_data.data
        organisations_data = self.organisations_data.data
        tsv_reader = csv.reader(organisations_data.splitlines(), delimiter="\t")
        _ = next(tsv_reader)  # Skip the header
        normalised_organisations = []
        for row in tsv_reader:
            # domains will be replaced or ignored, there is deliberately no way to clear domnains in bulk
            # domains can be cleared from individual organisations in the edit interface (unless required in future)
            parsed_domains = [domain.strip() for domain in row[5].split(",") if domain.strip()] if len(row) > 5 else []
            normalised_organisations.append(
                build_organisation_data(
                    organisation_id=row[0],
                    name=row[1],
                    org_type=OrganisationType(row[2]),
                    active_date=datetime.datetime.strptime(row[3], "%d/%m/%Y") if row[3] else None,
                    retirement_date=datetime.datetime.strptime(row[4], "%d/%m/%Y") if row[4] else None,
                    domains=parsed_domains or NOT_PROVIDED,
                )
            )
        return normalised_organisations


class PlatformAdminAddSingleOrganisationForm(FlaskForm):
    name = StringField(
        "Organisation name",
        validators=[DataRequired("Enter the organisation's name")],
        widget=GovTextInput(),
    )
    organisation_type = SelectField(
        "Organisation type",
        choices=[SelectChoice("", "")]
        + [SelectChoice(org_type.value, org_type.value) for org_type in OrganisationType],
        validators=[DataRequired("Select the organisation's type")],
        widget=GovSelect(),
    )
    organisation_id = StringField(
        "Organisation ID",
        description=(
            "The IATI identifier for central government, ONS code for local authorities, Charity Commission "
            "number for charities or Companies House number for companies. Leave blank for 'Other' organisations "
            "to generate an ID automatically."
        ),
        validators=[Optional()],
        widget=GovTextInput(),
    )
    domains = StringField(
        "Email domains (optional)",
        description=(
            "A comma-separated list of email domains, for example 'council.gov.uk'. Anyone with an email address on "
            "these domains can join the organisation when signing up."
        ),
        validators=[Optional()],
        widget=GovTextInput(),
    )
    submit = SubmitField("Add organisation", widget=GovSubmitInput())

    def validate(self, extra_validators: Mapping[str, Sequence[Any]] | None = None) -> bool:
        if not super().validate(extra_validators):
            return False

        if OrganisationType(self.organisation_type.data) != OrganisationType.OTHER and not self.organisation_id.data:
            self.organisation_id.errors.append("Enter the organisation's ID")  # ty: ignore[missing-attribute]
            return False

        try:
            self.get_organisation_data()
        except ValueError as e:
            self.organisation_id.errors.append(str(e))  # ty: ignore[missing-attribute]
            return False

        return True

    def get_organisation_data(self) -> OrganisationData:
        assert self.name.data and self.organisation_type.data
        domains = [domain.strip() for domain in (self.domains.data or "").split(",") if domain.strip()]
        return build_organisation_data(
            organisation_id=(self.organisation_id.data or "").strip(),
            name=self.name.data.strip(),
            org_type=OrganisationType(self.organisation_type.data),
            active_date=None,
            retirement_date=None,
            domains=domains or NOT_PROVIDED,
        )


class PlatformAdminCreateCertifiersForm(FlaskForm):
    certifiers_data = TextAreaField(
        "Certifiers TSV data",
        default="organisation-name\tfirst-name\tlast-name\temail-address\n",
        validators=[DataRequired()],
        widget=GovTextArea(),
    )
    submit = SubmitField("Set up certifiers", widget=GovSubmitInput())

    def __init__(self, organisations: Sequence[Organisation]) -> None:
        super().__init__()
        self.organisations = organisations
        self.organisation_names_to_ids = {organisation.name: organisation.id for organisation in organisations}

    def validate_certifiers_data(self, field: TextAreaField) -> None:
        assert field.data

        if field.data.splitlines()[0] != "organisation-name\tfirst-name\tlast-name\temail-address":
            field.errors.append(  # ty: ignore[missing-attribute]
                "The header row must be exactly: organisation-name\tfirst-name\tlast-name\temail-address"
            )
            return

        try:
            certifiers_data = self.get_normalised_certifiers_data()
        except Exception as e:
            field.errors.append(f"The tab-separated data is not valid: {str(e)}")  # ty: ignore[missing-attribute]
            return

        # Validate all organisation names first before creating any users
        invalid_orgs = []
        for org_name, _, _ in certifiers_data:
            if org_name not in self.organisation_names_to_ids:
                invalid_orgs.append(org_name)

        if invalid_orgs:
            unique_invalid_orgs = sorted(set(invalid_orgs))
            for org_name in unique_invalid_orgs:
                flash(f"Ignoring certifier for '{org_name}' - organisation has not been set up.", "error")

        # Validate email addresses
        invalid_emails = []
        for _, _, email_address in certifiers_data:
            try:
                email_validator.validate_email(email_address, check_deliverability=False, allow_smtputf8=True)
                if "’" in email_address:
                    raise email_validator.EmailNotValidError("Email addresses cannot contain smart quotes")
            except Exception:
                invalid_emails.append(email_address)

        if invalid_emails:
            field.errors.append(  # ty: ignore[missing-attribute]
                f"Invalid email address(es): {', '.join(invalid_emails)}"
            )

    def get_normalised_certifiers_data(self) -> list[tuple[str, str, str]]:
        assert self.certifiers_data.data
        users_data = self.certifiers_data.data
        tsv_reader = csv.reader(users_data.splitlines(), delimiter="\t")
        _ = next(tsv_reader)  # Skip the header
        normalised_users = [(row[0], row[1] + " " + row[2], row[3]) for row in tsv_reader]
        return normalised_users


class PlatformAdminBulkCreateGrantRecipientsForm(FlaskForm):
    recipients = SelectMultipleField(
        "Grant recipients",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(multiple=True),
        validators=[DataRequired()],
    )
    status = RadioField(
        "Grant recipient status",
        choices=[SelectChoice(s.value, s.value.capitalize()) for s in GrantRecipientStatusEnum],
        validators=[DataRequired()],
        widget=GovRadioInput(),
    )
    submit = SubmitField("Set up grant recipients", widget=GovSubmitInput())

    def __init__(
        self,
        organisations: Sequence[Organisation],
        existing_grant_recipients: Sequence[GrantRecipient],
        collection: Collection,
    ) -> None:
        super().__init__()
        existing_grant_recipient_org_ids = {gr.organisation.id for gr in existing_grant_recipients}
        self.recipients.choices = [
            SelectChoice(str(org.id), org.name)
            for org in organisations
            if org.id not in existing_grant_recipient_org_ids
        ]

        status_items: list[dict] = []
        for s in GrantRecipientStatusEnum:
            item: dict = {}
            if s == GrantRecipientStatusEnum.APPLYING:
                item["disabled"] = True
                match_applicant_url = url_for(
                    "collection_lifecycle.match_applicant_to_organisation",
                    grant_id=collection.grant_id,
                    collection_id=collection.id,
                )
                item["hint"] = {
                    "html": Markup(
                        "To manually set up an applicant who has not been allocated, "
                        f'<a class="govuk-link" href="{match_applicant_url}">match an applicant to an organisation'
                        "</a>"
                    )
                }
            elif s == GrantRecipientStatusEnum.AWARDED:
                if collection.type in PRE_AWARD_COLLECTIONS:
                    item["disabled"] = True
                    item["hint"] = {"text": "Only available for monitoring report collections"}
            elif s == GrantRecipientStatusEnum.ALLOCATED:
                if collection.type in MONITORING_COLLECTIONS:
                    item["disabled"] = True
                    item["hint"] = {"text": "Only available for pre-award collections"}
            else:
                current_app.logger.error(
                    "Create grant recipient form does not know about status=%(status)s", {"status": s}
                )
            status_items.append(item)
        self.status.render_kw = {"params": {"items": status_items}}


class PlatformAdminCreateGrantRecipientDataProvidersForm(FlaskForm):
    users_data = TextAreaField(
        "Grant recipient data providers TSV data",
        default="organisation-name\tfull-name\temail-address\n",
        validators=[DataRequired()],
        widget=GovTextArea(),
    )
    submit = SubmitField("Set up data providers", widget=GovSubmitInput())

    def __init__(self, grant_recipients: Sequence[GrantRecipient]) -> None:
        super().__init__()
        self.grant_recipients = grant_recipients
        self.organisation_names_to_ids = {
            grant_recipient.organisation.name: grant_recipient.organisation_id for grant_recipient in grant_recipients
        }

        self.users_data.description = Markup(
            "<span>Copy and paste the 'Funding service ingest' table from the "
            "<a class='govuk-link govuk-link--no-visited-state' "
            f"href='{escape(current_app.config['GRANT_TEAM_RECIPIENT_LIST_SPREADSHEET'])}' target='_blank'>"
            "grant team's completed version of the recipient spreadsheet (opens in a new tab)"
            "</a></span>"
        )

    def validate_users_data(self, field: TextAreaField) -> None:
        assert field.data

        if field.data.splitlines()[0] != "organisation-name\tfull-name\temail-address":
            field.errors.append(  # ty: ignore[missing-attribute]
                "The header row must be exactly: organisation-name\tfull-name\temail-address"
            )
            return

        try:
            users_data = self.get_normalised_users_data()
        except Exception as e:
            field.errors.append(f"The tab-separated data is not valid: {str(e)}")  # ty: ignore[missing-attribute]
            return

        # Validate all organisation names first before creating any users
        invalid_orgs = []
        for org_name, *_ in users_data:
            if org_name not in self.organisation_names_to_ids:
                invalid_orgs.append(org_name)

        if invalid_orgs:
            unique_invalid_orgs = sorted(set(invalid_orgs))
            for org_name in unique_invalid_orgs:
                field.errors.append(  # ty: ignore[missing-attribute]
                    f"Organisation '{org_name}' is not a grant recipient for this grant."
                )

        # Validate email addresses
        invalid_emails = []
        for _, _, email_address in users_data:
            try:
                email_validator.validate_email(email_address, check_deliverability=False, allow_smtputf8=True)
                if "’" in email_address:
                    raise email_validator.EmailNotValidError("Email addresses cannot contain smart quotes")
            except Exception:
                invalid_emails.append(email_address)

        if invalid_emails:
            field.errors.append(  # ty: ignore[missing-attribute]
                f"Invalid email address(es): {', '.join(invalid_emails)}"
            )

    def get_normalised_users_data(self) -> list[tuple[str, str, str]]:
        assert self.users_data.data
        users_data = self.users_data.data
        tsv_reader = csv.reader(users_data.splitlines(), delimiter="\t")
        _ = next(tsv_reader)  # Skip the header
        normalised_users = [(row[0], row[1], row[2]) for row in tsv_reader]
        return normalised_users


class PlatformAdminAddSingleDataProviderForm(FlaskForm):
    grant_recipient = SelectField(
        "Grant recipient",
        choices=list[SelectChoice](),
        validators=[DataRequired("Select a grant recipient")],
        widget=GovSelectWithSearch(),
    )
    full_name = StringField(
        "Full name",
        validators=[DataRequired("Enter the data provider's full name")],
        widget=GovTextInput(),
    )
    email_address = StringField(
        "Email address",
        validators=[DataRequired("Enter the data provider's email address"), Email()],
        widget=GovTextInput(),
    )
    send_notification_email = BooleanField(
        "Send 'submission is ready to complete' email",
        widget=GovCheckboxInput(),
    )
    submit = SubmitField("Add data provider", widget=GovSubmitInput())

    def __init__(
        self, collection: Collection, grant_recipients: Sequence[GrantRecipient], *args: Any, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.grant_recipients = grant_recipients
        self.grant_recipient.choices = [SelectChoice("", "")] + [
            SelectChoice(str(gr.id), gr.organisation.name) for gr in grant_recipients
        ]
        self.send_notification_email.description = (
            "Send an email to notify the data provider that the "
            f"{collection.type.constants.singular} is open for submissions."
        )


class PlatformAdminMatchApplicantToOrganisationForm(FlaskForm):
    organisation = SelectField(
        "Organisation",
        choices=list[SelectChoice](),
        validators=[DataRequired("Select an organisation")],
        widget=GovSelectWithSearch(),
    )
    full_name = StringField(
        "Full name",
        validators=[DataRequired("Enter the applicant's full name")],
        widget=GovTextInput(),
    )
    email_address = StringField(
        "Email address",
        validators=[DataRequired("Enter the applicant's email address"), Email()],
        widget=GovTextInput(),
    )
    submit = SubmitField("Match applicant to organisation", widget=GovSubmitInput())

    def __init__(self, organisations: Sequence[Organisation], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.organisation.choices = [SelectChoice("", "")] + [
            SelectChoice(str(org.id), org.name) for org in organisations
        ]


class PlatformAdminAddTestGrantRecipientUserForm(FlaskForm):
    grant_recipient = SelectField(
        "Test grant recipient",
        choices=list[SelectChoice](),
        validators=[DataRequired("Select a test grant recipient")],
        widget=GovSelectWithSearch(),
    )

    mhclg_user = SelectField(
        "MHCLG users",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select an MHCLG user")],
    )

    submit = SubmitField("Add user", widget=GovSubmitInput())

    def __init__(
        self,
        grant_recipients: Sequence[GrantRecipient],
        mhclg_users: list[User],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        # Populate grant recipient choices
        self.grant_recipient.choices = [SelectChoice("", "")] + [
            SelectChoice(str(gr.id), gr.organisation.name) for gr in grant_recipients
        ]

        self.mhclg_user.choices = [SelectChoice("", "")] + [
            SelectChoice(str(user.id), f"{user.name} ({user.email})") for user in mhclg_users
        ]


class PlatformAdminRevokeGrantRecipientUsersForm(FlaskForm):
    grant_recipients_data_providers = SelectMultipleField(
        "Grant recipient data providers to revoke",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(multiple=True),
        validators=[DataRequired()],
    )
    submit = SubmitField("Revoke access", widget=GovSubmitInput())

    def __init__(self, grant_recipients_data_providers: Mapping[GrantRecipient, Sequence[User]]) -> None:
        super().__init__()
        self.grant_recipients_data_providers.choices = [
            SelectChoice(
                f"{data_provider.id}|{grant_recipient.organisation_id}",
                f"{data_provider.name} ({data_provider.email}) - {grant_recipient.organisation.name}",
            )
            for grant_recipient, data_providers in grant_recipients_data_providers.items()
            for data_provider in data_providers
        ]


class PlatformAdminRevokeCertifiersForm(FlaskForm):
    organisation_id = SelectField(
        "Organisation",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select an organisation")],
    )
    email = EmailField(
        "Email address",
        validators=[DataRequired("Enter an email address"), Email("Enter a valid email address")],
        widget=GovTextInput(),
    )
    submit = SubmitField("Revoke certifier access", widget=GovSubmitInput())

    def __init__(self, organisations: Sequence[Organisation]) -> None:
        super().__init__()
        self.organisation_id.choices = [SelectChoice("", "")] + [
            SelectChoice(str(org.id), org.name) for org in organisations
        ]


class PlatformAdminSetCollectionReportingDatesForm(FlaskForm):
    reporting_period_start_date = DateField(
        "Reporting period start date",
        validators=[Optional()],
        widget=GovDateInput(),
        format=["%d %m %Y", "%d %b %Y", "%d %B %Y"],
    )
    reporting_period_end_date = DateField(
        "Reporting period end date",
        validators=[Optional()],
        widget=GovDateInput(),
        format=["%d %m %Y", "%d %b %Y", "%d %B %Y"],
    )
    submit = SubmitField("Save dates", widget=GovSubmitInput())

    def validate(self, extra_validators: Mapping[str, Sequence[Any]] | None = None) -> bool:
        result: bool = super().validate(extra_validators)

        if (self.reporting_period_start_date.data or self.reporting_period_end_date.data) and not (
            self.reporting_period_start_date.data and self.reporting_period_end_date.data
        ):
            self.reporting_period_start_date.errors.append("Set both a reporting start and end date, or neither")  # ty: ignore[missing-attribute]
            self.reporting_period_end_date.errors.append("Set both a reporting start and end date, or neither")  # ty: ignore[missing-attribute]
            return False

        if self.reporting_period_start_date.data and self.reporting_period_end_date.data:
            if self.reporting_period_start_date.data >= self.reporting_period_end_date.data:
                self.reporting_period_start_date.errors.append(  # ty: ignore[missing-attribute]
                    "report period start date must be before reporting period end date"
                )
                self.reporting_period_end_date.errors.append(  # ty: ignore[missing-attribute]
                    "report period end date must be after reporting period start date"
                )
                return False

        return result


class PlatformAdminSetCollectionSubmissionDatesForm(FlaskForm):
    submission_period_start_date = DateField(
        "Submission period start date",
        validators=[Optional()],
        widget=GovDateInput(),
        format=["%d %m %Y", "%d %b %Y", "%d %B %Y"],
    )
    submission_period_end_date = DateField(
        "Submission period end date",
        validators=[Optional()],
        widget=GovDateInput(),
        format=["%d %m %Y", "%d %b %Y", "%d %B %Y"],
    )
    allow_edits_after_submission_deadline = RadioField(
        "Should users be able to submit after the closing date?",
        choices=[
            SelectChoice("False", "Do not allow submissions after the closing date"),
            SelectChoice("True", "Allow users to submit as overdue"),
        ],
        validators=[InputRequired("Select whether users can submit after the closing date")],
        widget=GovRadioInput(),
        coerce=lambda value: value in {True, "True", "true"},
    )
    submit = SubmitField("Save submission settings", widget=GovSubmitInput())

    def validate(self, extra_validators: Mapping[str, Sequence[Any]] | None = None) -> bool:
        result: bool = super().validate(extra_validators)

        if (self.submission_period_start_date.data or self.submission_period_end_date.data) and not (
            self.submission_period_start_date.data and self.submission_period_end_date.data
        ):
            self.submission_period_start_date.errors.append("Set both a submission start and end date, or neither")  # ty: ignore[missing-attribute]
            self.submission_period_end_date.errors.append("Set both a submission start and end date, or neither")  # ty: ignore[missing-attribute]
            return False

        if self.submission_period_start_date.data and self.submission_period_end_date.data:
            if self.submission_period_start_date.data >= self.submission_period_end_date.data:
                self.submission_period_start_date.errors.append(  # ty: ignore[missing-attribute]
                    "Submission period start date must be before submission period end date"
                )
                self.submission_period_end_date.errors.append(  # ty: ignore[missing-attribute]
                    "Submission period start date must be before submission period end date"
                )
                return False

        return result


class PlatformAdminSetReminderDaysForm(FlaskForm):
    send_deadline_reminder_emails = RadioField(
        "Should deadline reminder emails be sent?",
        choices=[SelectChoice("True", "Yes"), SelectChoice("False", "No")],
        validators=[InputRequired("Select whether deadline reminder emails should be sent")],
        widget=GovRadioInput(),
        coerce=lambda value: value in {True, "True", "true"},
    )
    reminder_email_business_days_before_closing = IntegerField(
        "How many business days before closing should reminder emails be sent?",
        validators=[DataRequired("Enter the number of business days"), NumberRange(min=1, max=20)],
        widget=GovTextInput(),
    )
    submit = SubmitField("Save", widget=GovSubmitInput())

    def validate(self, extra_validators: Mapping[str, Sequence[Any]] | None = None) -> bool:
        result: bool = super().validate(extra_validators)

        if self.send_deadline_reminder_emails.raw_data and self.send_deadline_reminder_emails.data is False:
            self.reminder_email_business_days_before_closing.errors = []
            result = not self.errors

        return result


class PlatformAdminScheduleCollectionForm(FlaskForm):
    submit = SubmitField(widget=GovSubmitInput())

    def __init__(self, collection: Collection, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        self.submit.label.text = f"Sign off and lock the {collection.type.constants.singular}"


class PlatformAdminMakeCollectionLiveForm(FlaskForm):
    confirm_grant_recipients = BooleanField(
        validators=[DataRequired("Confirm the number of grant recipients")], widget=GovCheckboxInput()
    )
    confirm_grant_recipient_users = BooleanField(
        validators=[DataRequired("Confirm the number of grant recipient users")], widget=GovCheckboxInput()
    )
    confirm_missing_data_providers = BooleanField(
        validators=[DataRequired("Confirm that it is expected that some recipients are missing data providers")],
        widget=GovCheckboxInput(),
    )
    confirm_privacy_policy = BooleanField(
        "The privacy policy has been set up",
        validators=[DataRequired("Confirm the privacy policy has been set up")],
        widget=GovCheckboxInput(),
    )
    confirm_certification = BooleanField(
        validators=[DataRequired("Confirm the certification setting")], widget=GovCheckboxInput()
    )
    confirm_reporting_dates = BooleanField(
        validators=[DataRequired("Confirm the reporting dates")], widget=GovCheckboxInput()
    )
    confirm_submission_dates = BooleanField(
        validators=[DataRequired("Confirm the submission dates")], widget=GovCheckboxInput()
    )
    confirm_deadline_type = BooleanField(
        validators=[DataRequired("Confirm the deadline type")], widget=GovCheckboxInput()
    )
    confirm_reporting_and_submission_overlap = BooleanField(
        validators=[DataRequired("Confirm the reporting and submission dates overlap")], widget=GovCheckboxInput()
    )
    confirm_reminder_days = BooleanField(
        validators=[DataRequired("Confirm the reminder email timing")], widget=GovCheckboxInput()
    )
    confirm_multiple_submissions = BooleanField(
        validators=[DataRequired("Confirm the multiple submissions setting")], widget=GovCheckboxInput()
    )
    confirm_managed_by_service = BooleanField(
        validators=[DataRequired("Confirm the managed by service setting")], widget=GovCheckboxInput()
    )
    confirm_managed_submissions_count = BooleanField(
        validators=[DataRequired("Confirm the number of managed submissions")], widget=GovCheckboxInput()
    )
    confirm_missing_data = BooleanField(
        validators=[DataRequired("Confirm that data is missing")], widget=GovCheckboxInput()
    )
    submit = SubmitField("", widget=GovSubmitInput())

    def __init__(
        self,
        collection: "Collection",
        grant_recipients_count: int,
        data_providers_count: int,
        recipients_missing_data_providers: list[str],
        missing_data_organisation_names: Sequence[str] = (),
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        bold = 'class="govuk-!-font-weight-bold"'
        if collection.allow_public_sign_up and grant_recipients_count == 0:
            # Grant recipients sign themselves up when public sign up is turned on, so there is nothing to confirm
            del self.confirm_grant_recipients
            del self.confirm_grant_recipient_users
        else:
            self.confirm_grant_recipients.label.text = Markup(
                f"It is correct that this grant has <strong {bold}>"
                f"{grant_recipients_count} grant recipient{'s' if grant_recipients_count != 1 else ''}"
                f"</strong> set up and the grant team has reviewed this"
            )
            self.confirm_grant_recipient_users.label.text = Markup(
                f"It is correct that this grant has <strong {bold}>"
                f"{data_providers_count} grant recipient user{'s' if data_providers_count != 1 else ''}"
                f"</strong> set up and the grant team has reviewed this"
            )

        if recipients_missing_data_providers:
            self.confirm_missing_data_providers.label.text = Markup(
                "It is expected that the following grant recipients do not have any data providers set up: "
            ) + ", ".join(recipients_missing_data_providers)

        else:
            del self.confirm_missing_data_providers

        certification_status = "enabled" if collection.requires_certification else "disabled"
        self.confirm_certification.label.text = Markup(
            f"It is correct that the {collection.type.constants.singular} has certification "
            f"<strong {bold}>{certification_status}</strong>"
        )

        if collection.reporting_period_start_date and collection.reporting_period_end_date:
            start = format_date_short(collection.reporting_period_start_date)
            end = format_date_short(collection.reporting_period_end_date)
            self.confirm_reporting_dates.label.text = Markup(
                f"The reporting dates are <strong {bold}>{start}</strong> until <strong {bold}>{end}</strong>"
            )
        else:
            self.confirm_reporting_dates.label.text = "There are no reporting dates"

        if collection.submission_period_start_date and collection.submission_period_end_date:
            start = format_date_short(collection.submission_period_start_date)
            end = format_date_short(collection.submission_period_end_date)
            self.confirm_submission_dates.label.text = Markup(
                f"The submission dates are <strong {bold}>{start}</strong> until <strong {bold}>{end}</strong>"
            )
        else:
            self.confirm_submission_dates.label.text = "The submission dates have been set"

        can_submit_after_closing = collection.allow_edits_after_submission_deadline
        self.confirm_deadline_type.label.text = (
            "It is correct that users can submit as overdue after the closing date"
            if can_submit_after_closing
            else "It is correct that users cannot submit after the closing date"
        )
        self.confirm_deadline_type.validators = [
            DataRequired(
                "Confirm users can submit as overdue after the closing date"
                if can_submit_after_closing
                else "Confirm users cannot submit after the closing date"
            )
        ]

        if (
            collection.reporting_period_end_date
            and collection.submission_period_start_date
            and collection.reporting_period_end_date >= collection.submission_period_start_date
        ):
            end = format_date_short(collection.reporting_period_end_date)
            start = format_date_short(collection.submission_period_start_date)
            self.confirm_reporting_and_submission_overlap.label.text = Markup(
                f"It is correct that the reporting period ends on <strong>{end}</strong>, "
                f"which is after the submission period starts on <strong>{start}</strong>."
            )
        else:
            del self.confirm_reporting_and_submission_overlap

        if collection.send_deadline_reminder_emails:
            days = collection.reminder_email_business_days_before_closing
            reminder_date = collection.date_to_send_reminder_emails
            if reminder_date:
                self.confirm_reminder_days.label.text = Markup(
                    f"Reminder emails should be sent <strong {bold}>{days} "
                    f"business day{'s' if days != 1 else ''}</strong> before closing "
                    f"(on <strong {bold}>{format_date_short(reminder_date)}</strong>)"
                )
            else:
                self.confirm_reminder_days.label.text = Markup(
                    f"Reminder emails should be sent <strong {bold}>{days} "
                    f"business day{'s' if days != 1 else ''}</strong> before closing"
                )
        else:
            del self.confirm_reminder_days
        multiple_status = "enabled" if collection.allow_multiple_submissions else "disabled"
        self.confirm_multiple_submissions.label.text = Markup(
            f"It is correct that multiple submissions are <strong {bold}>{multiple_status}</strong>"
        )

        if collection.allow_multiple_submissions:
            managed_status = "" if collection.multiple_submissions_are_managed_by_service else "not"
            self.confirm_managed_by_service.label.text = Markup(
                f"It is correct that multiple submissions are "
                f"<strong {bold}>{managed_status} managed</strong> by the service"
            )
            if collection.multiple_submissions_are_managed_by_service:
                managed_count = len(collection.live_submissions)
                self.confirm_managed_submissions_count.label.text = Markup(
                    f"It is correct that this grant has "
                    f"<strong {bold}>{managed_count} managed submission{'s' if managed_count != 1 else ''}</strong> "
                    f"set up"
                )
            else:
                del self.confirm_managed_submissions_count
        else:
            del self.confirm_managed_by_service
            del self.confirm_managed_submissions_count

        if missing_data_organisation_names:
            missing_count = len(missing_data_organisation_names)
            self.confirm_missing_data.label.text = Markup(
                f"It is correct that there is missing data for <strong {bold}>"
                f"{missing_count} grant recipient{'s' if missing_count != 1 else ''}</strong>"
            )
            self.confirm_missing_data.render_kw = {
                "params": {"items": [{"hint": {"text": comma_join_items(missing_data_organisation_names)}}]}
            }
        else:
            del self.confirm_missing_data

        self.submit.label.text = f"Open the {collection.type.constants.singular} for submissions"


class PlatformAdminCreateGrantOverrideCertifiersForm(FlaskForm):
    organisation_id = SelectField(
        "Organisation name",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select an organisation")],
    )
    full_name = StringField(
        "Full name",
        validators=[DataRequired("Enter the certifier's full name")],
        widget=GovTextInput(),
    )
    email = EmailField(
        "Email address",
        validators=[DataRequired("Enter an email address"), Email("Enter a valid email address")],
        widget=GovTextInput(),
    )
    submit = SubmitField("Add grant-specific certifier", widget=GovSubmitInput())

    def __init__(self, grant_recipients: Sequence[GrantRecipient]) -> None:
        super().__init__()
        self.organisation_id.choices = [
            SelectChoice("", ""),
            *[SelectChoice(str(gr.organisation.id), gr.organisation.name) for gr in grant_recipients],
        ]


class PlatformAdminRevokeGrantOverrideCertifiersForm(FlaskForm):
    organisation_id = SelectField(
        "Organisation",
        choices=list[SelectChoice](),
        widget=GovSelectWithSearch(),
        validators=[DataRequired("Select an organisation")],
    )
    email = EmailField(
        "Email address",
        validators=[DataRequired("Enter an email address"), Email("Enter a valid email address")],
        widget=GovTextInput(),
    )
    submit = SubmitField("Revoke grant-specific certifier access", widget=GovSubmitInput())

    def __init__(self, grant_recipients: Sequence[GrantRecipient]) -> None:
        super().__init__()
        self.organisation_id.choices = [
            SelectChoice("", ""),
            *[SelectChoice(str(gr.organisation.id), gr.organisation.name) for gr in grant_recipients],
        ]


class PlatformAdminSetPrivacyPolicyForm(FlaskForm):
    privacy_policy_markdown = TextAreaField(
        "Privacy policy markdown",
        validators=[Optional()],
        widget=GovTextArea(),
    )
    submit = SubmitField("Save privacy policy", widget=GovSubmitInput())


class PlatformAdminForceTracingForm(FlaskForm):
    levels = SelectMultipleField(
        "Request tracing",
        choices=[SelectChoice(e.value, cast(str, uppercase_first(e.value))) for e in TraceLevelEnum],
        widget=GovCheckboxesInput(),
        validators=[Optional()],
        description=(
            "Enable more detailed logs and tracing to be emitted for requests from your browser "
            f"for the next {REQUEST_TRACING_TTL // 60} minutes"
        ),
    )
    submit = SubmitField("Apply", widget=GovSubmitInput())


class PlatformAdminChangeGrantRecipientStatusForm(FlaskForm):
    new_status = RadioField(
        "New status",
        choices=[SelectChoice(s.value, s.value.capitalize()) for s in GrantRecipientStatusEnum],
        validators=[DataRequired()],
        widget=GovRadioInput(),
    )


class PlatformAdminToggleFeatureFlagForm(FlaskForm):
    enabled = RadioField(
        "Do you want to preview this feature?",
        choices=[
            SelectChoice("on", "Yes, turn it on for me"),
            SelectChoice("off", "No, give me the standard experience"),
        ],
        validators=[DataRequired()],
        widget=GovRadioInput(),
    )
    submit = SubmitField("Save", widget=GovSubmitInput())
