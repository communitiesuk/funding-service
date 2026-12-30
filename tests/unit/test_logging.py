import contextvars
import json
import logging
import sys
import uuid
import warnings
from collections.abc import Iterator
from contextlib import closing
from logging.config import DictConfigurator
from typing import Any

import click
import pytest
import sentry_sdk
from flask_wtf import FlaskForm
from pydantic import ValidationError
from sentry_sdk.integrations.logging import LoggingIntegration

from app.common.collections.forms import build_question_form
from app.common.data.types import QuestionDataType
from app.common.expressions import ExpressionContext
from app.config import UnitTestConfig
from app.logging import (
    ContextualLevelFilter,
    CorrelatingClickCLIContext,
    CorrelationMiddleware,
    JSONFormatter,
    PlaintextFormatter,
    correlation,
    get_default_logging_config,
    parse_request_size,
)
from app.logging.correlation import ContextType, CorrelationContext, get_current_context, get_record_correlation
from app.logging.security import OneCsrfFailurePerRequestFilter, SecurityEvent, log_security_event
from app.logging.unlogged import UNLOGGED_PATHS
from tests.utils import build_db_config

ALB_ROOT = "1-5759e988-bd862e3fe1be46a994272793"


def _make_record(
    level: int = logging.INFO, msg: str = "test message", name: str = "app.tests", **extra: object
) -> logging.LogRecord:
    return logging.getLogger(name).makeRecord(name, level, __file__, 1, msg, None, None, extra=extra or None)


def _isolation_scope_tags() -> dict[str, str]:
    return dict(sentry_sdk.get_isolation_scope()._tags)


class TestParseAlbTraceId:
    @pytest.mark.parametrize(
        "header",
        [
            f"Root={ALB_ROOT}",
            f"Self=1-67891234-12456789abcdef012345678;Root={ALB_ROOT};Sampled=1",
            f"Root={ALB_ROOT};Parent=53995c3f42cd8ad8",
        ],
    )
    def test_extracts_root_segment(self, header):
        assert correlation.parse_alb_trace_id(header) == ALB_ROOT

    @pytest.mark.parametrize(
        "header",
        [
            None,
            "",
            "Root=not-a-trace-id",
            f"Root={ALB_ROOT}\nforged log line",
            f"Root={ALB_ROOT.upper()}",
            f"Self={ALB_ROOT}",
        ],
    )
    def test_rejects_anything_not_in_strict_format(self, header):
        assert correlation.parse_alb_trace_id(header) is None


class TestParseCloudfrontRequestId:
    def test_accepts_cloudfront_style_id(self):
        cf_id = "q5YRu6QDBnyZ3_rTFqUJyJr6HlbLWUqG0bnGLkEvTq-dg8PyQsKZ_w=="
        assert correlation.parse_cloudfront_request_id(cf_id) == cf_id

    @pytest.mark.parametrize("header", [None, "", "a" * 129, "abc def", "abc\ndef", 'abc"def'])
    def test_rejects_unsafe_values(self, header):
        assert correlation.parse_cloudfront_request_id(header) is None


