from unittest.mock import Mock

import pytest

from app.common.collections.runner import EligibilityFormRunner, FormRunner
from app.common.collections.types import FileUploadAnswer, TextSingleLineAnswer
from app.common.data.models import ComponentReference, Expression
from app.common.data.types import ExpressionType, FormRunnerState, QuestionDataType, QuestionPresentationOptions
from app.common.expressions.managed import GreaterThan
from app.common.expressions.references import ExpressionReference, InterpolationStatement
from app.common.helpers.collections import SubmissionHelper
from tests.models import FactoryAnswer


class TestFormRunner:
    def test_form_runner_loads_and_sets_context(self, factories):
        question = factories.question.build()
        submission = factories.submission.build(collection=question.form.collection)
        helper = SubmissionHelper(submission)

        question_state_context = FormRunner(submission=helper, question=question, source=None)
        assert question_state_context.component == question
        assert question_state_context.questions == [question]
        assert question_state_context.form == question.form
        assert question_state_context.question_form is not None

        check_your_answers_context = FormRunner(submission=helper, form=question.form, source=None)
        assert check_your_answers_context.component is None
        assert check_your_answers_context.form == question.form
        assert check_your_answers_context.check_your_answers_form is not None

        tasklist_context = FormRunner(submission=helper, source=None)
        assert tasklist_context.component is None
        assert tasklist_context.form is None
        assert tasklist_context.tasklist_form is not None

    def test_form_runner_loads_and_sets_context_for_same_page_group(self, factories):
        group = factories.group.build(
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True)
        )
        q1 = factories.question.build(parent=group, form=group.form)
        q2 = factories.question.build(parent=group, form=group.form)
        submission = factories.submission.build(collection=group.form.collection)
        helper = SubmissionHelper(submission)

        runner = FormRunner(submission=helper, question=q1, source=None)

        assert runner.component == group
        assert runner.questions == [q1, q2]
        assert runner.question_form is not None

    def test_form_runner_correctly_configures_dynamic_question_form(self, factories):
        question = factories.question.build(data_type=QuestionDataType.TEXT_SINGLE_LINE)
        submission = factories.submission.build(
            collection=question.form.collection, answers=[FactoryAnswer(question, TextSingleLineAnswer("An answer"))]
        )
        helper = SubmissionHelper(submission)

        runner = FormRunner(submission=helper, question=question, source=None)
        assert runner.question_form.get_question_field(question) is not None
        assert runner.question_form.get_answer_to_question(question) == "An answer"

    def test_form_runner_only_configures_visible_questions_for_same_page(self, factories):
        user = factories.user.build()
        group = factories.group.build(
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True)
        )
        q0 = factories.question.build(form=group.form)
        q1 = factories.question.build(parent=group, form=group.form)
        q2 = factories.question.build(
            parent=group,
            form=group.form,
            expressions=[
                Expression.from_evaluatable_expression(
                    GreaterThan(subject_reference=ExpressionReference.from_question(q0), minimum_value=100),
                    ExpressionType.CONDITION,
                    user,
                )
            ],
        )
        q3 = factories.question.build(parent=group, form=group.form)
        submission = factories.submission.build(collection=group.form.collection)
        helper = SubmissionHelper(submission)

        runner = FormRunner(submission=helper, question=q1, source=None)

        assert runner.component == group
        assert runner.questions == [q1, q3]
        assert runner.question_form.get_question_field(q1) is not None
        with pytest.raises(AttributeError):
            runner.question_form.get_question_field(q2)
        assert runner.question_form.get_question_field(q3) is not None

    def test_form_runner_correctly_configured_dynamic_question_form_for_same_page(self, factories):
        group = factories.group.build(
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True)
        )
        q1 = factories.question.build(parent=group, form=group.form)
        q2 = factories.question.build(parent=group, form=group.form)
        submission = factories.submission.build(
            collection=group.form.collection,
            answers=[
                FactoryAnswer(q1, TextSingleLineAnswer("An answer for q1")),
                FactoryAnswer(q2, TextSingleLineAnswer("An answer for q2")),
            ],
        )
        helper = SubmissionHelper(submission)

        runner = FormRunner(submission=helper, question=q1, source=None)
        assert runner.question_form.get_question_field(q1) is not None
        assert runner.question_form.get_answer_to_question(q1) == "An answer for q1"
        assert runner.question_form.get_answer_to_question(q2) == "An answer for q2"
        assert runner.question_form.get_question_field(q2) is not None

    def test_calls_mapped_urls_with_the_right_information(self, factories):
        question = factories.question.build()
        second_question = factories.question.build(form=question.form)
        second_form = factories.form.build(collection=question.form.collection)
        submission = factories.submission.build(collection=question.form.collection)
        helper = SubmissionHelper(submission)

        question_mock = Mock(return_value="mock_question_url")
        tasklist_mock = Mock(return_value="mock_tasklist_url")
        check_answers_mock = Mock(return_value="mock_check_answers_url")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
                FormRunnerState.TASKLIST: tasklist_mock,
                FormRunnerState.CHECK_YOUR_ANSWERS: check_answers_mock,
            }

        runner = MappedFormRunner(submission=helper, question=question, source=None)
        url = runner.to_url(FormRunnerState.QUESTION, source=FormRunnerState.TASKLIST)
        assert url == "mock_question_url"
        question_mock.assert_called_once_with(
            runner, question, question.form, FormRunnerState.TASKLIST, None, None, None
        )

        question_mock.reset_mock()
        runner.to_url(FormRunnerState.QUESTION, question=second_question)
        question_mock.assert_called_once_with(runner, second_question, question.form, None, None, None, None)

        tasklist_url = runner.to_url(FormRunnerState.TASKLIST)
        assert tasklist_url == "mock_tasklist_url"
        tasklist_mock.assert_called_once_with(runner, question, question.form, None, None, None, None)

        check_answers_url = runner.to_url(FormRunnerState.CHECK_YOUR_ANSWERS)
        assert check_answers_url == "mock_check_answers_url"
        check_answers_mock.assert_called_once_with(runner, question, question.form, None, None, None, None)
        check_answers_mock.reset_mock()
        runner.to_url(FormRunnerState.CHECK_YOUR_ANSWERS, form=second_form)
        check_answers_mock.assert_called_once_with(runner, question, second_form, None, None, None, None)

    def test_next_url(self, factories, app):
        question = factories.question.build()
        second_question = factories.question.build(form=question.form)
        submission = factories.submission.build(collection=question.form.collection)
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")
        check_your_answers_mock = Mock(return_value="mock_check_answers_url")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
                FormRunnerState.CHECK_YOUR_ANSWERS: check_your_answers_mock,
            }

        runner = MappedFormRunner(submission=helper, question=question, source=None)
        assert (
            runner.validate_can_show_question_page()
            and runner.next_url == f"mock_question_url_{str(second_question.id)}"
        )

        end_of_form = MappedFormRunner(submission=helper, question=second_question, source=None)
        assert end_of_form.validate_can_show_question_page() and end_of_form.next_url == "mock_check_answers_url"

    @pytest.mark.parametrize("source", [FormRunnerState.QUESTION, FormRunnerState.CHECK_YOUR_ANSWERS])
    def test_next_url_skips_answered_questions_and_always_goes_to_next_unanswered_question(
        self, factories, app, source
    ):
        question = factories.question.build()
        second_question = factories.question.build(form=question.form)
        third_question = factories.question.build(form=question.form)
        submission = factories.submission.build(
            collection=question.form.collection,
            answers=[FactoryAnswer(second_question, TextSingleLineAnswer("hi"))],
        )
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")
        check_your_answers_mock = Mock(return_value="mock_check_answers_url")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
                FormRunnerState.CHECK_YOUR_ANSWERS: check_your_answers_mock,
            }

        runner = MappedFormRunner(submission=helper, question=question, source=source)
        runner.validate_can_show_question_page()
        assert runner.next_url == f"mock_question_url_{str(third_question.id)}", (
            "should skip over 2nd question as it has an answer"
        )

        runner = MappedFormRunner(submission=helper, question=second_question, source=source)
        runner.validate_can_show_question_page()
        assert runner.next_url == f"mock_question_url_{str(third_question.id)}"

        runner = MappedFormRunner(submission=helper, question=third_question, source=source)
        runner.validate_can_show_question_page()
        assert runner.next_url == "mock_check_answers_url"

    def test_next_url_returns_to_the_same_question_when_clearing_answer(self, factories):
        question = factories.question.build(data_type=QuestionDataType.FILE_UPLOAD)
        submission = factories.submission.build(
            collection=question.form.collection,
            answers=[
                FactoryAnswer(question, FileUploadAnswer(filename="text_file.txt", size=0, mime_type="text/plain"))
            ],
        )
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
            }

        runner = MappedFormRunner(submission=helper, question=question, is_clearing=True)
        assert runner.validate_can_show_question_page() and runner.next_url == f"mock_question_url_{str(question.id)}"

    def test_back_url(self, factories):
        question = factories.question.build()
        second_question = factories.question.build(form=question.form)
        submission = factories.submission.build(collection=question.form.collection)
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")
        tasklist_mock = Mock(return_value="mock_tasklist_url")

        class MappedFormRunner(FormRunner):
            url_map = {FormRunnerState.QUESTION: question_mock, FormRunnerState.TASKLIST: tasklist_mock}

        runner = MappedFormRunner(submission=helper, question=second_question, source=None)
        assert runner.back_url == f"mock_question_url_{str(question.id)}"

        start_of_form = MappedFormRunner(submission=helper, question=question, source=None)
        assert start_of_form.back_url == "mock_tasklist_url"

    def test_next_back_url_for_group(self, factories):
        q1 = factories.question.build(order=0)
        group = factories.group.build(
            form=q1.form,
            presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
            order=1,
        )
        factories.question.build(parent=group, order=0)
        nested_q3 = factories.question.build(parent=group, order=1)
        factories.question.build(parent=group, order=2)
        q5 = factories.question.build(form=group.form, order=2)
        submission = factories.submission.build(collection=group.form.collection)
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")
        check_your_answers_mock = Mock(return_value="mock_check_answers_url")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
                FormRunnerState.CHECK_YOUR_ANSWERS: check_your_answers_mock,
            }

        runner = MappedFormRunner(submission=helper, question=nested_q3, source=None)

        # even though we're in the middle of a group of questions, the next question should come after the
        # group as they're all shown on the same page
        assert runner.validate_can_show_question_page() and runner.next_url == f"mock_question_url_{str(q5.id)}"

        # similarly the back question should be the question before the group of same page
        assert runner.validate_can_show_question_page() and runner.back_url == f"mock_question_url_{str(q1.id)}"

    def test_back_url_returns_to_the_same_question_when_clearing_answer(self, factories):
        question = factories.question.build(data_type=QuestionDataType.FILE_UPLOAD)
        submission = factories.submission.build(
            collection=question.form.collection,
            answers=[
                FactoryAnswer(question, FileUploadAnswer(filename="text_file.txt", size=0, mime_type="text/plain"))
            ],
        )
        helper = SubmissionHelper(submission)

        question_mock = Mock(side_effect=lambda r, q, f, s, i, rm, ce: f"mock_question_url_{str(q.id)}")

        class MappedFormRunner(FormRunner):
            url_map = {
                FormRunnerState.QUESTION: question_mock,
            }

        runner = MappedFormRunner(submission=helper, question=question, is_clearing=True)
        assert runner.validate_can_show_question_page() and runner.back_url == f"mock_question_url_{str(question.id)}"

    class TestUrlConfig:
        @pytest.mark.parametrize("runner_class", FormRunner.__subclasses__())
        def test_runners_url_map_resolves(self, factories, runner_class):
            question = factories.question.build()

            # todo: ideally this could just set the mode to live which would stub out grant recipient for us
            #       but that doesn't work for unit tests
            grant_recipient = factories.grant_recipient.build(grant=question.form.collection.grant)
            submission = factories.submission.build(
                collection=question.form.collection, grant_recipient=grant_recipient
            )
            runner = runner_class(submission=SubmissionHelper(submission), question=question)
            for state in FormRunnerState:
                # Eligibility sections have no tasklist or report page to route to. Raise error if they are hit.
                if runner_class is EligibilityFormRunner and state in (
                    FormRunnerState.TASKLIST,
                    FormRunnerState.VIEW_REPORT_PAGE,
                ):
                    with pytest.raises(RuntimeError, match="Eligibility sections don't support"):
                        runner.to_url(state)
                else:
                    assert runner.to_url(state) is not None

    class TestPageHeadings:
        def test_single_question(self, factories):
            form = factories.form.build(title="Test form title")
            question = factories.question.build(text="Test question text?", form=form)
            submission = factories.submission.build(collection=question.form.collection)
            runner = FormRunner(submission=SubmissionHelper(submission), question=question)
            assert runner.question_page_heading is None
            assert runner.question_page_caption == "Test form title"

            question.guidance_heading = "Test guidance heading"
            assert runner.question_page_heading == "Test guidance heading"

        def test_same_page_group(self, factories):
            form = factories.form.build(title="Test form title")
            same_page_group = factories.group.build(
                form=form,
                name="Test group name",
                presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
            )
            question = factories.question.build(parent=same_page_group, form=form, text="Test question text?")
            submission = factories.submission.build(collection=form.collection)
            runner = FormRunner(submission=SubmissionHelper(submission), question=question)
            assert runner.question_page_heading == "Test group name"
            assert runner.question_page_caption == "Test form title"

            same_page_group.guidance_heading = "Test group guidance heading"
            assert runner.question_page_heading == "Test group guidance heading"

        def test_single_question_inside_add_another_context(self, factories):
            form = factories.form.build(title="Test form title")
            add_another_group = factories.group.build(form=form, name="Test group name", add_another=True)
            question = factories.question.build(parent=add_another_group, form=form, text="Test question text?")
            submission = factories.submission.build(collection=form.collection)
            runner = FormRunner(submission=SubmissionHelper(submission), question=question, add_another_index=0)

            assert runner.question_page_heading is None
            assert runner.question_page_caption == "Test group name (1)"

            question.guidance_heading = InterpolationStatement("Test group guidance heading")
            assert runner.question_page_heading == "Test group guidance heading"

        def test_same_page_group_inside_add_another_context(self, factories):
            form = factories.form.build(title="Test form title")
            add_another_group = factories.group.build(form=form, name="Test group name", add_another=True)
            same_page_group = factories.group.build(
                form=form,
                parent=add_another_group,
                name="Same page group name",
                presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
            )

            question = factories.question.build(parent=same_page_group, form=form, text="Test question text?")
            submission = factories.submission.build(collection=form.collection)
            runner = FormRunner(submission=SubmissionHelper(submission), question=question, add_another_index=0)

            assert runner.question_page_heading == "Same page group name"
            assert runner.question_page_caption == "Test group name (1)"

            same_page_group.guidance_heading = "Test group guidance heading"
            assert runner.question_page_heading == "Test group guidance heading"

        def test_same_page_group_is_add_another_context(self, factories):
            form = factories.form.build(title="Test form title")
            add_another_same_page_group = factories.group.build(
                form=form,
                name="Test group name",
                add_another=True,
                presentation_options=QuestionPresentationOptions(show_questions_on_the_same_page=True),
            )

            question = factories.question.build(
                parent=add_another_same_page_group, form=form, text="Test question text?"
            )
            submission = factories.submission.build(collection=form.collection)
            runner = FormRunner(submission=SubmissionHelper(submission), question=question, add_another_index=0)

            assert runner.question_page_heading == "Test group name (1)"
            assert runner.question_page_caption == "Test form title"

            add_another_same_page_group.guidance_heading = "Test group guidance heading"
            assert runner.question_page_heading == "Test group guidance heading (1)"

    class TestCannotStartForm:
        def test_validate_can_show_question_page_returns_false_when_form_cannot_start(self, factories):
            collection = factories.collection.build()
            form_a = factories.form.build(collection=collection, order=0)
            form_b = factories.form.build(collection=collection, order=1)
            q_a = factories.question.build(form=form_a)
            q_b = factories.question.build(form=form_b)
            q_b.owned_component_references = [
                ComponentReference(component=q_b, depends_on_component=q_a),
            ]
            submission = factories.submission.build(collection=collection)
            helper = SubmissionHelper(submission)

            runner = FormRunner(submission=helper, question=q_b, source=None)
            assert runner.validate_can_show_question_page() is False

        def test_next_url_redirects_to_tasklist_when_form_cannot_start(self, factories):
            collection = factories.collection.build()
            form_a = factories.form.build(collection=collection, order=0)
            form_b = factories.form.build(collection=collection, order=1)
            q_a = factories.question.build(form=form_a)
            q_b = factories.question.build(form=form_b)
            q_b.owned_component_references = [
                ComponentReference(component=q_b, depends_on_component=q_a),
            ]
            submission = factories.submission.build(collection=collection)
            helper = SubmissionHelper(submission)

            tasklist_mock = Mock(return_value="mock_tasklist_url")
            check_answers_mock = Mock(return_value="mock_check_answers_url")

            class MappedFormRunner(FormRunner):
                url_map = {
                    FormRunnerState.TASKLIST: tasklist_mock,
                    FormRunnerState.CHECK_YOUR_ANSWERS: check_answers_mock,
                }

            runner = MappedFormRunner(submission=helper, question=q_b, source=None)
            runner.validate_can_show_question_page()
            assert runner.next_url == "mock_tasklist_url"

        def test_validate_passes_when_references_satisfied(self, factories):
            collection = factories.collection.build()
            form_a = factories.form.build(collection=collection, order=0)
            form_b = factories.form.build(collection=collection, order=1)
            q_a = factories.question.build(form=form_a)
            q_b = factories.question.build(form=form_b)
            q_b.owned_component_references = [
                ComponentReference(component=q_b, depends_on_component=q_a),
            ]
            submission = factories.submission.build(
                collection=collection,
                answers=[FactoryAnswer(q_a, TextSingleLineAnswer("answered"))],
            )
            helper = SubmissionHelper(submission)

            runner = FormRunner(submission=helper, question=q_b, source=None)
            assert runner.validate_can_show_question_page() is True


