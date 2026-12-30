from uuid import UUID

from flask import current_app, jsonify
from flask.typing import ResponseReturnValue

from app.common.auth.authorisation_helper import AccessRefused, AuthorisationHelper, authorise
from app.common.data.interfaces.collections import get_collection
from app.common.data.interfaces.user import get_current_user
from app.common.expressions.references import InterpolationStatement
from app.common.helpers.collections import SubmissionHelper
from app.deliver_grant_funding.helpers import preview_guidance_response
from app.deliver_grant_funding.routes.api import deliver_grant_funding_api_blueprint
from app.deliver_grant_funding.types import PreviewGuidanceUnauthorisedResponse


@deliver_grant_funding_api_blueprint.post("/<uuid:collection_id>/preview-guidance")
def preview_guidance(collection_id: UUID) -> ResponseReturnValue:
    """
    This endpoint takes some arbitrary guidance and returns HTML suitable for inserting into the DOM by our
    ajax-markdown-preview component. Our markdown converter will escape user input, and our interpolator will then
    insert highlighting spans into that escaped HTML to provide both safety from user input injection vulnerabilities,
    and highlighting of data references.
    """
    user = get_current_user()
    # Not signed in is an authentication failure rather than an authorisation refusal, so it is not logged as one
    if not user.is_authenticated:
        return jsonify(PreviewGuidanceUnauthorisedResponse().model_dump(mode="json")), 401

    try:
        authorise(AuthorisationHelper.is_deliver_grant_funding_user, user)
        collection = get_collection(collection_id)
        authorise(AuthorisationHelper.is_deliver_grant_member, collection.grant_id, user)
    except AccessRefused:
        return jsonify(PreviewGuidanceUnauthorisedResponse().model_dump(mode="json")), 401

    interpolate = SubmissionHelper.get_interpolator(collection)

    def convert_guidance(guidance: str) -> str:
        # NOTE: `interpolate(with_interpolation_highlighting=True)` returns HTML that must be known-good
        #       (ie escaped) suitable for inserting straight into the DOM.
        return interpolate(
            InterpolationStatement(current_app.extensions["govuk_markdown"].convert(guidance)),
            with_interpolation_highlighting=True,
        )

    return preview_guidance_response(convert_guidance)
