# todo: propose moving common/helper/collections.py to common/collections/submission.py
from typing import TYPE_CHECKING, ClassVar, cast
from uuid import UUID

from flask import abort, current_app, url_for

from app.common.auth.authorisation_helper import AuthorisationHelper
from app.common.collections.forms import (
    AddAnotherSummaryForm,
    CheckYourAnswersForm,
    ConfirmClearQuestionAnswerForm,
    ConfirmRemoveAddAnotherForm,
    build_question_form,
)
from app.common.collections.validation import SubmissionValidator
from app.common.data import interfaces
from app.common.data.interfaces.user import get_current_user
from app.common.data.types import (
    COMPLETE_TASKLIST_SECTION_STATUSES,
    FormRunnerState,
    QuestionDataType,
    SubmissionModeEnum,
    TRunnerUrlMap,
)
from app.common.exceptions import (
    RedirectException,
    SubmissionAnswerConflict,
    SubmissionValidationFailed,
)
from app.common.expressions import InterpolationStatement, interpolate
from app.common.forms import GenericSubmitForm
from app.common.helpers.collections import SubmissionHelper

if TYPE_CHECKING:
    from app.common.collections.forms import DynamicQuestionForm
    from app.common.data.models import Form, Group, Question
    from app.common.data.models_user import User
    from app.common.expressions import ExpressionContext


