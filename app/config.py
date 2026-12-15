import copy
import os
import urllib.parse
from enum import Enum
from typing import Any, Self
from uuid import UUID

from flask_talisman.talisman import ONE_YEAR_IN_SECS
from pydantic import BaseModel, PostgresDsn, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from app.common.data.types import OrganisationType, QuestionDataType
from app.common.feedback_survey import FeedbackSurveyPrefillConfig
from app.types import LogFormats, LogLevels


class Environment(str, Enum):
    UNIT_TEST = "unit_test"
    LOCAL = "local"
    PULLPREVIEW = "pullpreview"
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class DatabaseSecret(BaseModel):
    username: str
    password: str


FS_CONTENT_SECURITY_POLICY = {
    "default-src": ["'self'"],
    "script-src": [
        "'self'",
        "https://www.googletagmanager.com",
    ],
    "img-src": [
        "'self'",
        "data:",  # Flask-Admin's select-with-search "x" icon for deleting selections
        "www.googletagmanager.com",
    ],
    "style-src": [
        "'self'",
        "'unsafe-hashes'",
        "'sha256-9/aFFbAwf+Mwl6MrBQzrJ/7ZK5vo7HdOUR7iKlBk78U='",  # MHCLG Crest
    ],
    "connect-src": ["'self'", "www.googletagmanager.com", "www.google.com", "https://*.google-analytics.com"],
}


def make_development_csp() -> dict[str, list[str]]:
    csp = copy.deepcopy(FS_CONTENT_SECURITY_POLICY)
    csp["default-src"].extend(
        [
            "http://localhost:5173",  # Vite assets
            "ws://localhost:5173",  # Vite assets
        ]
    )
    csp["script-src"].extend(
        [
            "http://localhost:5173",  # Vite assets
            "ws://localhost:5173",  # Vite assets
            "'sha256-zWl5GfUhAzM8qz2mveQVnvu/VPnCS6QL7Niu6uLmoWU='",  # Flask-DebugToolbar
        ]
    )
    csp["img-src"].extend(
        [
            "http://localhost:5173",  # Vite assets
            "ws://localhost:5173",  # Vite assets
        ]
    )
    csp["style-src"].extend(
        [
            "http://localhost:5173",  # Vite assets
            "ws://localhost:5173",  # Vite assets
            "'sha256-biLFinpqYMtWHmXfkA1BPeCY0/fNt46SAZ+BBk5YUog='",  # Flask-DebugToolbar
            "'sha256-0EZqoz+oBhx7gF4nvY2bSqoGyy4zLjNF+SDQXGp/ZrY='",  # Flask-DebugToolbar
            "'sha256-1NkfmhNaD94k7thbpTCKG0dKnMcxprj9kdSKzKR6K/k='",  # Flask-DebugToolbar
        ]
    )
    csp["connect-src"].extend(
        [
            "http://localhost:5173",  # Vite assets
            "ws://localhost:5173",  # Vite assets
        ]
    )
    return csp


