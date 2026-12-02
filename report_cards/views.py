import secrets
import smtplib
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    ExpressionWrapper,
    F,
    FloatField,
    Q,
    Value,
    When,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import (
    ContactMessageForm,
    ContactReplyForm,
    OTPVerificationForm,
    QuestionCreateForm,
    QuestionForm,
    QuestionOptionFormSet,
    QuestionUpdateOptionFormSet,
    StudentRegistrationForm,
    StudentProfileChangeForm,
    SubjectForm,
)
from .models import (
    Admin,
    ContactMessage,
    Option,
    Question,
    Student,
    StudentOTP,
    StudentProfileChange,
    Subject,
    TestAttempt,
    TestResult,
)

OTP_EXPIRATION = timedelta(minutes=10)
OTP_RESEND_COOLDOWN = timedelta(seconds=60)
PENDING_OTP_USER_SESSION_KEY = "pending_otp_user_id"
PENDING_OTP_BACKEND_SESSION_KEY = "pending_otp_backend"
PENDING_OTP_NEXT_SESSION_KEY = "pending_otp_next"


def _is_admin(user):
    return (
        user.is_staff
        or user.is_superuser
        or Admin.objects.filter(user=user).exists()
    )


def _send_student_otp(student):
    otp = StudentOTP.objects.create(
        student=student,
        code=f"{secrets.randbelow(1_000_000):06d}",
        expires_at=timezone.now() + OTP_EXPIRATION,
    )
    try:
        sent_count = send_mail(
            "Your Quizopedia login OTP",
            (
                f"Your one-time password is {otp.code}. "
                f"It expires in {int(OTP_EXPIRATION.total_seconds() // 60)} minutes."
            ),
            None,
            [student.email],
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException):
        otp.delete()
        return False

    if sent_count != 1:
        otp.delete()
        return False

    student.otps.exclude(pk=otp.pk).delete()
    return True


def _pending_otp_student(request):
    user_id = request.session.get(PENDING_OTP_USER_SESSION_KEY)
    backend = request.session.get(PENDING_OTP_BACKEND_SESSION_KEY)
    if user_id is None or backend is None:
        return None, None

    student = (
        Student.objects.select_related("user")
        .filter(user_id=user_id)
        .first()
    )
    return student, backend


def _otp_cooldown_seconds(otp, now):
    if otp is None:
        return 0
    remaining = (otp.created_at + OTP_RESEND_COOLDOWN - now).total_seconds()
    return max(0, int(remaining + 0.999))


class RoleBasedLoginView(LoginView):
    template_name = "registration/login.html"

    def form_valid(self, form):
        user = form.get_user()
        self.request.session.pop(PENDING_OTP_USER_SESSION_KEY, None)
        self.request.session.pop(PENDING_OTP_BACKEND_SESSION_KEY, None)
        self.request.session.pop(PENDING_OTP_NEXT_SESSION_KEY, None)
        student = (
            None
            if _is_admin(user)
            else Student.objects.filter(user=user).first()
        )
        if student:
            now = timezone.now()
            latest_otp = student.otps.order_by("-created_at", "-pk").first()
            if latest_otp is None or _otp_cooldown_seconds(latest_otp, now) == 0:
                if not _send_student_otp(student):
                    form.add_error(
                        None,
                        "We couldn't email your OTP. Please try signing in again later.",
                    )
                    return self.form_invalid(form)

            redirect_url = self.get_redirect_url()
            auth_logout(self.request)
            self.request.session[PENDING_OTP_USER_SESSION_KEY] = user.pk
            self.request.session[PENDING_OTP_BACKEND_SESSION_KEY] = user.backend
            if redirect_url:
                self.request.session[PENDING_OTP_NEXT_SESSION_KEY] = redirect_url
            return redirect("student_otp_verify")

        return super().form_valid(form)

    def get_success_url(self):
        redirect_url = self.get_redirect_url()
        if redirect_url:
            return redirect_url

        if _is_admin(self.request.user):
            return reverse("admin_dashboard")
        return reverse("student_dashboard")