class FormRunner:
    """Responsible for backing form runner pages, consistently takes care of:
        - managing routing backwards and forwards
        - integrity checks
        - setting up forms

    This allows us to implement the form runner in different domain environments consistently."""

    url_map: ClassVar[TRunnerUrlMap]
    component: Question | Group | None
    questions: list[Question]

    # when we set self.component we either set it to be the question directly or the entire group of questions
    # if we're on a same page group. We store a reference to the originally linked question in case we need
    # to do an action on the question rather than the group (i.e clear the questions answer)
    linked_question: Question | None

    def __init__(
        self,
        submission: SubmissionHelper,
        question: Question | None = None,
        form: Form | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        is_removing: bool = False,
        is_clearing: bool = False,
        check_entries: int | None = None,
    ):
        if question and form:
            raise ValueError("Expected only one of question or form")

        self.submission = submission
        self.form = form
        self.source = source
        self.add_another_index = add_another_index
        self.linked_question = question
        self.is_removing = is_removing
        self.is_clearing = is_clearing
        self.check_entries = check_entries

        self._valid: bool | None = None

        self._tasklist_form = GenericSubmitForm()
        self._question_form: DynamicQuestionForm | None = None
        self._check_your_answers_form: CheckYourAnswersForm | None = None
        self._add_another_summary_form: AddAnotherSummaryForm | None = None
        self._confirm_remove_form: ConfirmRemoveAddAnotherForm | ConfirmClearQuestionAnswerForm | None = None

        self.add_another_summary_context = bool(
            (question and question.add_another_container) and self.add_another_index is None
        )

        if (
            self.add_another_summary_context and question and question.add_another_container
        ):  # redundant checks are for type narrowing
            self.component = cast("Question | Group", question.add_another_container)
            self.questions = (
                self.submission.cached_get_ordered_visible_questions(self.component)
                if self.component.is_group
                else [cast("Question", self.component)]
            )
        elif question and question.parent and question.parent.same_page:
            # if we've navigated to a question that belongs to a group that show on the same page
            # pass the whole group into the form runner
            self.component = question.parent
            self.questions = self.submission.cached_get_ordered_visible_questions(
                self.component,
                override_context=self.runner_evaluation_context if self.add_another_index is not None else None,
            )
        else:
            self.component = question
            self.questions = [self.component] if self.component else []

        if self.component:
            self.form = self.component.form

            if self.component and self.component.add_another_container and self.add_another_summary_context:
                _AddAnotherSummaryForm = AddAnotherSummaryForm(
                    add_another_required=bool(
                        self.submission.get_count_for_add_another(self.component.add_another_container)
                    )
                )
                self._add_another_summary_form = _AddAnotherSummaryForm
            else:
                # todo: cleanup this chain of logic to make this read more straight
                #       forwardly now that we have all the moving pieces
                if self.is_removing:
                    self._confirm_remove_form = ConfirmRemoveAddAnotherForm()
                else:
                    _QuestionForm = build_question_form(
                        self.questions,
                        evaluation_context=self.runner_evaluation_context,
                        interpolation_context=self.runner_interpolation_context,
                        component=self.component,
                        submission_helper=self.submission,
                        add_another_index=self.add_another_index,
                    )
                    self._question_form = _QuestionForm(
                        data=self.submission.form_data(
                            add_another_container=self.component.add_another_container
                            if self.component and self.add_another_index is not None
                            else None,
                            add_another_index=self.add_another_index,
                        )
                    )
            if self.is_clearing:
                self._confirm_remove_form = ConfirmClearQuestionAnswerForm()

        if self.form:
            all_questions_answered = self.submission.cached_get_all_questions_are_answered_for_form(
                self.form
            ).all_answered
            self._check_your_answers_form = CheckYourAnswersForm(
                section_completed=(
                    "yes"
                    if self.submission.get_status_for_form(self.form) in COMPLETE_TASKLIST_SECTION_STATUSES
                    else None
                ),
                all_questions_answered=all_questions_answered,
            )

    @classmethod
    def load(
        cls,
        *,
        submission_id: UUID,
        question_id: UUID | None = None,
        form_id: UUID | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        grant_recipient_id: UUID | None = None,
        is_removing: bool = False,
        is_clearing: bool = False,
        check_entries: int | None = None,
    ) -> FormRunner:
        if question_id and form_id:
            raise ValueError("Expected only one of question_id or form_id")

        submission = SubmissionHelper.load(submission_id, grant_recipient_id=grant_recipient_id)

        # For test submissions, only the user who created the test submission should be able to preview it (we only
        # have test submissions for now.) When we come to have live submissions we can extend this check based on the
        # user's Organisation permissions.
        current_user = interfaces.user.get_current_user()

        # todo: rejecting based on the user who created it was based on pre-award logic
        #       functionality for monitoring likely covered by route decorators but making sure should
        #       be separated out into a story
        if submission.submission.grant_recipient is None and submission.created_by_email is not current_user.email:
            if submission.is_preview:
                current_app.logger.warning(
                    "User %(user_id)s tried to access submission for %(submitter_id)s, redirecting",
                    {"user_id": current_user.id, "submitter_id": submission.submission.created_by_id},
                )
                raise RedirectException(
                    url_for(
                        "deliver_grant_funding.list_collection_sections",
                        grant_id=submission.collection.grant_id,
                        collection_type=submission.collection.type,
                        collection_id=submission.collection_id,
                    )
                )

            return abort(403)

        question, form = None, None

        try:
            if question_id:
                question = submission.get_question(question_id)
            elif form_id:
                form = submission.get_form(form_id)
        except ValueError:
            # The question/form may have been removed from the collection (e.g. a stale or bookmarked link)
            current_app.logger.warning(
                "Could not find question %(question_id)s or form %(form_id)s in collection %(collection_id)s "
                "for submission %(submission_id)s",
                {
                    "question_id": question_id,
                    "form_id": form_id,
                    "collection_id": submission.collection_id,
                    "submission_id": submission_id,
                },
            )
            return abort(404)

        form_runner = cls(
            submission=submission,
            question=question,
            form=form,
            source=source,
            add_another_index=add_another_index,
            is_removing=is_removing,
            is_clearing=is_clearing,
            check_entries=check_entries,
        )

        if form_runner.submission.in_immutable_state:
            raise RedirectException(form_runner.to_url(FormRunnerState.VIEW_REPORT_PAGE))

        return form_runner

    @property
    def question_form(self) -> DynamicQuestionForm:
        if not self.component or not self._question_form:
            raise RuntimeError("Question context not set")
        return self._question_form

    @property
    def check_your_answers_form(self) -> CheckYourAnswersForm:
        if not self.form or not self._check_your_answers_form:
            raise RuntimeError("Form context not set")
        return self._check_your_answers_form

    @property
    def tasklist_form(self) -> GenericSubmitForm:
        return self._tasklist_form

    @property
    def add_another_summary_form(self) -> AddAnotherSummaryForm:
        if not self.component or not self._add_another_summary_form:
            raise RuntimeError("Add another summary context not set")
        return self._add_another_summary_form

    @property
    def confirm_remove_form(self) -> ConfirmRemoveAddAnotherForm | ConfirmClearQuestionAnswerForm:
        if not self.component or not self._confirm_remove_form:
            raise RuntimeError("Confirm remove context not set")
        return self._confirm_remove_form

    @property
    def can_edit(self) -> bool:
        if self.submission.in_answers_locked_state:
            return False

        if self.submission.submission.mode != SubmissionModeEnum.PREVIEW:
            return AuthorisationHelper.is_access_grant_data_provider(
                self.submission.grant_recipient, get_current_user()
            )

        return True

    def can_edit_form(self, form: Form) -> bool:
        if form.collection_id != self.submission.collection_id:
            raise ValueError("Form does not belong to this submission")

        if not self.can_edit:
            return False

        if self.submission.form_is_managed_by_service(form):
            return False

        return True

    def can_edit_question(self, question: Question) -> bool:
        if question.form.collection_id != self.submission.collection_id:
            raise ValueError("Question does not belong to this submission")

        if not self.can_edit_form(question.form):
            return False

        if self.submission.answer_to_question_is_managed_by_service(question):
            return False

        return True

    @property
    def question_with_add_another_summary_form(
        self,
    ) -> DynamicQuestionForm | AddAnotherSummaryForm | ConfirmRemoveAddAnotherForm | ConfirmClearQuestionAnswerForm:
        if self.is_removing or self.is_clearing:
            return self.confirm_remove_form
        return self.add_another_summary_form if self.add_another_summary_context else self.question_form

    def save_question_answer(self, user: User) -> bool:
        if not self.component:
            raise RuntimeError("Question context not set")

        if self.is_clearing and self.linked_question:
            if self.confirm_remove_form.validate_on_submit():
                if self.confirm_remove_form.confirm_remove.data == "yes":
                    self.submission.remove_answer_for_question(
                        question_id=self.linked_question.id, add_another_index=self.add_another_index
                    )
            return True
        else:
            error = False
            for question in self.questions:
                if (
                    question.data_type == QuestionDataType.FILE_UPLOAD
                    and self.submission.cached_get_answer_for_question(
                        question.id, add_another_index=self.add_another_index
                    )
                    is not None
                ):
                    # file uploads have to be explicitly removed and so do not re-submit when navigating
                    # "Save and continue" with an existing file
                    continue

                try:
                    self.submission.submit_answer_for_question(
                        question.id, self.question_form, user, add_another_index=self.add_another_index
                    )
                except SubmissionAnswerConflict as e:
                    self.question_form.attach_error_for_question(question, e.message)
                    error = True

            # Return true if successful
            return not error

    def save_add_another(self) -> bool:
        if self.add_another_index is None or not (self.component and self.component.add_another_container):
            raise RuntimeError("Add another context not set")

        if self.is_removing:
            if self.confirm_remove_form.validate_on_submit():
                if self.confirm_remove_form.confirm_remove.data == "yes":
                    if self.check_entries is not None and self.component.add_another_container:
                        if self.check_entries != self.submission.get_count_for_add_another(
                            self.component.add_another_container
                        ):
                            # the number of entries has changed since we loaded the page
                            # return to the add another summary page with a no-op
                            return True
                    self.submission.remove_entry_for_add_another(
                        add_another_container=cast("Group", self.component.add_another_container),
                        add_another_index=self.add_another_index,
                    )

        # Returns True if it was successful; at the moment this cannot fail (vs `save_question_answer`)
        return True

    def interpolate(self, text: InterpolationStatement, *, context: ExpressionContext | None = None) -> str:
        return interpolate(text, context=context or self.runner_interpolation_context)

    def save_is_form_completed(self, user: User) -> bool:
        if not self.form:
            raise RuntimeError("Form context not set")

        try:
            self.submission.toggle_form_completed(
                form=self.form,
                user=user,
                is_complete=self.check_your_answers_form.section_completed.data == "yes",
            )
            return True
        except ValueError:
            self.check_your_answers_form.section_completed.errors.append(  # ty: ignore[missing-attribute]
                "You must complete all questions before marking this section as complete"
            )
            return False

    def validate_submission(self) -> bool:
        try:
            SubmissionValidator(self.submission).validate_all_reachable_questions()
            return True
        except SubmissionValidationFailed as e:
            self._tasklist_form.submit.errors.append(e.error_message)  # ty: ignore[missing-attribute]
            return False

    def complete_submission(self, user: User) -> bool:
        try:
            if self.submission.collection.requires_certification:
                self.submission.mark_as_sent_for_certification(user)

            else:
                self.submission.submit(user)
            return True
        except SubmissionValidationFailed as e:
            self._tasklist_form.submit.errors.append(e.error_message)  # ty: ignore[missing-attribute]
            return False
        except ValueError:
            current_app.logger.warning(
                "ValueError when submitting id %(submission_id)s",
                {"submission_id": str(self.submission.id)},
                exc_info=True,
            )
            self._tasklist_form.submit.errors.append("You must complete all sections before submitting")  # ty: ignore[missing-attribute]
            return False

    def to_url(
        self,
        state: FormRunnerState,
        *,
        question: Question | None = None,
        form: Form | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        action: str | None = None,
    ) -> str:
        check_entries = None
        if (
            action == "remove"
            and self.add_another_summary_context
            and self.component
            and self.component.add_another_container
        ):
            check_entries = self.submission.get_count_for_add_another(self.component.add_another_container)

        # todo: resolve type hinting issues w/ circular dependencies and bringing in class for instance check
        return self.url_map[state](  # ty: ignore[non-literal-typed-dict-key]
            self, question or self.component, form or self.form, source, add_another_index, action, check_entries
        )

    @property
    def next_url(self) -> str:
        if self.add_another_summary_context and self.component and self.component.add_another_container:
            if (
                self.add_another_summary_form.validate_on_submit()
                and self.add_another_summary_form.add_another.data == "yes"
            ):
                new_index = self.submission.get_count_for_add_another(self.component.add_another_container)
                return self.to_url(FormRunnerState.QUESTION, question=self.questions[0], add_another_index=new_index)

        if self.is_removing and self.component and self.component.add_another_container:
            return self.to_url(FormRunnerState.QUESTION, question=self.questions[0], add_another_index=None)

        if self.is_clearing and self.linked_question:
            return self.to_url(
                FormRunnerState.QUESTION, question=self.linked_question, add_another_index=self.add_another_index
            )

        # if we're in the context of a question page, decide if we should go to the next question
        # or back to check your answers based on if the integrity checks pass
        if self.component:
            if not self._valid:
                if not self.submission.can_start_form(self.component.form):
                    return self.to_url(FormRunnerState.TASKLIST)

                return self.to_url(FormRunnerState.CHECK_YOUR_ANSWERS)

            last_question = self.questions[-1] if self.component.is_group else self.component
            next_question = self.submission.get_next_question(
                last_question.id, add_another_index=self.add_another_index
            )

            # for now we'll always sequentially step through add another questions - this could be refined when we
            # refactor the "skip" logic below or move to using a check an add another entries details pattern
            if self.add_another_index is not None:
                if (next_question and next_question.add_another_container) != self.component.add_another_container:
                    # we've moved out of this add another context, return to the summary page
                    # todo: includes a check if we should back to check your answers - when the skip logic below
                    #       also includes this check we should defer to that logic
                    return (
                        self.to_url(FormRunnerState.QUESTION, question=self.questions[0], add_another_index=None)
                        if self.source != FormRunnerState.CHECK_YOUR_ANSWERS
                        else self.to_url(FormRunnerState.CHECK_YOUR_ANSWERS)
                    )
                else:
                    return self.to_url(
                        FormRunnerState.QUESTION, question=next_question, add_another_index=self.add_another_index
                    )

            # Regardless of where they're from (eg even check-your-answers), take them to the next unanswered question
            # this will let users stay in a data-submitting flow if they've changed a conditional answer which has
            # unlocked more questions.
            while next_question and (
                # skip questions that have already been answered
                (self.submission.cached_get_answer_for_question(next_question.id) is not None)
                # only if we know exactly which answer to check (its not add another)
                if not next_question.add_another_container
                # otherwise for add another questions skip only if every existing entry is fully answered
                # if an entry is incomplete we stop here, landing on the add another summary page instead of
                # skipping straight past it
                else self.submission.is_add_another_container_fully_answered(next_question)
            ):
                next_question = self.submission.get_next_question(
                    next_question.id,
                    add_another_index=self.add_another_index
                    if next_question.add_another_container == self.component.add_another_container
                    else None,
                )

            return (
                self.to_url(FormRunnerState.QUESTION, question=next_question, add_another_index=self.add_another_index)
                if next_question
                else self.to_url(FormRunnerState.CHECK_YOUR_ANSWERS)
            )

        # default back to the tasklist if we're routing forward outside of a question context (check your answers)
        return self.to_url(FormRunnerState.TASKLIST)

    def validate_can_show_question_page(self) -> bool:
        # for now we're only validating the question state, there may be integrity
        # checks for check your answers or tasklist in the future
        if not self.component:
            raise ValueError("Question context not set")

        if not self.submission.is_component_visible(self.component, self.runner_evaluation_context):
            self._valid = False
        elif self.submission.in_answers_locked_state:
            self._valid = False
        elif (
            self.is_clearing and self.linked_question and self.linked_question.data_type != QuestionDataType.FILE_UPLOAD
        ):
            # file upload answers are the only ones that need an explicit clear for now
            self._valid = False
        else:
            self._valid = True

        if self._valid:
            if not self.submission.can_start_form(self.component.form):
                self._valid = False

        if self._valid:
            if self.component.is_question and not self.can_edit_question(cast("Question", self.component)):
                self._valid = False

        if self._valid:
            if self.is_removing and self.check_entries is not None and self.component.add_another_container:
                if self.check_entries != self.submission.get_count_for_add_another(
                    self.component.add_another_container
                ):
                    self._valid = False

        return self._valid

    @property
    def back_url(self) -> str:
        # todo: persist the "tasklist" source when going "back" to check your answers
        if self.source == FormRunnerState.TASKLIST:
            return self.to_url(FormRunnerState.TASKLIST)
        elif self.source == FormRunnerState.CHECK_YOUR_ANSWERS:
            return self.to_url(FormRunnerState.CHECK_YOUR_ANSWERS)

        if self.is_clearing and self.linked_question:
            return self.to_url(
                FormRunnerState.QUESTION, question=self.linked_question, add_another_index=self.add_another_index
            )

        if self.component:
            first_question = self.questions[0] if self.component.is_group else self.component
            previous_question = self.submission.get_previous_question(
                first_question.id, add_another_index=self.add_another_index
            )
        elif self.form:
            previous_question = self.submission.get_last_question_for_form(self.form)
        else:
            previous_question = None

        if previous_question:
            if (
                self.add_another_index is not None
                and self.component
                and previous_question.add_another_container != self.component.add_another_container
            ):
                # we've moved out of this add another context, return to the summary page
                return self.to_url(FormRunnerState.QUESTION, question=self.questions[0], add_another_index=None)
            else:
                return self.to_url(
                    FormRunnerState.QUESTION, question=previous_question, add_another_index=self.add_another_index
                )

        if self.add_another_index is not None:
            # todo: first question in the form so no previous questions, this should be encapsulated better above
            return self.to_url(FormRunnerState.QUESTION, question=self.questions[0], add_another_index=None)

        return self.to_url(FormRunnerState.TASKLIST)

    @property
    def question_page_heading(self) -> str | None:
        if not self.component:
            raise RuntimeError("Question context not set")

        # the question form will be used a heading if its a single question
        # groups of questions on the same page or questions with guidance will show headings
        heading = None
        if self.component.guidance_heading:
            heading = self.component.guidance_heading
        elif self.component.is_group:
            heading = self.component.name

        # we only want to show the add another index context on the heading if the add another container
        # is itself on the same page
        if heading and self.add_another_index is not None and self.component == self.component.add_another_container:
            heading = add_another_suffix(heading, self.add_another_index)

        return heading

    @property
    def question_page_caption(self) -> str:
        if not self.component:
            raise RuntimeError("Question context not set")

        caption = self.component.form.title

        # we'll show the add another context if its set, and all of the add another questions aren't on the same page
        if (
            self.add_another_index is not None
            and self.component.add_another_container
            and self.component != self.component.add_another_container
        ):
            caption = add_another_suffix(self.component.add_another_container.name, self.add_another_index)
        return caption

    @property
    def runner_evaluation_context(self) -> ExpressionContext:
        if self.add_another_index is not None and self.component and self.component.add_another_container:
            return self.submission.cached_evaluation_context.with_add_another_context(
                self.component,
                data_manager=self.submission.submission.data_manager,
                add_another_index=self.add_another_index,
            )
        return self.submission.cached_evaluation_context

    @property
    def runner_interpolation_context(self) -> ExpressionContext:
        if self.add_another_index is not None and self.component and self.component.add_another_container:
            return self.submission.cached_interpolation_context.with_add_another_context(
                self.component,
                data_manager=self.submission.submission.data_manager,
                add_another_index=self.add_another_index,
                mode="interpolation",
            )
        return self.submission.cached_interpolation_context