class TestLogRecordCorrelation:
    def test_records_outside_a_unit_of_work_have_no_correlation_fields(self):
        assert get_record_correlation(_make_record()) == {}

    def test_unforked_sentry_scope_is_cleaned_up_on_exit(self):
        user_id = str(uuid.uuid4())
        context = CorrelationContext(context_type=ContextType.REQUEST, user_id=user_id)

        with correlation._enter(context, fork_sentry_scope=False):
            scope_inside = sentry_sdk.get_isolation_scope()
            tags_inside = dict(scope_inside._tags)
            attributes_inside = dict(scope_inside._attributes)
            user_inside = scope_inside._user
        scope_after = sentry_sdk.get_isolation_scope()

        assert tags_inside["context_type"] == attributes_inside["context_type"] == "request"
        assert tags_inside["user_id"] == attributes_inside["user_id"] == user_id
        assert user_inside == {"id": user_id}
        assert "context_type" not in scope_after._tags
        assert "context_type" not in scope_after._attributes
        assert "user_id" not in scope_after._tags
        assert "user_id" not in scope_after._attributes
        assert scope_after._user is None

    def test_request_context_binds_method_and_path_from_the_environ(self):
        with correlation.request_context(
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"},
            alb_trace_id=None,
            cloudfront_request_id=None,
            debug_logging=False,
        ) as context:
            assert context.method == "GET"
            assert context.path == "/test-path"

    def test_records_snapshot_the_current_unit_of_work(self):
        with correlation.cli_context("flask test-command"):
            trace_id = correlation.get_log_fields()["trace_id"]
            record = _make_record()

        fields = get_record_correlation(record)
        assert fields["context_type"] == "cli"
        assert fields["trace_id"] == trace_id
        assert fields["cli_command"] == "flask test-command"
        assert len(fields["trace_id"]) == 32
        assert len(fields["span_id"]) == 16

    def test_context_is_reset_after_the_unit_of_work_exits(self):
        with correlation.cli_context("flask test-command"):
            pass

        assert get_current_context() is None

    def test_each_unit_of_work_gets_its_own_sentry_trace(self):
        with correlation.cli_context("flask first"):
            first = get_record_correlation(_make_record())
        with correlation.cli_context("flask second"):
            second = get_record_correlation(_make_record())

        assert first["trace_id"] != second["trace_id"]

    def test_lines_of_one_cli_run_share_its_trace_id(self):
        with correlation.cli_context("flask test-command"):
            trace_id = correlation.get_log_fields()["trace_id"]
            first = get_record_correlation(_make_record())
            second = get_record_correlation(_make_record())

        assert len(trace_id) == 32
        assert set(trace_id) <= set("0123456789abcdef")
        assert first["trace_id"] == second["trace_id"] == trace_id

    def test_bind_changes_fields_until_the_unit_of_work_exits(self):
        user_id = str(uuid.uuid4())
        with correlation.cli_context("flask test-command"):
            correlation.bind(user_id=user_id)
            bound = get_record_correlation(_make_record())
        with correlation.cli_context("flask test-command"):
            after = get_record_correlation(_make_record())

        assert bound["user_id"] == user_id
        assert "user_id" not in after


class TestContextualLevelFilter:
    def test_applies_configured_level_by_default(self):
        level_filter = ContextualLevelFilter("INFO")

        assert level_filter.filter(_make_record(logging.INFO)) is True
        assert level_filter.filter(_make_record(logging.DEBUG)) is False

    def test_allows_debug_records_when_unit_of_work_has_debug_logging(self):
        level_filter = ContextualLevelFilter("INFO")

        with correlation.request_context({}, alb_trace_id=None, cloudfront_request_id=None, debug_logging=True):
            debug_record = _make_record(logging.DEBUG)

        assert level_filter.filter(debug_record) is True


class TestFormatters:
    def test_json_formatter_emits_flat_correlation_fields(self):
        with correlation.request_context(
            {"REQUEST_METHOD": "GET"}, alb_trace_id=ALB_ROOT, cloudfront_request_id=None, debug_logging=False
        ):
            trace_id = correlation.get_log_fields()["trace_id"]
            record = _make_record(status=200)

        output = json.loads(JSONFormatter().format(record))

        assert output["message"] == "test message"
        assert output["level"] == "INFO"
        assert output["logger"] == "app.tests"
        assert output["log_type"] == "application"
        assert output["status"] == 200
        assert output["context_type"] == "request"
        assert output["trace_id"] == trace_id
        assert output["alb_trace_id"] == ALB_ROOT
        assert output["method"] == "GET"
        assert output["timestamp"].endswith("+00:00")
        assert isinstance(output["thread"], str)
        assert "_correlation" not in output

    def test_json_formatter_correlation_fields_win_over_extra(self):
        with correlation.request_context(
            {"REQUEST_METHOD": "GET"}, alb_trace_id=None, cloudfront_request_id=None, debug_logging=False
        ):
            trace_id = correlation.get_log_fields()["trace_id"]
            record = _make_record(trace_id="spoofed")

        output = json.loads(JSONFormatter().format(record))

        assert output["trace_id"] == trace_id

    @pytest.mark.parametrize("full_context", [False, True])
    def test_plaintext_formatter_without_context_is_unchanged(self, full_context):
        output = PlaintextFormatter("%(levelname)s - %(message)s", full_context=full_context).format(_make_record())

        assert output == "INFO - test message"

    def test_concise_plaintext_formatter_appends_only_a_short_request_tag(self):
        with correlation.request_context(
            {"REQUEST_METHOD": "GET"}, alb_trace_id=ALB_ROOT, cloudfront_request_id=None, debug_logging=False
        ):
            trace_id = correlation.get_log_fields()["trace_id"]
            record = _make_record()

        output = PlaintextFormatter("%(levelname)s - %(message)s").format(record)

        assert output == f"INFO - test message [{trace_id[:8]}]"

    def test_full_plaintext_formatter_shows_every_correlation_field(self):
        with correlation.request_context(
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"},
            alb_trace_id=ALB_ROOT,
            cloudfront_request_id=None,
            debug_logging=False,
        ):
            trace_id = correlation.get_log_fields()["trace_id"]
            record = _make_record()

        output = PlaintextFormatter("%(asctime)s %(levelname)s - %(message)s", full_context=True).format(record)

        assert "INFO - test message [context_type=request " in output
        assert f"trace_id={trace_id}" in output
        assert "method=GET" in output
        assert "path=/test-path" in output
        assert f"alb_trace_id={ALB_ROOT}" in output
        assert output.endswith("]")