def student_otp_verify(request):
    student, backend = _pending_otp_student(request)
    if student is None:
        request.session.pop(PENDING_OTP_USER_SESSION_KEY, None)
        request.session.pop(PENDING_OTP_BACKEND_SESSION_KEY, None)
        request.session.pop(PENDING_OTP_NEXT_SESSION_KEY, None)
        messages.error(request, "Please sign in again to request a verification code.")
        return redirect("login")

    form = OTPVerificationForm(request.POST or None)
    latest_otp = student.otps.order_by("-created_at", "-pk").first()
    now = timezone.now()
    if request.method == "POST" and form.is_valid():
        code_is_valid = (
            latest_otp is not None
            and latest_otp.expires_at > now
            and secrets.compare_digest(latest_otp.code, form.cleaned_data["code"])
        )
        if not code_is_valid:
            form.add_error("code", "That code is incorrect or has expired.")
        elif not student.user.is_active:
            request.session.pop(PENDING_OTP_USER_SESSION_KEY, None)
            request.session.pop(PENDING_OTP_BACKEND_SESSION_KEY, None)
            request.session.pop(PENDING_OTP_NEXT_SESSION_KEY, None)
            messages.error(request, "This account is inactive. Please contact your school.")
            return redirect("login")
        else:
            redirect_url = request.session.pop(PENDING_OTP_NEXT_SESSION_KEY, None)
            request.session.pop(PENDING_OTP_USER_SESSION_KEY, None)
            request.session.pop(PENDING_OTP_BACKEND_SESSION_KEY, None)
            student.otps.all().delete()
            auth_login(request, student.user, backend=backend)
            return redirect(redirect_url or reverse("student_dashboard"))

    return render(
        request,
        "registration/otp_verify.html",
        {
            "form": form,
            "cooldown_seconds": _otp_cooldown_seconds(latest_otp, now),
            "otp_expired": latest_otp is None or latest_otp.expires_at <= now,
        },
    )


@require_POST
def resend_student_otp(request):
    student, _ = _pending_otp_student(request)
    if student is None:
        request.session.pop(PENDING_OTP_USER_SESSION_KEY, None)
        request.session.pop(PENDING_OTP_BACKEND_SESSION_KEY, None)
        request.session.pop(PENDING_OTP_NEXT_SESSION_KEY, None)
        messages.error(request, "Please sign in again to request a verification code.")
        return redirect("login")

    now = timezone.now()
    latest_otp = student.otps.order_by("-created_at", "-pk").first()
    if _otp_cooldown_seconds(latest_otp, now) > 0:
        messages.error(request, "Please wait for the cooldown to finish before requesting another code.")
    elif not _send_student_otp(student):
        messages.error(request, "We couldn't email your OTP. Please try again later.")
    else:
        messages.success(request, "A new verification code has been sent to your email.")
    return redirect("student_otp_verify")


def home(request):
    if request.user.is_authenticated:
        if _is_admin(request.user):
            return redirect("admin_dashboard")
        return redirect("student_dashboard")
    return redirect("login")