def add_another_suffix(heading: str, add_another_index: int) -> str:
    return f"{heading} ({add_another_index + 1})"


class DGFFormRunner(FormRunner):
    url_map: ClassVar[TRunnerUrlMap] = {
        FormRunnerState.QUESTION: (
            lambda runner, question, _form, source, add_another_index, action, check_entries: url_for(
                "deliver_grant_funding.ask_a_question",
                grant_id=runner.submission.grant.id,
                submission_id=runner.submission.id,
                question_id=question.id if question else None,
                source=source,
                add_another_index=add_another_index,
                action=action if action else None,
                check_entries=check_entries,
            )
        ),
        FormRunnerState.TASKLIST: (
            lambda runner, _question, _form, _source, _add_another_index, _action, _check_entries: url_for(
                "deliver_grant_funding.submission_tasklist",
                grant_id=runner.submission.grant.id,
                submission_id=runner.submission.id,
                form_id=runner.form.id if runner.form else None,
            )
        ),
        FormRunnerState.CHECK_YOUR_ANSWERS: (
            lambda runner, _question, form, source, _add_another_index, _action, _check_entries: url_for(
                "deliver_grant_funding.check_your_answers",
                grant_id=runner.submission.grant.id,
                submission_id=runner.submission.id,
                form_id=form.id if form else runner.form.id if runner.form else None,
                source=source,
            )
        ),
        FormRunnerState.VIEW_REPORT_PAGE: (
            lambda runner, _question, _form, source, _add_another_index, _action, _check_entries: url_for(
                "deliver_grant_funding.view_submission",
                grant_id=runner.submission.grant.id,
                submission_id=runner.submission.id,
            )
        ),
    }


