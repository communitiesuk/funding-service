import pytest

from app.common.security.utils import sanitise_redirect_url


class TestSanitiseRedirectURL:
    @pytest.mark.parametrize(
        "url, expected_url",
        (
            ("/", "/"),
            ("/blah/blah", "/blah/blah"),
            ("http://funding.communities.gov.localhost:8080/blah", "/blah"),
            ("mailto://funding.communities.gov.localhost:8080/blah", "/"),
            ("http://bad.domain.localhost:8080/blah", "/"),
            ("http://[", "/"),
            ("//blah", "/"),
            ("///blah", "/blah"),
            (r"\example.org/path", "/"),
            (
                "https://funding.communities.gov.localhost:8080//funding.communities.gov.localhost:8080//example.org/",
                "/",
            ),
            ("/blah?query=param", "/blah?query=param"),
        ),
    )
    def test_redirect_sanitisation(self, app, url, expected_url):
        with app.test_request_context("/", headers={"Host": "funding.communities.gov.localhost:8080"}):
            assert sanitise_redirect_url(url) == expected_url

    def test_same_host_double_slash_path_is_not_a_scheme_relative_redirect(self, app):
        with app.test_request_context("/", headers={"Host": "funding.communities.gov.uk"}):
            assert (
                sanitise_redirect_url("https://funding.communities.gov.uk//funding.communities.gov.uk//example.org/")
                == "/"
            )