@login_required
def admin_dashboard(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    context = {
        "student_count": Student.objects.count(),
        "admin_count": Admin.objects.count(),
        "contact_message_count": ContactMessage.objects.count(),
        "registered_student_count": Student.objects.filter(
            user__isnull=False
        ).count(),
        "question_count": Question.objects.count(),
        "students": Student.objects.select_related("user").order_by("name")[:6],
        "profile_changes": StudentProfileChange.objects.select_related(
            "student"
        ).order_by("-created_at", "-pk"),
    }
    return render(request, "report_cards/admin_dashboard.html", context)


@login_required
def admin_student_create(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    form = StudentRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            student = form.save(commit=False)
            student.user = form.create_user()
            student.save()
        messages.success(request, "Student account created successfully.")
        return redirect("admin_dashboard")

    return render(
        request,
        "report_cards/student_registration.html",
        {"form": form},
    )


@login_required
def question_list(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    search_query = (request.GET.get("q") or request.GET.get("search") or "").strip()
    questions = Question.objects.select_related("subject").prefetch_related(
        "options"
    )
    if search_query:
        questions = questions.filter(
            Q(question_text__icontains=search_query)
            | Q(subject__name__icontains=search_query)
            | Q(options__option_text__icontains=search_query)
        ).distinct()
    questions = questions.order_by("pk")

    paginator = Paginator(questions, 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "report_cards/question_list.html",
        {
            "questions": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "is_paginated": page_obj.has_other_pages(),
            "search_query": search_query,
        },
    )


@login_required
def question_create(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    selected_subject = Subject.objects.filter(
        pk=(
            request.POST.get("subject")
            if request.method == "POST"
            else request.GET.get("subject")
        )
    ).first()
    form = QuestionForm(
        request.POST or None,
        initial={"subject": selected_subject},
    )
    question = Question(subject=selected_subject)
    option_formset = QuestionOptionFormSet(
        request.POST or None,
        instance=question,
    )

    if request.method == "POST" and "option_a" in request.POST:
        legacy_form = QuestionCreateForm(request.POST)
        if legacy_form.is_valid():
            question = legacy_form.save(commit=False)
            with transaction.atomic():
                question.save()
                for label in ("A", "B", "C", "D"):
                    Option.objects.create(
                        question=question,
                        option_text=legacy_form.cleaned_data[
                            f"option_{label.lower()}"
                        ],
                        is_answer=legacy_form.cleaned_data["correct_option"] == label,
                    )
            messages.success(request, "Question created successfully.")
            return redirect(
                f"{reverse('question_create')}?subject={question.subject_id}"
            )
        form.add_error(None, "Please correct the submitted question and options.")
    elif request.method == "POST":
        form_is_valid = form.is_valid()
        options_are_valid = option_formset.is_valid()
        if form_is_valid and options_are_valid:
            question = form.save(commit=False)
            with transaction.atomic():
                question.save()
                option_formset.instance = question
                option_formset.save()
            messages.success(request, "Question created successfully.")
            return redirect(
                f"{reverse('question_create')}?subject={question.subject_id}"
            )

    questions = (
        selected_subject.questions.prefetch_related("options").order_by("pk")
        if selected_subject
        else Question.objects.none()
    )
    return render(
        request,
        "report_cards/question_create.html",
        {
            "form": form,
            "option_formset": option_formset,
            "editing_question": None,
            "selected_subject": selected_subject,
            "questions": questions,
            "subjects": Subject.objects.order_by("name"),
        },
    )


@login_required
def question_update(request, question_id):
    if not _is_admin(request.user):
        raise PermissionDenied

    question = get_object_or_404(
        Question.objects.select_related("subject"),
        pk=question_id,
    )
    form = QuestionForm(request.POST or None, instance=question)
    option_formset = QuestionUpdateOptionFormSet(
        request.POST or None,
        instance=question,
    )

    if request.method == "POST":
        form_is_valid = form.is_valid()
        options_are_valid = option_formset.is_valid()
        if form_is_valid and options_are_valid:
            with transaction.atomic():
                question = form.save()
                option_formset.instance = question
                option_formset.save()
            messages.success(request, "Question updated successfully.")
            return redirect(
                f"{reverse('question_create')}?subject={question.subject_id}"
            )

    selected_subject = question.subject
    questions = (
        selected_subject.questions.prefetch_related("options").order_by("pk")
    )
    return render(
        request,
        "report_cards/question_create.html",
        {
            "form": form,
            "option_formset": option_formset,
            "editing_question": question,
            "selected_subject": selected_subject,
            "questions": questions,
            "subjects": Subject.objects.order_by("name"),
        },
    )


@login_required
@require_POST
def question_delete(request, question_id):
    if not _is_admin(request.user):
        raise PermissionDenied

    question = get_object_or_404(Question, pk=question_id)
    subject_id = question.subject_id
    question.delete()
    messages.success(request, "Question deleted successfully.")
    return redirect(f"{reverse('question_create')}?subject={subject_id}")


@login_required
def subject_list(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    search_query = (
        request.GET.get("q")
        or request.GET.get("search")
        or ""
    ).strip()
    subjects = Subject.objects.order_by("name")
    if search_query:
        subjects = subjects.filter(
            Q(name__icontains=search_query)
            | Q(description__icontains=search_query)
        )

    paginator = Paginator(subjects, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    return render(
        request,
        "report_cards/subject_list.html",
        {
            "subjects": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "is_paginated": page_obj.has_other_pages(),
            "search_query": search_query,
            "q": search_query,
        },
    )


@login_required
def subject_create(request):
    if not _is_admin(request.user):
        raise PermissionDenied
    form = SubjectForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Subject created successfully.")
        return redirect("subject_list")
    if request.method == "POST":
        messages.error(request, "Please correct the errors below.")
    return render(
        request,
        "report_cards/subject_form.html",
        {"form": form, "is_update": False},
    )


@login_required
def subject_update(request, subject_id):
    if not _is_admin(request.user):
        raise PermissionDenied
    subject = get_object_or_404(Subject, pk=subject_id)
    form = SubjectForm(request.POST or None, instance=subject)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Subject updated successfully.")
        return redirect("subject_list")
    if request.method == "POST":
        messages.error(request, "Please correct the errors below.")
    return render(
        request,
        "report_cards/subject_form.html",
        {"form": form, "is_update": True, "subject": subject},
    )


@login_required
def subject_delete(request, subject_id):
    if not _is_admin(request.user):
        raise PermissionDenied
    subject = get_object_or_404(Subject, pk=subject_id)
    if request.method == "POST":
        subject.delete()
        messages.success(request, "Subject deleted successfully.")
        return redirect("subject_list")
    return render(
        request,
        "report_cards/subject_confirm_delete.html",
        {"subject": subject},
    )


@login_required
def student_dashboard(request):
    student = Student.objects.filter(user=request.user).first()
    return render(
        request,
        "report_cards/student_dashboard.html",
        _student_dashboard_context(
            request,
            student,
            ContactMessageForm(),
        ),
    )


def _available_test_questions(subject):
    return (
        Question.objects.filter(subject=subject)
        .annotate(
            option_count=Count("options"),
            correct_option_count=Count(
                "options",
                filter=Q(options__is_answer=True),
            ),
        )
        .filter(option_count__gte=2, correct_option_count=1)
        .prefetch_related("options")
        .order_by("pk")
    )


@login_required
def student_subject_selection(request):
    if _is_admin(request.user):
        raise PermissionDenied

    student = Student.objects.filter(user=request.user).first()
    subjects = list(Subject.objects.order_by("name"))
    for subject in subjects:
        subject.test_questions = list(_available_test_questions(subject))
    subjects = [subject for subject in subjects if subject.test_questions]

    return render(
        request,
        "report_cards/student_subject_selection.html",
        {"student": student, "subjects": subjects},
    )


@login_required
@require_POST
def student_test_start(request, subject_id):
    if _is_admin(request.user):
        raise PermissionDenied

    student = Student.objects.filter(user=request.user).first()
    if student is None:
        raise PermissionDenied

    subject = get_object_or_404(Subject, pk=subject_id)
    questions = list(_available_test_questions(subject))
    if not questions:
        messages.error(request, "This subject does not have a ready test yet.")
        return redirect("student_subject_selection")

    with transaction.atomic():
        attempt = TestAttempt.objects.create(student=student, subject=subject)
        TestResult.objects.bulk_create(
            [
                TestResult(attempt=attempt, question=question)
                for question in questions
            ]
        )
    return redirect("student_test_take", attempt_id=attempt.pk)


@login_required
def student_test_take(request, attempt_id):
    if _is_admin(request.user):
        raise PermissionDenied

    attempt = get_object_or_404(
        TestAttempt.objects.select_related("subject", "student"),
        pk=attempt_id,
        student__user=request.user,
        completed_at__isnull=True,
    )
    results = list(
        attempt.results.select_related("question", "selected_option")
        .prefetch_related("question__options")
        .order_by("question_id")
    )
    if not results:
        messages.error(request, "This test has no questions to answer.")
        return redirect("student_subject_selection")

    if request.method == "POST":
        selected_options = {}
        for result in results:
            option_id = request.POST.get(f"answer_{result.question_id}")
            if not option_id:
                selected_options[result.pk] = None
                continue
            try:
                option_pk = int(option_id)
            except ValueError:
                option_pk = None
            option = (
                Option.objects.filter(
                    pk=option_pk,
                    question_id=result.question_id,
                ).first()
                if option_pk is not None
                else None
            )
            if option is None:
                messages.error(
                    request,
                    "One of your answers was invalid. Please review the options and try again.",
                )
                return render(
                    request,
                    "report_cards/student_test_take.html",
                    {"attempt": attempt, "results": results},
                    status=400,
                )
            selected_options[result.pk] = option

        with transaction.atomic():
            for result in results:
                result.selected_option = selected_options[result.pk]
                result.save(update_fields=("selected_option",))
            attempt.completed_at = timezone.now()
            attempt.save(update_fields=("completed_at",))
        return redirect("student_test_result", attempt_id=attempt.pk)

    return render(
        request,
        "report_cards/student_test_take.html",
        {"attempt": attempt, "results": results},
    )


def _student_dashboard_context(request, student, contact_form):
    sort_options = {
        "date_desc": ("-completed_at", "-pk"),
        "date_asc": ("completed_at", "pk"),
        "subject_asc": ("subject__name", "-completed_at", "-pk"),
        "subject_desc": ("-subject__name", "-completed_at", "-pk"),
        "score_desc": ("-score", "-completed_at", "-pk"),
        "score_asc": ("score", "-completed_at", "-pk"),
    }
    sort = request.GET.get("sort", "date_desc")
    if sort not in sort_options:
        sort = "date_desc"

    attempts = TestAttempt.objects.none()
    if student:
        attempts = (
            TestAttempt.objects.filter(
                student=student,
                completed_at__isnull=False,
            )
            .select_related("subject")
            .annotate(
                result_count=Count("results", distinct=True),
                correct_count=Count(
                    "results",
                    filter=Q(results__selected_option__is_answer=True),
                    distinct=True,
                ),
            )
            .annotate(
                score=Case(
                    When(
                        result_count__gt=0,
                        then=ExpressionWrapper(
                            F("correct_count") * 100.0 / F("result_count"),
                            output_field=FloatField(),
                        ),
                    ),
                    default=Value(0.0),
                    output_field=FloatField(),
                )
            )
            .order_by(*sort_options[sort])
        )

    paginator = Paginator(attempts, 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    for attempt in page_obj.object_list:
        attempt.score_percent = round(attempt.score, 1)

    return {
        "student": student,
        "display_name": (
            student.name
            if student
            else request.user.get_full_name() or request.user.get_username()
        ),
        "contact_form": contact_form,
        "attempts": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "is_paginated": page_obj.has_other_pages(),
        "sort": sort,
    }


@login_required
def student_test_result(request, attempt_id):
    attempt = get_object_or_404(
        TestAttempt.objects.select_related("subject", "student"),
        pk=attempt_id,
        student__user=request.user,
        completed_at__isnull=False,
    )
    results = list(
        attempt.results.select_related(
            "question",
            "selected_option",
        )
        .prefetch_related("question__options")
        .order_by("question_id")
    )
    correct_count = sum(result.is_correct for result in results)
    result_count = len(results)
    return render(
        request,
        "report_cards/student_test_result.html",
        {
            "attempt": attempt,
            "results": results,
            "correct_count": correct_count,
            "result_count": result_count,
            "score_percent": (
                round(correct_count * 100 / result_count, 1)
                if result_count
                else 0
            ),
            "sort": request.GET.get("sort", "date_desc"),
            "page": request.GET.get("page", "1"),
        },
    )


@login_required
@require_POST
def student_contact_create(request):
    if _is_admin(request.user):
        raise PermissionDenied

    form = ContactMessageForm(request.POST)
    student = Student.objects.filter(user=request.user).first()
    if form.is_valid():
        sender_email = student.email if student else request.user.email
        if not sender_email:
            form.add_error(
                None,
                "Add an email address to your account before contacting the administrator.",
            )
        else:
            contact_message = form.save(commit=False)
            contact_message.user = request.user
            contact_message.sender_name = (
                student.name
                if student
                else request.user.get_full_name() or request.user.get_username()
            )
            contact_message.sender_email = sender_email
            contact_message.save()
            messages.success(
                request,
                "Your message has been sent to the administrator.",
            )
            return redirect("student_dashboard")

    return render(
        request,
        "report_cards/student_dashboard.html",
        _student_dashboard_context(request, student, form),
    )


@login_required
def contact_message_list(request):
    if not _is_admin(request.user):
        raise PermissionDenied

    return render(
        request,
        "report_cards/contact_message_list.html",
        {"contact_messages": ContactMessage.objects.select_related("user").all()},
    )


@login_required
@require_POST
def contact_message_reply(request, message_id):
    if not _is_admin(request.user):
        raise PermissionDenied

    contact_message = get_object_or_404(ContactMessage, pk=message_id)
    if contact_message.replied_at is not None:
        messages.error(request, "A reply has already been sent for this message.")
        return redirect("contact_message_list")

    form = ContactReplyForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a reply before sending.")
        return redirect("contact_message_list")

    reply = form.cleaned_data["reply"]
    try:
        sent_count = send_mail(
            f"Re: {contact_message.subject}",
            reply,
            None,
            [contact_message.sender_email],
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException):
        sent_count = 0

    if sent_count != 1:
        messages.error(
            request,
            "The reply could not be emailed. Please try again.",
        )
        return redirect("contact_message_list")

    contact_message.reply = reply
    contact_message.replied_at = timezone.now()
    contact_message.save(update_fields=("reply", "replied_at"))
    messages.success(request, "Your reply was emailed to the student.")
    return redirect("contact_message_list")


@login_required
def profile(request):
    if _is_admin(request.user):
        admin_profile = Admin.objects.filter(user=request.user).first()
        return render(
            request,
            "report_cards/profile.html",
            {
                "is_admin_profile": True,
                "profile_name": (
                    admin_profile.name
                    if admin_profile
                    else request.user.get_full_name() or request.user.get_username()
                ),
                "profile_email": (
                    admin_profile.email if admin_profile else request.user.email
                ),
                "profile_phone": admin_profile.phone if admin_profile else "",
            },
        )

    student = Student.objects.filter(user=request.user).first()
    return render(
        request,
        "report_cards/profile.html",
        {
            "is_admin_profile": False,
            "student": student,
            "profile_changes": (
                student.profile_changes.order_by("-created_at", "-pk")
                if student
                else StudentProfileChange.objects.none()
            ),
            "profile_name": (
                student.name
                if student
                else request.user.get_full_name() or request.user.get_username()
            ),
            "profile_email": student.email if student else request.user.email,
            "profile_phone": student.phone if student else "",
        },
    )


@login_required
def student_profile_edit(request):
    if _is_admin(request.user):
        raise PermissionDenied

    student = Student.objects.filter(user=request.user).first()
    if student is None:
        raise PermissionDenied

    pending_change = student.profile_changes.filter(
        status=StudentProfileChange.Status.PENDING
    ).first()
    form = StudentProfileChangeForm(
        request.POST or None,
        instance=pending_change,
        initial=(
            None
            if pending_change
            else {
                "name": student.name,
                "email": student.email,
                "phone": student.phone,
            }
        ),
    )
    if request.method == "POST" and form.is_valid():
        change = form.save(commit=False)
        change.student = student
        change.status = StudentProfileChange.Status.PENDING
        change.save()
        messages.success(request, "Your profile update was submitted for admin approval.")
        return redirect("profile")

    return render(
        request,
        "report_cards/student_profile_edit.html",
        {"form": form, "student": student, "pending_change": pending_change},
    )


@login_required
@require_POST
def review_student_profile_change(request, change_id, decision):
    if not _is_admin(request.user):
        raise PermissionDenied
    if decision not in (
        StudentProfileChange.Status.APPROVED,
        StudentProfileChange.Status.REJECTED,
    ):
        raise PermissionDenied

    change = get_object_or_404(
        StudentProfileChange.objects.select_related("student"),
        pk=change_id,
        status=StudentProfileChange.Status.PENDING,
    )
    with transaction.atomic():
        if decision == StudentProfileChange.Status.APPROVED:
            change.student.name = change.name
            change.student.email = change.email
            change.student.phone = change.phone
            change.student.save(update_fields=("name", "email", "phone"))
        change.status = decision
        change.reviewed_at = timezone.now()
        change.save(update_fields=("status", "reviewed_at"))
    try:
        sent_count = send_mail(
            f"Your Quizopedia profile update was {change.get_status_display().lower()}",
            (
                f"Hello {change.student.name},\n\n"
                f"Your profile update request submitted on "
                f"{change.created_at:%B %d, %Y} was "
                f"{change.get_status_display().lower()}."
            ),
            None,
            [change.student.email],
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException):
        sent_count = 0

    if sent_count == 1:
        messages.success(
            request,
            f"Student profile change {change.get_status_display().lower()} and notification emailed.",
        )
    else:
        messages.error(
            request,
            f"Student profile change {change.get_status_display().lower()}, but the notification email could not be sent.",
        )
    return redirect("admin_dashboard")
