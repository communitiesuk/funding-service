from typing import Any

import msal
from flask import current_app, request, url_for

# Known error codes that can be returned when we build an MSAL app that we want to handle
MSAL_ERROR_AUTHORIZATION_CODE_WAS_ALREADY_REDEEMED = 54005

# The parts of an authorisation response that MSAL reads when it completes the auth code flow. These are the only
# values we take from what gets POSTed to the SSO callback; anything else is dropped.
MSAL_AUTH_RESPONSE_FIELDS = ("code", "state", "client_info", "error", "error_description", "error_uri")


def build_msal_app(
    cache: msal.TokenCache | None = None, authority: str | None = None
) -> msal.ConfidentialClientApplication:
    return msal.ConfidentialClientApplication(
        current_app.config["AZURE_AD_CLIENT_ID"],
        authority=authority or current_app.config["AZURE_AD_AUTHORITY"],
        client_credential=current_app.config["AZURE_AD_CLIENT_SECRET"],
        token_cache=cache,
        instance_discovery=False,
    )


def build_auth_code_flow(authority: str | None = None, scopes: list[str] | None = None) -> dict[str, Any]:
    # `form_post` keeps the authorisation code out of the URL (and so out of browser history and access logs): Entra ID
    # POSTs it to the redirect URI instead. See `auth.sso_get_token` for how that POST is handled.
    auth_code_flow: dict[str, Any] = build_msal_app(authority=authority).initiate_auth_code_flow(
        scopes or [], redirect_uri=url_for("auth.sso_get_token", _external=True), response_mode="form_post"
    )
    return auth_code_flow


def get_auth_response_from_form() -> dict[str, str]:
    return {field: request.form[field] for field in MSAL_AUTH_RESPONSE_FIELDS if field in request.form}