class TestLogFormatterConfig:
    @pytest.fixture(autouse=True)
    def _database_environment(self, monkeypatch):
        for name, value in build_db_config(None).items():
            monkeypatch.setenv(name, value)

    def test_plaintext_full_is_accepted_by_the_config(self, monkeypatch):
        monkeypatch.setenv("LOG_FORMATTER", "plaintext-full")

        assert UnitTestConfig().LOG_FORMATTER == "plaintext-full"

    def test_unknown_log_formatter_is_rejected_by_the_config(self, monkeypatch):
        monkeypatch.setenv("LOG_FORMATTER", "not-a-formatter")

        with pytest.raises(ValidationError, match="LOG_FORMATTER"):
            UnitTestConfig()

    @pytest.mark.parametrize("log_formatter, expected_full_context", [("plaintext", False), ("plaintext-full", True)])
    def test_plaintext_log_formatter_selects_the_matching_variant(
        self, app, monkeypatch, log_formatter, expected_full_context
    ):
        monkeypatch.setitem(app.config, "LOG_FORMATTER", log_formatter)
        log_config = get_default_logging_config(app)

        formatter_name = log_config["handlers"]["default"]["formatter"]
        formatter = DictConfigurator(log_config).configure_formatter(log_config["formatters"][formatter_name])

        assert isinstance(formatter, PlaintextFormatter)
        assert formatter.full_context is expected_full_context


