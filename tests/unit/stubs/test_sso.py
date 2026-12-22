import pytest
from bs4 import BeautifulSoup
from flask.testing import FlaskClient

from stubs.sso import create_sso_stub_app
from tests.utils import get_h1_text

AUTHORIZE_URL = "/test-tenant/oauth2/v2.0/authorize"
AUTHORIZE_ARGS = {
    "state": "test-state",
    "nonce": "test-nonce",
    "redirect_uri": "https://funding.communities.gov.localhost:8080/sso/get-token",
}


@pytest.fixture(scope="module")
def sso_stub_client() -> FlaskClient:
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("ASSETS_VITE_LIVE_ENABLED", "true")
        sso_stub_app = create_sso_stub_app()
    stub_templates = sso_stub_app.jinja_env.list_templates(
        filter_func=lambda name: name.startswith(("sso/", "govuk_frontend_jinja/", "govuk_frontend_wtf/"))
    )
    for template_name in stub_templates:
        sso_stub_app.jinja_env.get_template(template_name)
    return sso_stub_app.test_client()


class TestAuthorize:
    def test_shows_the_sign_in_form_when_asked_to_post_the_response_back(self, sso_stub_client):
        response = sso_stub_client.get(AUTHORIZE_URL, query_string={**AUTHORIZE_ARGS, "response_mode": "form_post"})

        assert response.status_code == 200
        assert get_h1_text(BeautifulSoup(response.data, "html.parser")) == "Local SSO Stub Login"

    @pytest.mark.parametrize("response_mode", ["query", "fragment", None])
    def test_refuses_other_response_modes(self, sso_stub_client, response_mode):
        query_string = {**AUTHORIZE_ARGS, "response_mode": response_mode} if response_mode else AUTHORIZE_ARGS

        get_response = sso_stub_client.get(AUTHORIZE_URL, query_string=query_string)
        post_response = sso_stub_client.post(AUTHORIZE_URL, query_string=query_string)

        assert get_response.status_code == 400
        assert post_response.status_code == 400
