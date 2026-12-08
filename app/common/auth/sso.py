from collections.abc import Mapping
from typing import Any

import msal
from flask import current_app, url_for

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


def get_auth_response(source: Mapping[str, str]) -> dict[str, str]:
    return {field: source[field] for field in MSAL_AUTH_RESPONSE_FIELDS if field in source}


def get_auth_response_rejection_reason(flow: Mapping[str, Any], auth_response: Mapping[str, str]) -> str | None:
    # These are the client-side checks MSAL makes in `acquire_token_by_auth_code_flow`. We make them ourselves rather
    # than catch the ValueError MSAL raises for them, because MSAL raises the same exception type for server-side
    # failures that we want to hear about. It also means a junk request never makes us build an MSAL app, which fetches
    # authority metadata from Entra ID.
    flow_state = flow.get("state")
    if not flow_state:
        return "no sign-in in progress"
    if auth_response.get("state") != flow_state:
        return "state does not match the sign-in in progress"
    if not auth_response.get("code") and not auth_response.get("error"):
        return "neither a code nor an error"
    return None