class TestCliContext:
    def test_app_context_pushed_by_a_cli_command_enters_a_cli_unit_of_work(self, app):
        command = click.Command("test-command")

        with click.Context(command, info_name="test-command"):
            with app.app_context():
                context = get_current_context()
            still_active = get_current_context()
        after = get_current_context()

        assert context is not None
        assert context.context_type is ContextType.CLI
        assert context.cli_command == "test-command"
        assert still_active is context
        assert after is None

    def test_cli_command_is_refined_once_the_subcommand_is_resolved(self, app):
        db_group = click.Group("db")
        upgrade_command = click.Command("upgrade")

        with click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            context_during_app_creation = get_current_context()
            trace_id_during_app_creation = correlation.get_log_fields()["trace_id"]
            with (
                CorrelatingClickCLIContext(db_group, info_name="db", parent=root_ctx) as db_ctx,
                CorrelatingClickCLIContext(upgrade_command, info_name="upgrade", parent=db_ctx),
            ):
                fields = get_record_correlation(_make_record())
                tags = _isolation_scope_tags()

        assert context_during_app_creation is not None
        assert context_during_app_creation.cli_command == "flask"
        assert fields["cli_command"] == tags["cli_command"] == "flask db upgrade"
        assert fields["trace_id"] == trace_id_during_app_creation

    def test_refined_cli_command_is_kept_after_the_subcommand_context_exits(self, app):
        db_group = click.Group("db")
        upgrade_command = click.Command("upgrade")

        with click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            with (
                CorrelatingClickCLIContext(db_group, info_name="db", parent=root_ctx) as db_ctx,
                CorrelatingClickCLIContext(upgrade_command, info_name="upgrade", parent=db_ctx),
            ):
                _make_record()
            fields = get_record_correlation(_make_record())
            tags = _isolation_scope_tags()

        assert fields["cli_command"] == tags["cli_command"] == "flask db upgrade"

    def test_create_app_makes_every_cli_command_use_correlating_contexts(self, app):
        db_group = app.cli.commands["db"]
        developers_group = app.cli.commands["developers"]
        assert isinstance(db_group, click.Group)
        assert isinstance(developers_group, click.Group)

        assert db_group.context_class is CorrelatingClickCLIContext
        assert db_group.commands["upgrade"].context_class is CorrelatingClickCLIContext
        assert developers_group.context_class is CorrelatingClickCLIContext
        assert developers_group.commands["seed-grants"].context_class is CorrelatingClickCLIContext

    def test_no_cli_unit_of_work_without_a_click_context(self, app):
        with app.app_context():
            assert get_current_context() is None

    def _cli_finish_records(self, caplog) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.name == "app.cli"]

    def test_normal_exit_logs_command_finished(self, app, caplog):
        with click.Context(click.Group("flask"), info_name="flask"):
            with app.app_context():
                context = get_current_context()
                trace_id = correlation.get_log_fields()["trace_id"]

        (record,) = self._cli_finish_records(caplog)
        fields = get_record_correlation(record)
        assert context is not None
        assert record.levelno == logging.INFO
        assert record.getMessage().startswith("Command finished flask in ")
        assert record.exit_code == 0
        assert isinstance(record.duration_ms, float)
        assert fields["context_type"] == "cli"
        assert fields["trace_id"] == trace_id

    def test_exit_with_code_zero_logs_command_finished(self, app, caplog):
        with pytest.raises(click.exceptions.Exit), click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            raise click.exceptions.Exit(0)

        (record,) = self._cli_finish_records(caplog)
        assert record.levelno == logging.INFO
        assert record.getMessage().startswith("Command finished flask in ")
        assert record.exit_code == 0

    @pytest.mark.parametrize(
        "exception, expected_exit_code",
        [
            (click.exceptions.Exit(3), 3),
            (SystemExit(1), 1),
            (SystemExit("test failure message"), 1),
            (click.ClickException("bad"), 1),
        ],
    )
    def test_non_zero_exit_logs_a_warning_with_the_exit_code(self, app, caplog, exception, expected_exit_code):
        with pytest.raises(type(exception)), click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            raise exception

        (record,) = self._cli_finish_records(caplog)
        assert record.levelno == logging.WARNING
        assert record.getMessage().startswith(f"Command finished flask with exit code {expected_exit_code} in ")
        assert record.exit_code == expected_exit_code

    def test_system_exit_with_code_zero_logs_at_info(self, app, caplog):
        with pytest.raises(SystemExit), click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            raise SystemExit(0)

        (record,) = self._cli_finish_records(caplog)
        assert record.levelno == logging.INFO
        assert record.exit_code == 0

    def test_unexpected_exception_logs_command_failed_and_propagates(self, app, caplog):
        error = RuntimeError("boom")

        with (
            pytest.raises(RuntimeError) as exc_info,
            click.Context(click.Group("flask"), info_name="flask") as root_ctx,
        ):
            root_ctx.with_resource(app.app_context())
            raise error

        (record,) = self._cli_finish_records(caplog)
        assert exc_info.value is error
        assert record.levelno == logging.ERROR
        assert record.getMessage().startswith("Command failed flask in ")
        assert record.exc_info is not None
        assert record.exc_info[0] is RuntimeError
        assert record.exit_code == 1
        assert get_record_correlation(record)["context_type"] == "cli"

    def test_finish_line_uses_the_refined_cli_command(self, app, caplog):
        db_group = click.Group("db")
        upgrade_command = click.Command("upgrade")

        with click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())
            with (
                CorrelatingClickCLIContext(db_group, info_name="db", parent=root_ctx) as db_ctx,
                CorrelatingClickCLIContext(upgrade_command, info_name="upgrade", parent=db_ctx),
            ):
                pass

        (record,) = self._cli_finish_records(caplog)
        assert record.getMessage().startswith("Command finished flask db upgrade in ")
        assert get_record_correlation(record)["cli_command"] == "flask db upgrade"

    def test_unit_of_work_is_exited_after_the_finish_line(self, app, caplog):
        with click.Context(click.Group("flask"), info_name="flask") as root_ctx:
            root_ctx.with_resource(app.app_context())

        assert len(self._cli_finish_records(caplog)) == 1
        assert get_current_context() is None


class TestUnloggedPaths:
    def test_every_unlogged_path_is_a_real_route(self, app):
        url_adapter = app.url_map.bind("localhost")

        for path in UNLOGGED_PATHS:
            url_adapter.match(path)


class TestWarningsCapture:
    def test_py_warnings_logger_is_routed_through_the_app_handlers(self, app):
        py_warnings_logger = logging.getLogger("py.warnings")

        assert all(handler in py_warnings_logger.handlers for handler in app.logger.handlers)
        assert py_warnings_logger.level == logging.WARNING
        assert py_warnings_logger.propagate is False

    def test_warnings_are_logged_to_the_py_warnings_logger(self, app, caplog):
        with caplog.at_level(logging.WARNING, logger="py.warnings"), warnings.catch_warnings():
            warnings.simplefilter("default")
            logging.captureWarnings(False)
            logging.captureWarnings(True)
            warnings.warn("test warning", stacklevel=1)

        assert any(record.name == "py.warnings" and "test warning" in record.getMessage() for record in caplog.records)