class TestEligibilityFormRunner:
    class TestShowBackLink:
        def test_false_on_the_forms_first_question(self, factories):
            form = factories.form.build(is_eligibility_section=True)
            question_one = factories.question.build(form=form, order=0)
            factories.question.build(form=form, order=1)
            submission = factories.submission.build(collection=form.collection)
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, question=question_one, source=None)
            assert runner.show_back_link is False

        def test_true_on_a_later_question(self, factories):
            form = factories.form.build(is_eligibility_section=True)
            factories.question.build(form=form, order=0)
            question_two = factories.question.build(form=form, order=1)
            submission = factories.submission.build(collection=form.collection)
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, question=question_two, source=None)
            assert runner.show_back_link is True

        def test_false_on_the_forms_first_question_at_add_another_index_0(self, factories):
            group = factories.group.build(add_another=True)
            question_one = factories.question.build(form=group.form, parent=group, order=0)
            submission = factories.submission.build(collection=group.form.collection)
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, question=question_one, add_another_index=0, source=None)
            assert runner.show_back_link is False

        def test_true_on_the_forms_first_question_at_a_later_add_another_index(self, factories):
            group = factories.group.build(add_another=True)
            question_one = factories.question.build(form=group.form, parent=group, order=0)
            submission = factories.submission.build(
                collection=group.form.collection,
                answers=[FactoryAnswer(question_one, TextSingleLineAnswer("entry 0"), add_another_index=0)],
            )
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, question=question_one, add_another_index=1, source=None)
            assert runner.show_back_link is True

        def test_false_when_there_is_no_form(self, factories):
            submission = factories.submission.build()
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, source=None)
            assert runner.show_back_link is False

        def test_false_when_the_form_has_no_questions(self, factories):
            form = factories.form.build(is_eligibility_section=True)
            submission = factories.submission.build(collection=form.collection)
            helper = SubmissionHelper(submission)

            runner = EligibilityFormRunner(submission=helper, form=form, source=None)
            assert runner.show_back_link is False


class TestFormRunnerLoad:
    def test_creator_can_open_preview_submission_when_loaded_as_separate_user_object(self, factories, mocker, app):
        submission = factories.submission.build()
        creator = submission.created_by
        # Same id and equal, non-identical email as if user was loaded from the database as a different object
        current_user = factories.user.build(id=creator.id, email="".join(list(creator.email)))
        mocker.patch.object(SubmissionHelper, "load", return_value=SubmissionHelper(submission))
        mocker.patch("app.common.data.interfaces.user.get_current_user", return_value=current_user)

        with app.test_request_context():
            assert (
                FormRunner.load(
                    submission_id=submission.id, grant_id=submission.collection.grant.id
                ).submission.submission
                is submission
            )