class AGFFormRunner(FormRunner):
    url_map: ClassVar[TRunnerUrlMap] = {
        FormRunnerState.QUESTION: (
            lambda runner, question, _form, source, add_another_index, action, check_entries: url_for(
                "access_grant_funding.ask_a_question",
                organisation_id=runner.submission.submission.grant_recipient.organisation.id,
                grant_id=runner.submission.submission.grant_recipient.grant.id,
                collection_type=runner.submission.collection.type,
                submission_id=runner.submission.id,
                question_id=question.id if question else None,
                source=source,
                add_another_index=add_another_index,
                action=action if action else None,
                check_entries=check_entries,
            )
        ),
        FormRunnerState.TASKLIST: (
            lambda runner, _question, _form, _source, _add_another_index, _action, _check_entries: url_for(
                "access_grant_funding.tasklist",
                organisation_id=runner.submission.submission.grant_recipient.organisation.id,
                grant_id=runner.submission.submission.grant_recipient.grant.id,
                collection_type=runner.submission.collection.type,
                submission_id=runner.submission.id,
            )
        ),
        FormRunnerState.CHECK_YOUR_ANSWERS: (
            lambda runner, _question, form, source, _add_another_index, _action, _check_entries: url_for(
                "access_grant_funding.check_your_answers",
                organisation_id=runner.submission.submission.grant_recipient.organisation.id,
                grant_id=runner.submission.submission.grant_recipient.grant.id,
                collection_type=runner.submission.collection.type,
                submission_id=runner.submission.id,
                section_id=form.id if form else runner.form.id if runner.form else None,
                source=source,
            )
        ),
        FormRunnerState.VIEW_REPORT_PAGE: (
            lambda runner, _question, _form, source, _add_another_index, _action, _check_entries: url_for(
                "access_grant_funding.view_locked_submission",
                organisation_id=runner.submission.submission.grant_recipient.organisation.id,
                grant_id=runner.submission.grant.id,
                collection_type=runner.submission.collection.type,
                submission_id=runner.submission.id,
            )
        ),
    }

    @classmethod
    def load(
        cls,
        *,
        submission_id: UUID,
        question_id: UUID | None = None,
        form_id: UUID | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        grant_recipient_id: UUID | None = None,
        is_removing: bool = False,
        is_clearing: bool = False,
        check_entries: int | None = None,
    ) -> "AGFFormRunner":
        form_runner = cast(
            "AGFFormRunner",
            super().load(
                submission_id=submission_id,
                question_id=question_id,
                form_id=form_id,
                source=source,
                add_another_index=add_another_index,
                grant_recipient_id=grant_recipient_id,
                is_removing=is_removing,
                is_clearing=is_clearing,
                check_entries=check_entries,
            ),
        )

        grant_recipient = form_runner.submission.grant_recipient
        if form_runner.submission.has_missing_referenced_data_for_grant_recipient():
            raise RedirectException(
                url_for(
                    "access_grant_funding.collection_unavailable",
                    organisation_id=grant_recipient.organisation_id,
                    grant_id=grant_recipient.grant_id,
                    collection_id=form_runner.submission.collection_id,
                )
            )

        return form_runner