class TestSecurityEvents:
    @staticmethod
    def _security_handler() -> logging.Handler:
        # Look the handler up by its configured name: pytest also attaches its capture handlers to loggers that don't
        # propagate
        [handler] = [handler for handler in logging.getLogger("app.security").handlers if handler.name == "security"]
        return handler

    @staticmethod
    def _security_records(emit_spy: Any) -> list[logging.LogRecord]:
        return [record for (record,), _ in emit_spy.call_args_list]

    def test_security_logger_has_its_own_handler_without_the_log_level_filter(self, app):
        handler = self._security_handler()

        assert handler not in app.logger.handlers
        assert logging.getLogger("app.security").propagate is False
        assert not any(isinstance(log_filter, ContextualLevelFilter) for log_filter in handler.filters)

    def test_logs_the_event_reason_and_fields_from_the_caller(self, app, mocker):
        emit_spy = mocker.spy(self._security_handler(), "emit")

        log_security_event(
            SecurityEvent.AUTHZ_FAIL,
            reason="is_platform_admin",
            grant_id="a-grant-id",
        )

        [record] = self._security_records(emit_spy)
        assert record.levelno == logging.WARNING
        assert record.getMessage() == "authz_fail: is_platform_admin"
        assert (record.event, record.reason, record.grant_id) == (
            "authz_fail",
            "is_platform_admin",
            "a-grant-id",
        )
        assert record.funcName == "test_logs_the_event_reason_and_fields_from_the_caller"

    def test_carries_the_correlation_fields(self, app, mocker):
        emit_spy = mocker.spy(self._security_handler(), "emit")

        with correlation.request_context(
            {"REQUEST_METHOD": "GET"},
            alb_trace_id=None,
            cloudfront_request_id=None,
            debug_logging=False,
        ):
            trace_id = correlation.get_log_fields()["trace_id"]
            log_security_event(SecurityEvent.AUTHZ_FAIL, reason="is_platform_admin")

        [record] = self._security_records(emit_spy)
        assert get_record_correlation(record)["trace_id"] == trace_id

    def test_event_names_and_json_keys_match_the_cloudwatch_filters(self, app, mocker):
        # CloudWatch metric filters and Log Alarms in the infrastructure repo match on these exact values. Renaming one
        # here silently stops an alarm matching, so change the filters in the same release.
        assert {event.value for event in SecurityEvent} == {
            "authz_fail",
            "csrf_fail",
        }

        emit_spy = mocker.spy(self._security_handler(), "emit")
        with correlation.request_context(
            {"REQUEST_METHOD": "GET"},
            alb_trace_id=None,
            cloudfront_request_id=None,
            debug_logging=False,
        ):
            log_security_event(
                SecurityEvent.AUTHZ_FAIL,
                reason="is_platform_admin",
                grant_id="a-grant-id",
            )

        [record] = self._security_records(emit_spy)
        output = json.loads(JSONFormatter().format(record))
        assert (
            output["logger"],
            output["event"],
            output["reason"],
            output["grant_id"],
        ) == (
            "app.security",
            "authz_fail",
            "is_platform_admin",
            "a-grant-id",
        )
        # `user_id` is also a correlation field, but only once someone has signed in
        assert {"trace_id", "timestamp", "level"} <= output.keys()

    def test_csrf_failure_is_recorded_as_a_csrf_fail_event(self, app, mocker):
        class CsrfForm(FlaskForm):
            class Meta:
                csrf = True

        emit_spy = mocker.spy(self._security_handler(), "emit")

        with app.test_request_context(method="POST"):
            assert CsrfForm().validate() is False

        assert [(record.event, record.reason) for record in self._security_records(emit_spy)] == [
            ("csrf_fail", "token_missing")
        ]

    def test_question_form_records_one_csrf_fail_event_per_request(self, app, mocker, factories):
        # `DynamicQuestionForm.validate()` runs WTForms' validation twice, and Flask-WTF logs a CSRF failure each time
        question = factories.question.build(data_type=QuestionDataType.TEXT_SINGLE_LINE)
        QuestionForm = build_question_form(
            [question], evaluation_context=ExpressionContext(), interpolation_context=ExpressionContext()
        )

        emit_spy = mocker.spy(self._security_handler(), "emit")

        with app.test_request_context(method="POST"):
            assert QuestionForm(meta={"csrf": True}).validate() is False

        assert [(record.event, record.reason) for record in self._security_records(emit_spy)] == [
            ("csrf_fail", "token_missing")
        ]

    def test_csrf_fail_event_points_at_the_code_that_validated_the_form(self, app, mocker, factories):
        # Not at `CsrfFailureEventHandler.emit`, Flask-WTF, or `DynamicQuestionForm.validate()`
        class CsrfForm(FlaskForm):
            class Meta:
                csrf = True

        question = factories.question.build(data_type=QuestionDataType.TEXT_SINGLE_LINE)
        QuestionForm = build_question_form(
            [question],
            evaluation_context=ExpressionContext(),
            interpolation_context=ExpressionContext(),
        )

        emit_spy = mocker.spy(self._security_handler(), "emit")

        with app.test_request_context(method="POST"):
            assert CsrfForm().validate_on_submit() is False
        with app.test_request_context(method="POST"):
            assert QuestionForm(meta={"csrf": True}).validate() is False

        assert [(record.funcName, record.pathname) for record in self._security_records(emit_spy)] == [
            ("test_csrf_fail_event_points_at_the_code_that_validated_the_form", __file__),
        ] * 2

    def test_csrf_fail_event_skips_sentrys_logging_frame(self, app, mocker, monkeypatch):
        # Deployed environments run Sentry's `LoggingIntegration`, which wraps `Logger.callHandlers` in a frame of its
        # own. `monkeypatch` puts the original back afterwards, so the wrapper doesn't leak into other tests
        monkeypatch.setattr(logging.Logger, "callHandlers", logging.Logger.callHandlers)
        LoggingIntegration.setup_once()

        class CsrfForm(FlaskForm):
            class Meta:
                csrf = True

        emit_spy = mocker.spy(self._security_handler(), "emit")

        with app.test_request_context(method="POST"):
            assert CsrfForm().validate_on_submit() is False

        assert [(record.funcName, record.pathname) for record in self._security_records(emit_spy)] == [
            ("test_csrf_fail_event_skips_sentrys_logging_frame", __file__),
        ]

    def test_csrf_filters_from_an_app_created_twice_still_let_one_failure_through(self, app):
        # `dictConfig()` adds filters without removing old ones, so each `create_app()` adds another one to the logger
        filters = [
            OneCsrfFailurePerRequestFilter(),
            OneCsrfFailurePerRequestFilter(),
        ]
        first, second = (logging.makeLogRecord({"msg": "The CSRF token is missing."}) for _ in range(2))

        with app.test_request_context(method="POST"):
            assert [log_filter.filter(first) for log_filter in filters] == [True, True]
            assert [log_filter.filter(second) for log_filter in filters] == [False, False]

    def test_each_request_records_its_own_csrf_fail_event(self, app, mocker):
        class CsrfForm(FlaskForm):
            class Meta:
                csrf = True

        emit_spy = mocker.spy(self._security_handler(), "emit")

        for _ in range(2):
            with app.test_request_context(method="POST"):
                assert CsrfForm().validate() is False

        assert len(self._security_records(emit_spy)) == 2


