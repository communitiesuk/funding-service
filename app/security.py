from flask import Blueprint, current_app, redirect
from flask.typing import ResponseReturnValue

security_blueprint = Blueprint(name="security", import_name=__name__)


@security_blueprint.route("/.well-known/security.txt")
def security_txt() -> ResponseReturnValue:
    return redirect(current_app.config["SECURITY_TXT_REDIRECT_URL"], code=308)