class _BaseConfig(BaseSettings):
    """
    Stop pydantic-settings from reading configuration from anywhere other than the environment.
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (env_settings,)


class _SharedConfig(_BaseConfig):
    """Shared configuration that is acceptable to be present in all environments (but we'd never expect to instantiate
    this class directly).

    Default configuration values, if provided, should be:
    1. valid and sensible if used in our production environments
    2. acceptable public values, considering they will be in source control

    Anything that does not meet both conditions should not be set as a default value on this base class. Anything
    that does not meet point 1, but does meet point 2, should be set on the appropriate derived class.
    """

    def build_database_uri(self) -> PostgresDsn:
        urlsafe_username = urllib.parse.quote(self.DATABASE_SECRET.username)
        urlsafe_password = urllib.parse.quote(self.DATABASE_SECRET.password)
        return PostgresDsn(
            f"postgresql+psycopg://{urlsafe_username}:{urlsafe_password}@{self.DATABASE_HOST}:{self.DATABASE_PORT}/{self.DATABASE_NAME}"
        )

    # Flask app
    FLASK_ENV: Environment
    SECRET_KEY: str
    SECRET_KEY_FALLBACKS: list[str] = []
    WTF_CSRF_ENABLED: bool = True
    # Consumed by wsgi.py (the gunicorn entrypoint) — ProxyFix is not applied under `flask run` (local dev)
    PROXY_FIX_PROTO: int = 1  # CloudFront for AWS environments; Caddy for PullPreview
    PROXY_FIX_HOST: int = 1  # We inject X-Forwarded-For using Cloudfront custom headings
    PROXY_FIX_FOR: int = 2  # CloudFront then the ALB each append to X-Forwarded-For; the client is 2nd from the right
    SERVER_NAME: str
    SEND_FILE_MAX_AGE_DEFAULT: int = 31536000

    AWS_S3_BUCKET_NAME: str
    SUBMISSION_FILES_PREFIX: str = "uploaded-submission-files"
    REFERENCE_FILES_PREFIX: str = "data-set-uploads"

    # Basic auth
    BASIC_AUTH_ENABLED: bool = False
    BASIC_AUTH_USERNAME: str = ""
    BASIC_AUTH_PASSWORD: str = ""

    # E2E session bootstrap users are configured only in dev and test deployments.
    E2E_SSO_PLATFORM_ADMIN_USER_ID: UUID | None = None
    E2E_SSO_GRANT_TEAM_MEMBER_USER_ID: UUID | None = None

    @model_validator(mode="after")
    def validate_basic_auth_settings(self) -> Self:
        if self.BASIC_AUTH_ENABLED:
            if not self.BASIC_AUTH_USERNAME or not self.BASIC_AUTH_PASSWORD:
                raise ValueError(
                    "BASIC_AUTH_USERNAME and BASIC_AUTH_PASSWORD must be set if BASIC_AUTH_ENABLED is true."
                )

        return self

    # Talisman security settings
    TALISMAN_FEATURE_POLICY: dict[str, str] = {}
    TALISMAN_PERMISSIONS_POLICY: dict[str, str] = {}
    TALISMAN_DOCUMENT_POLICY: dict[str, str] = {}

    # We can't use this as our deployed healthchecks are over HTTP; we will enforce HTTPS in other ways.
    TALISMAN_FORCE_HTTPS: bool = False
    TALISMAN_FORCE_HTTPS_PERMANENT: bool = False

    TALISMAN_FORCE_FILE_SAVE: bool = False
    TALISMAN_FRAME_OPTIONS: str = "DENY"
    TALISMAN_FRAME_OPTIONS_ALLOW_FROM: str | None = None
    TALISMAN_STRICT_TRANSPORT_SECURITY: bool = True
    TALISMAN_STRICT_TRANSPORT_SECURITY_PRELOAD: bool = True
    TALISMAN_STRICT_TRANSPORT_SECURITY_MAX_AGE: int = ONE_YEAR_IN_SECS
    TALISMAN_STRICT_TRANSPORT_SECURITY_INCLUDE_SUBDOMAINS: bool = True
    TALISMAN_CONTENT_SECURITY_POLICY: dict[str, list[str]] = copy.deepcopy(FS_CONTENT_SECURITY_POLICY)
    TALISMAN_CONTENT_SECURITY_POLICY_REPORT_URI: str | None = None
    TALISMAN_CONTENT_SECURITY_POLICY_REPORT_ONLY: bool = False
    TALISMAN_CONTENT_SECURITY_POLICY_NONCE_IN: list[str] = ["img-src", "script-src", "style-src"]
    TALISMAN_REFERRER_POLICY: str = "strict-origin-when-cross-origin"
    TALISMAN_SESSION_COOKIE_SECURE: bool = True
    TALISMAN_SESSION_COOKIE_HTTP_ONLY: bool = True
    TALISMAN_SESSION_COOKIE_SAMESITE: str = "Lax"
    TALISMAN_X_CONTENT_TYPE_OPTIONS: bool = True
    # https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/X-XSS-Protection - use CSP instead
    TALISMAN_X_XSS_PROTECTION: bool = False

    @property
    def TALISMAN_SETTINGS(self) -> dict[str, Any]:
        return {
            "feature_policy": self.TALISMAN_FEATURE_POLICY,
            "permissions_policy": self.TALISMAN_PERMISSIONS_POLICY,
            "document_policy": self.TALISMAN_DOCUMENT_POLICY,
            "force_https": self.TALISMAN_FORCE_HTTPS,
            "force_https_permanent": self.TALISMAN_FORCE_HTTPS_PERMANENT,
            "force_file_save": self.TALISMAN_FORCE_FILE_SAVE,
            "frame_options": self.TALISMAN_FRAME_OPTIONS,
            "frame_options_allow_from": self.TALISMAN_FRAME_OPTIONS_ALLOW_FROM,
            "strict_transport_security": self.TALISMAN_STRICT_TRANSPORT_SECURITY,
            "strict_transport_security_preload": self.TALISMAN_STRICT_TRANSPORT_SECURITY_PRELOAD,
            "strict_transport_security_max_age": self.TALISMAN_STRICT_TRANSPORT_SECURITY_MAX_AGE,
            "strict_transport_security_include_subdomains": self.TALISMAN_STRICT_TRANSPORT_SECURITY_INCLUDE_SUBDOMAINS,
            "content_security_policy": self.TALISMAN_CONTENT_SECURITY_POLICY,
            "content_security_policy_report_uri": self.TALISMAN_CONTENT_SECURITY_POLICY_REPORT_URI,
            "content_security_policy_report_only": self.TALISMAN_CONTENT_SECURITY_POLICY_REPORT_ONLY,
            "content_security_policy_nonce_in": self.TALISMAN_CONTENT_SECURITY_POLICY_NONCE_IN,
            "referrer_policy": self.TALISMAN_REFERRER_POLICY,
            "session_cookie_secure": self.TALISMAN_SESSION_COOKIE_SECURE,
            "session_cookie_http_only": self.TALISMAN_SESSION_COOKIE_HTTP_ONLY,
            "session_cookie_samesite": self.TALISMAN_SESSION_COOKIE_SAMESITE,
            "x_content_type_options": self.TALISMAN_X_CONTENT_TYPE_OPTIONS,
            "x_xss_protection": self.TALISMAN_X_XSS_PROTECTION,
        }

    # Databases
    DATABASE_HOST: str
    DATABASE_PORT: int
    DATABASE_NAME: str
    DATABASE_SECRET: DatabaseSecret
    DATABASE_STATEMENT_TIMEOUT_MS: int = 30_000  # 0 disables
    DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS: int = 120_000  # 0 disables
    DATABASE_APPLICATION_NAME: str = "funding-service"

    @property
    def SQLALCHEMY_ENGINES(self) -> dict[str, Any]:
        # Single source of truth for SQLAlchemy engine and DB connection configuration.
        return {
            "default": {
                "url": str(self.build_database_uri()),
                # Do a light-weight SELECT 1 on a connection before handing it out to a request to ensure it's still
                # valid and usable. Statement timeouts below may invalidate a connection and make it need recycling.
                "pool_pre_ping": True,
                # Close and replace any pooled connection older than 30 minutes, so connections don't live forever.
                "pool_recycle": 1800,
                "connect_args": {
                    # Disable psycopg's automatic server-side prepared statements.
                    "prepare_threshold": None,
                    # Label our sessions in pg_stat_activity so they can be told apart from other clients.
                    "application_name": self.DATABASE_APPLICATION_NAME,
                    # Postgres-side safety nets: cancel any single statement that runs too long, and kill any session
                    # that sits idle inside an open transaction (holding locks and blocking vacuum) for too long.
                    "options": (
                        f"-c statement_timeout={self.DATABASE_STATEMENT_TIMEOUT_MS} "
                        f"-c idle_in_transaction_session_timeout={self.DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS}"
                    ),
                },
            }
        }

    RECORD_SQLALCHEMY_QUERIES: bool = False

    # Redis-compatible cache
    CACHE_URL: str | None = None
    REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS: float = 1
    REDIS_SOCKET_TIMEOUT_SECONDS: float = 1
    SESSION_KEY_PREFIX: str = "funding-service:session:"
    SESSION_ANONYMOUS_LIFETIME_SECONDS: int = 15 * 60
    SESSION_ID_LENGTH: int = 32
    SESSION_PERMANENT: bool = False
    SESSION_REFRESH_EACH_REQUEST: bool = False
    SESSION_USE_SIGNER: bool = True

    # Logging
    LOG_LEVEL: LogLevels = "INFO"
    LOG_FORMATTER: LogFormats = "json"

    # Flask-DebugToolbar
    DEBUG_TB_ENABLED: bool = False
    DEBUG_TB_INTERCEPT_REDIRECTS: bool = False
    # We list these explicitly here so that we can disable ConfigVarsDebugPanel in pullpreview environments, where I
    # want another layer of safety against us showing sensitive configuration publicly.
    DEBUG_TB_PANELS: list[str] = [
        "flask_debugtoolbar.panels.versions.VersionDebugPanel",
        "flask_debugtoolbar.panels.timer.TimerDebugPanel",
        "flask_debugtoolbar.panels.headers.HeaderDebugPanel",
        "flask_debugtoolbar.panels.request_vars.RequestVarsDebugPanel",
        "flask_debugtoolbar.panels.config_vars.ConfigVarsDebugPanel",
        "flask_debugtoolbar.panels.template.TemplateDebugPanel",
        "flask_debugtoolbar.panels.sqlalchemy.SQLAlchemyDebugPanel",
        "flask_debugtoolbar.panels.logger.LoggingPanel",
        "flask_debugtoolbar.panels.route_list.RouteListDebugPanel",
        "flask_debugtoolbar.panels.profiler.ProfilerDebugPanel",
        "flask_debugtoolbar.panels.g.GDebugPanel",
    ]

    # GOV.UK Notify
    GOVUK_NOTIFY_DISABLE: bool = False
    GOVUK_NOTIFY_API_KEY: str
    GOVUK_NOTIFY_CALLBACK_TOKEN: str
    GOVUK_NOTIFY_SERVICE_ID: str = "239747da-5aa1-4fe0-85ab-39d0272ca5c8"  # needs to be kept in sync with the API key
    GOVUK_NOTIFY_MAGIC_LINK_TEMPLATE_ID: str = "1e5b3cce-99ea-4813-ab39-e52f578c88f6"
    GOVUK_NOTIFY_MEMBER_CONFIRMATION_TEMPLATE_ID: str = "49ba98c5-0573-4c77-8cb0-3baebe70ee86"
    GOVUK_NOTIFY_DELIVER_ORGANISATION_ADMIN_TEMPLATE_ID: str = "fd143e8b-c735-4e12-9eb5-1655724216d5"
    GOVUK_NOTIFY_DELIVER_ORGANISATION_MEMBER_TEMPLATE_ID: str = "fc85bd85-89bb-4bfc-87af-26e5cdc6cfed"
    GOVUK_NOTIFY_ACCESS_GRANT_TEAM_MEMBER_ADDED_TEMPLATE_ID: str = "8741f1bd-08b0-4bf3-a9d4-eff744e12350"
    GOVUK_NOTIFY_ACCESS_GRANT_TEAM_MEMBER_INVITED_TEMPLATE_ID: str = "ae3b6d9c-0e20-4510-84fb-d3406cf1e18c"
    GOVUK_NOTIFY_GRANT_RECIPIENT_REPORT_NOTIFICATION_TEMPLATE_ID: str = "4fc8d831-e241-4648-a8d3-04fb1bd9193e"
    GOVUK_NOTIFY_GRANT_RECIPIENT_MANAGED_MULTI_SUBMISSION_REPORT_NOTIFICATION_TEMPLATE_ID: str = (
        "ecf75d14-1aa2-4a85-b976-ac7501f2b276"
    )
    GOVUK_NOTIFY_GRANT_RECIPIENT_REPORT_DEADLINE_REMINDER_TEMPLATE_ID: str = "6e482561-e1dc-4d4d-8a9e-3b5ad8add968"
    GOVUK_NOTIFY_GRANT_RECIPIENT_MANAGED_MULTI_SUBMISSION_REPORT_DEADLINE_REMINDER_TEMPLATE_ID: str = (
        "41b41abe-5a86-4636-ac87-4eae23d5089f"
    )
    GOVUK_NOTIFY_GRANT_RECIPIENT_REPORT_PUBLIC_SIGN_UP_COMPETED_DEADLINE_REMINDER_TEMPLATE_ID: str = (
        "41836e80-8a72-4f94-ab00-ddcddba1ca30"
    )
    GOVUK_NOTIFY_GRANT_RECIPIENT_REPORT_OVERDUE_TEMPLATE_ID: str = "b11391b3-c589-48ae-a8a3-e2acaf951787"
    GOVUK_NOTIFY_GRANT_RECIPIENT_MANAGED_MULTI_SUBMISSION_REPORT_OVERDUE_TEMPLATE_ID: str = (
        "b91e2063-248a-4295-bdf3-09753bb1c030"
    )
    GOVUK_NOTIFY_GRANT_RECIPIENT_REPORT_CLOSED_TEMPLATE_ID: str = "b38d160d-800e-4b6a-b115-63ca7fc8975b"
    GOVUK_NOTIFY_GRANT_RECIPIENT_MANAGED_MULTI_SUBMISSION_REPORT_CLOSED_TEMPLATE_ID: str = (
        "409d1c36-6ba1-4b62-a312-227c3afd127e"
    )
    GOVUK_NOTIFY_ACCESS_SUBMISSION_SENT_FOR_CERTIFICATION_CONFIRMATION_TEMPLATE_ID: str = (
        "e78b9c68-5d45-40a1-8339-04fe7ffc8caa"
    )
    GOVUK_NOTIFY_ACCESS_SUBMISSION_READY_TO_CERTIFY_TEMPLATE_ID: str = "e511c0d0-2ac8-4ded-80a2-13b79023c5d5"
    GOVUK_NOTIFY_ACCESS_CERTIFIER_REPORT_DECLINED_TEMPLATE_ID: str = "1245cb41-5aec-4957-872c-6471657e57e6"
    GOVUK_NOTIFY_ACCESS_SUBMITTER_REPORT_DECLINED_TEMPLATE_ID: str = "791d1a61-c249-4752-9163-6cc81abf4ba9"
    GOVUK_NOTIFY_ACCESS_SUBMISSION_CERTIFICATION_SUBMISSION_CONFIRMATION_TEMPLATE_ID: str = (
        "a8ffd584-0899-40df-ba56-cba95b2db0de"
    )
    GOVUK_NOTIFY_ACCESS_SUBMISSION_REOPENED_TEMPLATE_ID: str = "ad07a53a-d930-4cb3-ad57-595a1c104e61"
    GOVUK_NOTIFY_CHANGES_REQUESTED_SUBMISSION_TEMPLATE_ID: str = "07c9df47-e33f-4d71-841c-673f1ca0d0a6"
    GOVUK_NOTIFY_SUBMISSION_WITH_CHANGES_NOTIFY_REQUESTER_TEMPLATE_ID: str = "8ee3b678-d69f-4f50-bcc2-87dcd6ad4d43"
    GOVUK_NOTIFY_ACCESS_TEAM_MEMBER_REMOVED_TEMPLATE_ID: str = "df45b766-9af8-4cde-a336-f84ea2e50542"
    GOVUK_NOTIFY_ACCESS_CONFIRM_PUBLIC_SIGN_UP_TEMPLATE_ID: str = "bede86cd-b956-4dad-8f28-17a797788811"
    GOVUK_NOTIFY_ACCESS_TEAM_MEMBER_INVITATION_TEMP_DELIVERY_FAILURE_ID: str = "8b7ad73b-e828-452a-9961-94c551c3dcbf"
    GOVUK_NOTIFY_ACCESS_TEAM_MEMBER_INVITATION_PERM_DELIVERY_FAILURE_ID: str = "f7ca8e85-f336-45c5-9295-23643c6167a5"
    GOVUK_NOTIFY_GRANT_EXPORT_TEMPLATE_ID: str = "580db095-420e-4690-a640-c0ebd9748a0b"

    # System user used as the acting user for automated audit events (e.g. permission removal
    # triggered by a GOV.UK Notify permanent-failure callback).
    SYSTEM_USER_EMAIL: str = "funding-service-notify@communities.gov.uk"
    SYSTEM_USER_NAME: str = "Funding Service System"

    FUNDING_SERVICE_INBOX_EMAIL: str = "FundingService@communities.gov.uk"

    ASSETS_VITE_BASE_URL: str = "http://localhost:5173"
    ASSETS_VITE_LIVE_ENABLED: bool = False

    # Azure Active Directory Config
    AZURE_AD_CLIENT_ID: str
    AZURE_AD_CLIENT_SECRET: str
    AZURE_AD_TENANT_ID: str
    AZURE_AD_BASE_URL: str = "https://login.microsoftonline.com/"

    # consumers|organizations|<tenant_id> - signifies the Azure AD tenant endpoint # noqa
    @property
    def AZURE_AD_AUTHORITY(self) -> str:
        return self.AZURE_AD_BASE_URL + self.AZURE_AD_TENANT_ID

    # You can find the proper permission names from this document
    # https://docs.microsoft.com/en-us/graph/permissions-reference
    MS_GRAPH_PERMISSIONS_SCOPE: list[str] = ["User.ReadBasic.All"]

    # Internal Domains
    INTERNAL_DOMAINS: tuple[str, ...]

    # Service Desk
    SERVICE_DESK_URL: str = "https://mhclgdigital.atlassian.net/servicedesk/customer/portal/5"
    ACCESS_SERVICE_DESK_URL: str = "https://mhclgdigital.atlassian.net/servicedesk/customer/portal/5/group/1344"
    ACCESS_SERVICE_DESK_ISSUE_ACCESSING_COLLECTION_URL: str = (
        "https://mhclgdigital.atlassian.net/servicedesk/customer/portal/5/group/1344/create/4274"
    )
    DELIVER_SERVICE_DESK_URL: str = "https://mhclgdigital.atlassian.net/servicedesk/customer/portal/5/group/1343"
    DELTA_SERVICE_DESK_URL: str = "https://mhclgdigital.atlassian.net/servicedesk/customer/portal/6/group/12"
    DELTA_S151_CSV_PATH_OR_KEY: str = "app/developers/data/s151-data.csv"

    # Feedback Surveys
    GRANT_RECIPIENT_ACCESS_GRANT_FUNDING_FEEDBACK_URL: str = "https://forms.cloud.microsoft/Pages/ResponsePage.aspx"
    GRANT_RECIPIENT_ACCESS_GRANT_FUNDING_FEEDBACK_URL_PREFILL: FeedbackSurveyPrefillConfig = {
        "ms_form_id": "EGg0v32c3kOociSi7zmVqIpdDApnKW5Ep4Er6o1SfUlUM0JHREJESllSME1JMDlOSlpVTTJRWUhYQi4u",
        "grant_field": "rff4944f75070455d89474e4c5e7ae49f",
        "organisation_field": "rf061255558f54a889e7450cab0b6c9f8",
        "collection_field": "r6cd02dbb2c8642eba2c831ac7c2a2dbf",
    }

    # Form rendering options
    ENHANCE_RADIOS_TO_AUTOCOMPLETE_AFTER_X_ITEMS: int = 20

    MAX_DATA_SOURCE_ITEMS_RADIOS: int = 300
    MAX_DATA_SOURCE_ITEMS_CHECKBOXES: int = 15

    # Max number of levels of nested groups
    MAX_NESTED_GROUP_LEVELS: int = 1

    # Grant setup
    GGIS_TEAM_EMAIL: str = "ggis@communities.gov.uk"
    PIPELINE_GRANTS_SCHEME_FORM_URL: str = "https://forms.office.com.mcas.ms/pages/responsepage.aspx?id=EGg0v32c3kOociSi7zmVqBUKhC0CqZtGmIj1YcYa53xUNTFRWkRXQ1ZJUEJMOTg1UllGWEpCNDQ4NSQlQCN0PWcu&route=shorturl"

    # External registries
    CHARITY_COMMISSION_URL: str = "https://register-of-charities.charitycommission.gov.uk/en/charity-search"
    SCOTTISH_CHARITY_REGULATOR_URL: str = "https://www.oscr.org.uk/about-charities/search-the-register/"
    CHARITY_COMMISSION_NI_URL: str = "https://www.charitycommissionni.org.uk/charity-search/"
    COMPANIES_HOUSE_URL: str = "https://find-and-update.company-information.service.gov.uk"
    COMPANIES_HOUSE_API_URL: str = "https://api.company-information.service.gov.uk"
    COMPANIES_HOUSE_API_KEY: str = ""
    COMPANIES_HOUSE_DISABLE: bool = False  # Disable CH API lookups; manual entry only
    COMPANIES_HOUSE_MIN_QUERY_LENGTH: int = 3
    COMPANIES_HOUSE_MAX_QUERY_LENGTH: int = 160  # maximum company name length for Companies House
    COMPANIES_HOUSE_SEARCH_ITEMS_PER_PAGE: int = 20
    COMPANIES_HOUSE_MAX_SEARCH_RESULTS: int = 1000  # Companies House returns 416 status code beyond this
    COMPANIES_HOUSE_REQUEST_TIMEOUT: tuple[float, float] = (5, 5)  # (connect + read timeout in seconds)

    PLATFORM_DEPARTMENT_ORGANISATION_CONFIG: dict[str, str] = {
        "name": "Ministry of Housing, Communities and Local Government",
        "external_id": "GB-GOV-27",
        "type": OrganisationType.CENTRAL_GOVERNMENT,
        "iati_id": "GB-GOV-27",
    }
    SEED_SYSTEM_DATA: bool = True
    GRANT_TEAM_RECIPIENT_LIST_SPREADSHEET: str = "https://mhclg.sharepoint.com/:x:/s/FundingServiceOnboarding/EVu_B9_W6OJKvjS8j-Xd_dABBQ0sPGB6vWLNLkoHfrHyHg?e=cG79Bd&nav=MTVfezAwMDAwMDAwLTAwMDEtMDAwMC0wMDAwLTAwMDAwMDAwMDAwMH0"

    # Collection setup
    QUESTION_DATA_TYPES_ALLOWED_FOR_MULTI_SUBMISSION_NAMES: set[QuestionDataType] = {
        QuestionDataType.TEXT_SINGLE_LINE,
        QuestionDataType.RADIOS,
    }

    # Google Analytics
    GOOGLE_TAG_MANAGER_ID: str = "GTM-T8XPM3NL"

    PLAYWRIGHT_BROWSERS_PATH: str | None = None

    # Jira data connector
    JIRA_DATA_CONNECTOR_API_TOKEN: str

    # GOV.UK Bank Holidays JSON API
    GOVUK_BANK_HOLIDAYS_API: str = "https://www.gov.uk/bank-holidays.json"

    SECURITY_TXT_REDIRECT_URL: str = "https://communities.gov.uk/.well-known/security.txt"

    @property
    def IS_PRODUCTION(self) -> bool:
        return self.FLASK_ENV == Environment.PROD


class LocalConfig(_SharedConfig):
    """
    Overrides / default configuration for local developer environments.
    """

    # Flask app
    FLASK_ENV: Environment = Environment.LOCAL
    SECRET_KEY: str = "unsafe"  # pragma: allowlist secret
    PROXY_FIX_PROTO: int = 0  # Unused: local dev serves via `flask run`, which never goes through wsgi.py/ProxyFix
    PROXY_FIX_HOST: int = 0
    PROXY_FIX_FOR: int = 0
    SERVER_NAME: str = "funding.communities.gov.localhost:8080"

    # The LocalConfig needs default values for these AZURE_AD variables so that the Check DB Migrations job
    # can run correctly in CI but these should be overwritten in your local .env file with real values
    # and setting AZURE_AD_BASE_URL to https://login.microsoftonline.com/ if you want to sign in with SSO locally

    # Azure Active Directory Config
    AZURE_AD_CLIENT_ID: str = "00000000-0000-0000-0000-000000000000"
    AZURE_AD_CLIENT_SECRET: str = "incorrect_value"
    AZURE_AD_TENANT_ID: str = "00000000-0000-0000-0000-000000000000"
    AZURE_AD_BASE_URL: str = "https://sso.communities.gov.localhost:4005/"

    # Talisman security settings
    TALISMAN_CONTENT_SECURITY_POLICY: dict[str, list[str]] = make_development_csp()

    # Our `record_sqlalchemy_queries` extension`
    RECORD_SQLALCHEMY_QUERIES: bool = True

    # Flask-DebugToolbar
    DEBUG_TB_ENABLED: bool = True

    # Logging
    LOG_FORMATTER: LogFormats = "plaintext"

    # GOV.UK Notify
    GOVUK_NOTIFY_DISABLE: bool = True  # By default; update in .env when you have a key.
    GOVUK_NOTIFY_API_KEY: str = "invalid-00000000-0000-0000-0000-000000000000-00000000-0000-0000-0000-000000000000"
    GOVUK_NOTIFY_CALLBACK_TOKEN: str = "local-use-secret"

    # Jira data connector
    JIRA_DATA_CONNECTOR_API_TOKEN: str = "insecure-local-token"  # pragma: allowlist secret

    # Internal Domains
    INTERNAL_DOMAINS: tuple[str, ...] = ("@communities.gov.uk", "@test.communities.gov.uk")

    ASSETS_VITE_LIVE_ENABLED: bool = True

    AWS_S3_BUCKET_NAME: str = "local-bucket"

    CACHE_URL: str | None = "redis://localhost:6379/0"


class UnitTestConfig(LocalConfig):
    """
    Overrides / default configuration for running unit tests.
    """

    # Flask app
    FLASK_ENV: Environment = Environment.UNIT_TEST
    WTF_CSRF_ENABLED: bool = False

    # Flask-DebugToolbar
    DEBUG_TB_ENABLED: bool = False

    # GOV.UK Notify
    GOVUK_NOTIFY_DISABLE: bool = False  # We want to test the real code paths

    COMPANIES_HOUSE_API_KEY: str = "test-companies-house-key"

    SEED_SYSTEM_DATA: bool = False

    AWS_S3_BUCKET_NAME: str = "test-bucket"

    CACHE_URL: str | None = None


class DevConfig(_SharedConfig):
    """
    Overrides / default configuration for our deployed 'dev' environment
    """

    # Flask app
    FLASK_ENV: Environment = Environment.DEV
    DEBUG_TB_ENABLED: bool = False

    PLAYWRIGHT_BROWSERS_PATH: str | None = "ms-playwright-pdf"


class PullPreviewConfig(_SharedConfig):
    """
    Overrides / default configuration for our PR PullPreview environments
    """

    # Flask app
    FLASK_ENV: Environment = Environment.DEV
    DEBUG_TB_ENABLED: bool = False
    PROXY_FIX_PROTO: int = 1
    PROXY_FIX_HOST: int = 1
    PROXY_FIX_FOR: int = 1  # Caddy is the only proxy, appending one hop to X-Forwarded-For

    # Azure Active Directory Config
    # NB - this won't allow SSO to work yet on pull-previews, but will at least allow pull preview envs to start up
    # correctly and magic link sign-in to be used until we can integrate the SSO stub server to work with pull preview.
    AZURE_AD_CLIENT_ID: str = "00000000-0000-0000-0000-000000000000"
    AZURE_AD_CLIENT_SECRET: str = "incorrect_value"
    AZURE_AD_TENANT_ID: str = "00000000-0000-0000-0000-000000000000"
    AZURE_AD_BASE_URL: str = os.getenv("AZURE_AD_BASE_URL", "https://sso.communities.gov.localhost:4005/")

    # Talisman security settings
    TALISMAN_CONTENT_SECURITY_POLICY: dict[str, list[str]] = make_development_csp()


class TestConfig(_SharedConfig):
    """
    Overrides / default configuration for our deployed 'test' environment
    """

    # Flask app
    FLASK_ENV: Environment = Environment.TEST

    PLAYWRIGHT_BROWSERS_PATH: str | None = "ms-playwright-pdf"


class ProdConfig(_SharedConfig):
    """
    Overrides / default configuration for our deployed 'prod' environment
    """

    # Flask app
    FLASK_ENV: Environment = Environment.PROD

    PLAYWRIGHT_BROWSERS_PATH: str | None = "ms-playwright-pdf"


def get_settings() -> _SharedConfig:
    environment = os.getenv("FLASK_ENV", Environment.PROD.value)
    match Environment(environment):
        case Environment.UNIT_TEST:
            return UnitTestConfig()
        case Environment.LOCAL:
            return LocalConfig()
        case Environment.DEV:
            return DevConfig()
        case Environment.PULLPREVIEW:
            return PullPreviewConfig()
        case Environment.TEST:
            return TestConfig()
        case Environment.PROD:
            return ProdConfig()

    raise ValueError(f"Unknown environment: {environment}")