class TestCsrfFailureLogging:
    def test_csrf_failure_reaches_the_app_handlers(self, app, monkeypatch, capsys):
        class CsrfForm(FlaskForm):
            class Meta:
                csrf = True

        [default_handler] = [handler for handler in app.logger.handlers if handler.name == "default"]
        monkeypatch.setattr(default_handler, "stream", sys.stdout)

        with app.test_request_context(method="POST"):
            assert CsrfForm().validate() is False

        captured = capsys.readouterr().out
        assert "The CSRF token is missing." in captured


class TestParseRequestSize:
    @pytest.mark.parametrize(
        "content_length, expected", [("123", 123), ("0", 0), (None, 0), ("", 0), ("not-a-number", 0), ("1.5", 0)]
    )
    def test_tolerates_missing_and_malformed_values(self, content_length, expected):
        assert parse_request_size(content_length) == expected


class _TestBody:
    def __init__(self, chunks: list[bytes], fail_after_chunks: bool = False) -> None:
        self.chunks = chunks
        self.fail_after_chunks = fail_after_chunks
        self.close_calls = 0

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks
        if self.fail_after_chunks:
            raise RuntimeError("body generation failed")

    def close(self) -> None:
        self.close_calls += 1


def _start_response(status: str, headers: Any, exc_info: Any = None) -> Any:
    return None


