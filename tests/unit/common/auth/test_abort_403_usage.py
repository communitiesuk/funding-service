import ast
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).parents[4] / "app"

# One entry per `abort(403)` call, so a function with two calls is listed twice
ALLOWED_ABORT_403_SITES = [
    "app/common/auth/decorators.py::submission_is_visible.decorator.wrapped",
    "app/common/auth/decorators.py::submission_is_visible.decorator.wrapped",
    "app/deliver_grant_funding/admin/mixins.py::_FlaskAdminAccessibleMixin.inaccessible_callback",
    "app/deliver_grant_funding/routes/collections.py::change_form_name",
    "app/deliver_grant_funding/routes/collections.py::collection_settings",
    "app/deliver_grant_funding/routes/collections.py::list_section_questions",
    "app/deliver_grant_funding/routes/grant_details.py::grant_change_name",
    "app/deliver_grant_funding/routes/pre_award.py::list_pre_award_forms",
    "app/deliver_grant_funding/routes/reports.py::list_reports",
]


class _Abort403Finder(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.enclosing: list[str] = []
        self.sites: list[str] = []

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.enclosing.append(node.name)
        self.generic_visit(node)
        self.enclosing.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_Call(self, node: ast.Call) -> None:
        function_name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if (
            function_name == "abort"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == 403
        ):
            self.sites.append(f"{self.relative_path}::{'.'.join(self.enclosing)}")
        self.generic_visit(node)


@pytest.mark.fail_slow("1s")
def test_abort_403_is_only_used_for_resource_state_rules():
    sites = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        finder = _Abort403Finder(str(path.relative_to(APP_ROOT.parent)))
        finder.visit(ast.parse(path.read_text(), filename=str(path)))
        sites.extend(finder.sites)

    assert sorted(sites) == sorted(ALLOWED_ABORT_403_SITES), (
        "`abort(403)` is reserved for refusals based on the state of a resource (eg a live grant or submission). "
        "For a check on what the user may do, use `authorise(AuthorisationHelper.<check>, ...)`, which logs the "
        "refusal and raises `AccessRefused` (a 403 unless caught); add a check to `AuthorisationHelper` if none fits. "
        "If this really is a state-based 403, add it to `ALLOWED_ABORT_403_SITES`."
    )