class EligibilityFormRunner(FormRunner):
    @classmethod
    def load(
        cls,
        *,
        submission_id: UUID,
        question_id: UUID | None = None,
        form_id: UUID | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        grant_recipient_id: UUID | None = None,
        is_removing: bool = False,
        is_clearing: bool = False,
        check_entries: int | None = None,
    ) -> "EligibilityFormRunner":
        form_runner = cast(
            "EligibilityFormRunner",
            super().load(
                submission_id=submission_id,
                question_id=question_id,
                form_id=form_id,
                source=source,
                add_another_index=add_another_index,
                grant_recipient_id=grant_recipient_id,
                is_removing=is_removing,
                is_clearing=is_clearing,
                check_entries=check_entries,
            ),
        )

        if form_runner.form and not form_runner.form.is_eligibility_section:
            current_app.logger.warning(
                "EligibilityFormRunner loaded a question belonging to form_id=%(form_id)s, which is not an "
                "eligibility section",
                {"form_id": form_runner.form.id},
            )
            abort(404)

        return form_runner

    @property
    def can_edit(self) -> bool:
        # Eligibility questions are answered against an unclaimed submission with no grant_recipient yet, so
        # the base class's org/grant_recipient permission check doesn't apply here.
        if self.submission.in_answers_locked_state:
            return False
        return True

    @property
    def show_back_link(self) -> bool:
        if not self.form:
            return False

        form_first_question = self.submission.get_first_question_for_form(self.form)
        if not form_first_question or not self.questions:
            return False

        current_page_first_question = self.questions[0]
        is_not_index_0 = self.add_another_index is not None and self.add_another_index > 0
        is_a_different_question_to_the_forms_first = current_page_first_question.id != form_first_question.id
        return is_a_different_question_to_the_forms_first or is_not_index_0

    def to_url(
        self,
        state: FormRunnerState,
        *,
        question: Question | None = None,
        form: Form | None = None,
        source: FormRunnerState | None = None,
        add_another_index: int | None = None,
        action: str | None = None,
    ) -> str:
        # Eligibility sections have no tasklist or report page to route to. Raise error if they are hit.
        if state in (FormRunnerState.TASKLIST, FormRunnerState.VIEW_REPORT_PAGE):
            raise RuntimeError(f"Eligibility sections don't support {state}")

        return super().to_url(
            state, question=question, form=form, source=source, add_another_index=add_another_index, action=action
        )

    url_map: ClassVar[TRunnerUrlMap] = {
        FormRunnerState.QUESTION: (
            lambda runner, question, _form, _source, add_another_index, action, check_entries: url_for(
                "access_grant_funding.public_sign_up_eligibility_question",
                grant_slug=runner.submission.collection.grant.slug,
                collection_slug=runner.submission.collection.slug,
                question_id=question.id if question else None,
                add_another_index=add_another_index,
                action=action if action else None,
                check_entries=check_entries,
            )
        ),
        # Eligibility sections have no tasklist - `to_url` raises before this is ever reached.
        FormRunnerState.TASKLIST: (
            lambda _runner, _question, _form, _source, _add_another_index, _action, _check_entries: ""
        ),
        # next_url falls back to this state once all eligibility questions have been answered
        FormRunnerState.CHECK_YOUR_ANSWERS: (
            lambda runner, _question, _form, _source, _add_another_index, _action, _check_entries: url_for(
                "access_grant_funding.eligible_to_apply",
                grant_slug=runner.submission.collection.grant.slug,
                collection_slug=runner.submission.collection.slug,
            )
        ),
        # Eligibility sections have no report page - `to_url` raises before this is ever reached.
        FormRunnerState.VIEW_REPORT_PAGE: (
            lambda _runner, _question, _form, _source, _add_another_index, _action, _check_entries: ""
        ),
    }