class TestCorrelationMiddleware:
    def _middleware(self, app, body: _TestBody, headers: list[tuple[str, str]] | None = None, start: bool = True):
        def wsgi_app(environ: Any, start_response: Any) -> _TestBody:
            if start:
                start_response("200 OK", headers or [])
            return body

        return CorrelationMiddleware(app, wsgi_app)

    def _finish_records(self, caplog) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.getMessage().startswith("Request finished")]

    def _body_failed_records(self, caplog) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.getMessage().startswith("Response body failed")]

    def _streaming_records(self, caplog) -> list[logging.LogRecord]:
        return [record for record in caplog.records if record.getMessage().startswith("Response streaming")]

    def _serve(self, middleware: CorrelationMiddleware, environ: dict[str, Any]) -> list[bytes]:
        with closing(middleware(environ, _start_response)) as response:
            return list(response)

    def test_unit_of_work_lasts_until_the_response_is_closed_and_close_is_idempotent(self, app, caplog):
        body = _TestBody([b"first", b"second"])
        middleware = self._middleware(app, body)

        response = middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"}, _start_response)
        context_while_streaming = get_current_context()
        trace_id_while_streaming = correlation.get_log_fields()["trace_id"]
        chunks = list(response)
        finished_before_close = self._finish_records(caplog)
        response.close()
        response.close()

        finished = self._finish_records(caplog)
        assert context_while_streaming is not None
        assert chunks == [b"first", b"second"]
        assert finished_before_close == []
        assert len(finished) == 1
        assert get_record_correlation(finished[0])["trace_id"] == trace_id_while_streaming
        assert finished[0].response_size == len(b"firstsecond")
        assert finished[0].response_streamed is True
        assert not hasattr(finished[0], "iteration_failed")
        assert finished[0].levelno == logging.INFO
        assert body.close_calls == 1
        assert get_current_context() is None

    def test_response_with_content_length_is_not_streamed(self, app, caplog):
        caplog.set_level(logging.DEBUG, logger="app.request")
        middleware = self._middleware(app, _TestBody([b"body"]), headers=[("Content-Length", "4")])

        self._serve(middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"})

        assert self._finish_records(caplog)[0].response_streamed is False
        assert self._streaming_records(caplog) == []

    def test_streamed_response_logs_streaming_line_before_finish_line(self, app, caplog):
        caplog.set_level(logging.DEBUG, logger="app.request")
        middleware = self._middleware(app, _TestBody([b"first", b"second"]))

        self._serve(middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"})

        streaming = self._streaming_records(caplog)
        finished = self._finish_records(caplog)
        assert len(streaming) == 1
        assert len(finished) == 1
        assert streaming[0].getMessage() == "Response streaming GET /test-path 200"
        assert streaming[0].levelno == logging.DEBUG
        assert streaming[0].status == 200
        assert caplog.records.index(streaming[0]) < caplog.records.index(finished[0])
        assert get_record_correlation(streaming[0])["trace_id"] == get_record_correlation(finished[0])["trace_id"]

    def test_start_response_called_twice_logs_streaming_line_once(self, app, caplog):
        caplog.set_level(logging.DEBUG, logger="app.request")

        def wsgi_app(environ: Any, start_response: Any) -> _TestBody:
            start_response("200 OK", [])
            start_response("500 INTERNAL SERVER ERROR", [], (RuntimeError, RuntimeError("test error"), None))
            return _TestBody([b"error"])

        self._serve(CorrelationMiddleware(app, wsgi_app), {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"})

        assert len(self._streaming_records(caplog)) == 1
        assert self._finish_records(caplog)[0].status == 500

    # TODO[FSPT-1805]: discussion TBD around logging User-Agent/IP and privacy policy re sending to Sentry
    # def test_finish_line_logs_remote_addr_as_client_ip(self, app, caplog):
    #     middleware = self._middleware(app, _TestBody([b"body"]))
    #
    #     self._serve(middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path", "REMOTE_ADDR": "198.51.100.2"})
    #
    #     assert self._finish_records(caplog)[0].client_ip == "198.51.100.2"

    def test_finish_line_omits_client_ip_that_is_not_an_address(self, app, caplog):
        middleware = self._middleware(app, _TestBody([b"body"]))

        self._serve(
            middleware,
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path", "REMOTE_ADDR": "not-an-address, 203.0.113.9"},
        )

        assert not hasattr(self._finish_records(caplog)[0], "client_ip")

    def test_finish_line_omits_absent_client_ip(self, app, caplog):
        middleware = self._middleware(app, _TestBody([b"body"]))

        self._serve(middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"})

        assert not hasattr(self._finish_records(caplog)[0], "client_ip")

    def test_body_failing_before_a_status_is_sent_is_logged_as_a_500(self, app, caplog):
        middleware = self._middleware(app, _TestBody([], fail_after_chunks=True), start=False)

        with closing(middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"}, _start_response)) as response:
            with pytest.raises(RuntimeError):
                list(response)

        finished = self._finish_records(caplog)
        body_failed = self._body_failed_records(caplog)
        assert [(record.status, record.levelno) for record in finished] == [(500, logging.WARNING)]
        assert finished[0].iteration_failed is True
        assert [(record.status, record.levelno) for record in body_failed] == [(None, logging.WARNING)]
        assert body_failed[0].exc_info is not None
        assert get_current_context() is None

    def test_body_failing_after_the_status_is_sent_logs_the_failure_and_a_warning_finish_line(self, app, caplog):
        first_chunk = b"first"
        middleware = self._middleware(app, _TestBody([first_chunk], fail_after_chunks=True))

        with closing(middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/test-path"}, _start_response)) as response:
            request_context = get_current_context()
            request_trace_id = correlation.get_log_fields()["trace_id"]
            with pytest.raises(RuntimeError):
                list(response)

        body_failed = self._body_failed_records(caplog)
        finished = self._finish_records(caplog)

        assert request_context is not None
        assert len(body_failed) == 1
        assert len(finished) == 1
        assert body_failed[0].getMessage() == f"Response body failed GET /test-path 200 after {len(first_chunk)} bytes"
        assert body_failed[0].levelno == logging.WARNING
        assert body_failed[0].exc_info is not None
        assert body_failed[0].exc_info[0] is RuntimeError
        assert body_failed[0].status == 200
        assert body_failed[0].response_size == len(first_chunk)
        assert body_failed[0].response_streamed is True
        assert get_record_correlation(body_failed[0])["trace_id"] == request_trace_id

        assert finished[0].levelno == logging.WARNING
        assert finished[0].status == 200
        assert finished[0].iteration_failed is True
        assert finished[0].response_size == len(first_chunk)
        assert finished[0].getMessage().endswith("but the response body failed")
        assert get_record_correlation(finished[0])["trace_id"] == request_trace_id
        assert caplog.records.index(body_failed[0]) < caplog.records.index(finished[0])
        assert get_current_context() is None

    def test_unlogged_path_is_not_logged_but_exits_the_unit_of_work(self, app, caplog):
        caplog.set_level(logging.DEBUG, logger="app.request")
        middleware = self._middleware(app, _TestBody([b"OK"]))

        self._serve(middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/healthcheck"})

        assert self._finish_records(caplog) == []
        assert self._streaming_records(caplog) == []
        assert get_current_context() is None

    def test_unlogged_path_body_failure_is_not_logged(self, app, caplog):
        caplog.set_level(logging.DEBUG, logger="app.request")
        middleware = self._middleware(app, _TestBody([b"OK"], fail_after_chunks=True))

        with closing(middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/healthcheck"}, _start_response)) as response:
            with pytest.raises(RuntimeError):
                list(response)

        assert [record for record in caplog.records if record.name == "app.request"] == []
        assert get_current_context() is None

    def test_concurrent_requests_are_isolated(self, app, caplog):
        middleware = self._middleware(app, _TestBody([b"OK"]))
        first_request = contextvars.copy_context()
        second_request = contextvars.copy_context()

        first_response = first_request.run(
            middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/first"}, _start_response
        )
        second_response = second_request.run(
            middleware, {"REQUEST_METHOD": "GET", "PATH_INFO": "/second"}, _start_response
        )
        first_context = first_request.run(get_current_context)
        second_context = second_request.run(get_current_context)
        first_trace_id = first_request.run(correlation.get_log_fields)["trace_id"]
        second_trace_id = second_request.run(correlation.get_log_fields)["trace_id"]
        logged_in_first = first_request.run(_make_record)
        logged_in_second = second_request.run(_make_record)
        first_request.run(first_response.close)
        first_cleared = first_request.run(get_current_context)
        second_still_entered = second_request.run(get_current_context)
        second_request.run(second_response.close)

        assert first_context is not None and second_context is not None
        assert first_trace_id != second_trace_id
        assert get_record_correlation(logged_in_first)["trace_id"] == first_trace_id
        assert get_record_correlation(logged_in_second)["trace_id"] == second_trace_id
        assert first_cleared is None
        assert second_still_entered is second_context
        assert second_request.run(get_current_context) is None
        assert get_current_context() is None

    def test_sequential_requests_on_one_connection_do_not_inherit_context(self, app, caplog):
        middleware = self._middleware(app, _TestBody([b"OK"]))
        alb_trace_id = "1-5759e988-bd862e3fe1be46a994272793"

        first_response = middleware(
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/first", "HTTP_X_AMZN_TRACE_ID": f"Root={alb_trace_id}"},
            _start_response,
        )
        list(first_response)
        first_response.close()
        second_response = middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/second"}, _start_response)
        list(second_response)
        second_response.close()

        first_fields, second_fields = (get_record_correlation(record) for record in self._finish_records(caplog))
        assert first_fields["alb_trace_id"] == alb_trace_id
        assert second_fields["trace_id"] != first_fields["trace_id"]
        assert "alb_trace_id" not in second_fields
        assert get_current_context() is None
