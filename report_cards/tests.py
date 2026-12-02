from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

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


class SampleDataTests(TestCase):
    def test_sample_data_is_available_and_models_are_registered(self):
        self.assertGreaterEqual(Student.objects.count(), 5)
        self.assertGreaterEqual(Subject.objects.count(), 3)
        self.assertGreaterEqual(Question.objects.count(), 10)
        self.assertTrue(
            all(subject.questions.count() >= 5 for subject in Subject.objects.all())
        )
        self.assertGreaterEqual(TestAttempt.objects.count(), 3)
        self.assertTrue(TestResult.objects.exists())
        self.assertTrue(
            all(
                result.question.subject_id == result.attempt.subject_id
                for result in TestResult.objects.select_related(
                    "question", "attempt__subject"
                )
            )
        )
        self.assertTrue(
            all(
                Question.objects.filter(subject=subject).exists()
                for subject in Subject.objects.all()
            )
        )
        self.assertTrue(
            all(
                admin.site.is_registered(model)
                for model in (
                    Admin,
                    ContactMessage,
                    Student,
                    StudentProfileChange,
                    Subject,
                    Question,
                    Option,
                    TestAttempt,
                    TestResult,
                )
            )
        )
        self.assertTrue(
            all(question.options.count() == 4 for question in Question.objects.all())
        )
        self.assertTrue(
            all(
                question.options.filter(is_answer=True).count() == 1
                for question in Question.objects.all()
            )
        )


class AuthenticationTests(TestCase):
    def create_user(self, username, *, is_staff=False):
        return get_user_model().objects.create_user(
            username=username,
            password="secure-test-password",
            is_staff=is_staff,
        )

    def test_login_redirects_admin_to_admin_dashboard(self):
        user = self.create_user("testadmin", is_staff=True)

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )

        self.assertRedirects(response, reverse("admin_dashboard"))
        self.assertEqual(self.client.get(reverse("admin_dashboard")).status_code, 200)

    def test_login_redirects_student_to_student_dashboard(self):
        user = self.create_user("teststudent")
        Student.objects.create(
            user=user,
            name="Test Student",
            email="student@example.com",
            phone="555-0100",
        )

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )

        self.assertRedirects(response, reverse("student_otp_verify"))
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        otp = StudentOTP.objects.get(student__user=user)
        response = self.client.post(
            reverse("student_otp_verify"),
            {"code": otp.code},
        )
        self.assertRedirects(response, reverse("student_dashboard"))
        dashboard = self.client.get(reverse("student_dashboard"))
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, "Test Student")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_student_login_creates_and_emails_expiring_otp(self):
        user = self.create_user("otpstudent")
        student = Student.objects.create(
            user=user,
            name="OTP Student",
            email="otpstudent@example.com",
            phone="555-0102",
        )

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )

        self.assertRedirects(response, reverse("student_otp_verify"))
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        otp = StudentOTP.objects.get(student=student)
        self.assertRegex(otp.code, r"^\d{6}$")
        self.assertGreater(otp.expires_at, timezone.now())
        self.assertLessEqual(
            otp.expires_at,
            timezone.now() + timedelta(minutes=10),
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [student.email])
        self.assertIn(otp.code, mail.outbox[0].body)

        response = self.client.post(
            reverse("student_otp_verify"),
            {"code": otp.code},
        )
        self.assertRedirects(response, reverse("student_dashboard"))
        self.assertFalse(StudentOTP.objects.filter(student=student).exists())
        self.assertEqual(
            self.client.get(reverse("student_dashboard")).status_code,
            200,
        )

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_expired_student_otp_does_not_log_in(self):
        user = self.create_user("expiredotpstudent")
        student = Student.objects.create(
            user=user,
            name="Expired OTP Student",
            email="expired@example.com",
            phone="555-0103",
        )
        self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )
        otp = StudentOTP.objects.get(student=student)

        with patch("report_cards.views.timezone.now", return_value=otp.expires_at):
            response = self.client.post(
                reverse("student_otp_verify"),
                {"code": otp.code},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "That code is incorrect or has expired.")
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertRedirects(
            self.client.get(reverse("student_dashboard")),
            f"{reverse('login')}?next={reverse('student_dashboard')}",
        )

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_resend_otp_enforces_cooldown_and_sends_a_new_code_afterward(self):
        user = self.create_user("resendotpstudent")
        student = Student.objects.create(
            user=user,
            name="Resend OTP Student",
            email="resend@example.com",
            phone="555-0104",
        )
        self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )
        original_otp = StudentOTP.objects.get(student=student)

        response = self.client.get(reverse("student_otp_verify"))
        self.assertContains(response, "disabled")
        self.assertContains(response, "You can request another code in")
        response = self.client.post(reverse("resend_student_otp"))
        self.assertRedirects(
            response,
            reverse("student_otp_verify"),
            fetch_redirect_response=False,
        )
        self.assertEqual(StudentOTP.objects.filter(student=student).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(
            self.client.get(reverse("student_otp_verify")),
            "Please wait for the cooldown to finish",
        )

        StudentOTP.objects.filter(pk=original_otp.pk).update(
            created_at=timezone.now() - timedelta(seconds=61),
        )
        response = self.client.post(reverse("resend_student_otp"))
        self.assertRedirects(
            response,
            reverse("student_otp_verify"),
            fetch_redirect_response=False,
        )
        self.assertEqual(StudentOTP.objects.filter(student=student).count(), 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertContains(
            self.client.get(reverse("student_otp_verify")),
            "A new verification code has been sent",
        )

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_invalid_student_login_does_not_create_or_email_otp(self):
        user = self.create_user("invalidotpstudent")
        Student.objects.create(
            user=user,
            name="OTP Student",
            email="otpstudent@example.com",
            phone="555-0102",
        )

        self.client.post(
            reverse("login"),
            {"username": user.username, "password": "wrong-password"},
        )

        self.assertFalse(StudentOTP.objects.exists())
        self.assertEqual(mail.outbox, [])

    @patch("report_cards.views.send_mail", return_value=0)
    def test_student_login_is_rejected_when_otp_email_cannot_be_sent(self, send_mail):
        user = self.create_user("undeliverableotp")
        student = Student.objects.create(
            user=user,
            name="OTP Student",
            email="otpstudent@example.com",
            phone="555-0102",
        )

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "We couldn't email your OTP. Please try signing in again later.",
            response.context["form"].non_field_errors(),
        )
        self.assertFalse(StudentOTP.objects.filter(student=student).exists())
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        send_mail.assert_called_once()

    def test_linked_admin_profile_receives_admin_dashboard(self):
        user = self.create_user("profileadmin")
        Admin.objects.create(
            user=user,
            name="Profile Admin",
            email="admin@example.com",
            phone="555-0101",
        )

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "secure-test-password"},
        )

        self.assertRedirects(response, reverse("admin_dashboard"))
        self.assertEqual(self.client.get(reverse("admin_dashboard")).status_code, 200)

    def test_admin_dashboard_requires_an_admin_role(self):
        self.create_user("teststudent")
        self.client.login(username="teststudent", password="secure-test-password")

        response = self.client.get(reverse("admin_dashboard"))

        self.assertEqual(response.status_code, 403)

    def test_admin_dashboard_displays_registered_students_and_question_count(self):
        user = self.create_user("dashboardadmin", is_staff=True)
        student_user = self.create_user("registeredstudent")
        Student.objects.create(
            user=student_user,
            name="Registered Student",
            email="registered@example.com",
            phone="555-0100",
        )
        subject = Subject.objects.create(name="Dashboard Test Subject")
        Question.objects.create(subject=subject, question_text="A dashboard question?")
        self.client.force_login(user)

        response = self.client.get(reverse("admin_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Registered students")
        self.assertContains(response, "Total questions")
        self.assertEqual(
            response.context["registered_student_count"],
            Student.objects.filter(user__isnull=False).count(),
        )
        self.assertEqual(response.context["question_count"], Question.objects.count())
        self.assertContains(response, reverse("contact_message_list"))

    def test_admin_can_create_question_with_four_options_for_selected_subject(self):
        admin_user = self.create_user("questionadmin", is_staff=True)
        subject = Subject.objects.create(name="Question Form Subject")
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("question_create"),
            {
                "subject": subject.pk,
                "question_text": "Which number is even?",
                "explanation": "Even numbers are divisible by two.",
                "option_a": "3",
                "option_b": "5",
                "option_c": "8",
                "option_d": "9",
                "correct_option": "C",
            },
        )

        question = Question.objects.get(question_text="Which number is even?")
        self.assertRedirects(
            response,
            f"{reverse('question_create')}?subject={subject.pk}",
        )
        self.assertEqual(question.subject, subject)
        self.assertEqual(question.options.count(), 4)
        self.assertEqual(
            question.options.get(is_answer=True).option_text,
            "8",
        )

    def test_question_create_page_filters_questions_by_selected_subject(self):
        admin_user = self.create_user("questionviewer", is_staff=True)
        subject = Subject.objects.create(name="Filtered Question Subject")
        other_subject = Subject.objects.create(name="Other Question Subject")
        question = Question.objects.create(
            subject=subject,
            question_text="Question for the selected subject",
        )
        Question.objects.create(
            subject=other_subject,
            question_text="Question for another subject",
        )
        self.client.force_login(admin_user)

        response = self.client.get(
            reverse("question_create"),
            {"subject": subject.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, question.question_text)
        self.assertNotContains(response, "Question for another subject")

    def test_question_creation_rejects_options_without_a_correct_answer(self):
        admin_user = self.create_user("questionnoansweradmin", is_staff=True)
        subject = Subject.objects.create(name="Question No Answer Subject")
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("question_create"),
            {
                "subject": subject.pk,
                "question_text": "This question needs a correct answer",
                "explanation": "",
                "options-TOTAL_FORMS": "4",
                "options-INITIAL_FORMS": "0",
                "options-MIN_NUM_FORMS": "0",
                "options-MAX_NUM_FORMS": "1000",
                "options-0-option_text": "First option",
                "options-1-option_text": "Second option",
                "options-2-option_text": "",
                "options-3-option_text": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Question.objects.filter(
                question_text="This question needs a correct answer"
            ).exists()
        )
        self.assertIn(
            "Select exactly one correct option.",
            response.context["option_formset"].non_form_errors(),
        )

    def test_admin_can_create_question_and_options_with_checkbox_answer(self):
        admin_user = self.create_user("questionformsetadmin", is_staff=True)
        subject = Subject.objects.create(name="Question Formset Subject")
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("question_create"),
            {
                "subject": subject.pk,
                "question_text": "Which one is correct?",
                "explanation": "A test explanation.",
                "options-TOTAL_FORMS": "4",
                "options-INITIAL_FORMS": "0",
                "options-MIN_NUM_FORMS": "0",
                "options-MAX_NUM_FORMS": "1000",
                "options-0-option_text": "Correct",
                "options-0-is_answer": "on",
                "options-1-option_text": "Incorrect",
                "options-2-option_text": "",
                "options-3-option_text": "",
            },
        )

        question = Question.objects.get(question_text="Which one is correct?")
        self.assertRedirects(
            response,
            f"{reverse('question_create')}?subject={subject.pk}",
        )
        self.assertEqual(question.options.count(), 2)
        self.assertEqual(
            question.options.get(is_answer=True).option_text,
            "Correct",
        )

    def test_question_list_is_paginated_and_searches_options(self):
        admin_user = self.create_user("questionlistadmin", is_staff=True)
        subject = Subject.objects.create(name="Question Listing Subject")
        questions = [
            Question.objects.create(
                subject=subject,
                question_text=f"Question listing item {number}",
            )
            for number in range(12)
        ]
        Option.objects.create(
            question=questions[0],
            option_text="needle option",
        )
        Option.objects.create(
            question=questions[0],
            option_text="another needle",
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("question_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["questions"]), 10)
        self.assertTrue(response.context["is_paginated"])
        self.assertContains(response, "page=2")

        response = self.client.get(reverse("question_list"), {"q": "needle"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["questions"]), 1)
        self.assertEqual(response.context["questions"][0], questions[0])

    def test_admin_can_update_question_add_and_delete_options_then_delete_question(self):
        admin_user = self.create_user("questionupdateadmin", is_staff=True)
        subject = Subject.objects.create(name="Question Update Subject")
        question = Question.objects.create(
            subject=subject,
            question_text="Original question",
            explanation="Original explanation",
        )
        correct_option = Option.objects.create(
            question=question,
            option_text="Original answer",
            is_answer=True,
        )
        removable_option = Option.objects.create(
            question=question,
            option_text="Remove me",
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("question_update", args=(question.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="checkbox"')

        response = self.client.post(
            reverse("question_update", args=(question.pk,)),
            {
                "subject": subject.pk,
                "question_text": "Updated question",
                "explanation": "Updated explanation",
                "options-TOTAL_FORMS": "3",
                "options-INITIAL_FORMS": "2",
                "options-MIN_NUM_FORMS": "0",
                "options-MAX_NUM_FORMS": "1000",
                "options-0-id": correct_option.pk,
                "options-0-question": question.pk,
                "options-0-option_text": "Updated answer",
                "options-0-is_answer": "on",
                "options-1-id": removable_option.pk,
                "options-1-question": question.pk,
                "options-1-option_text": "Remove me",
                "options-1-DELETE": "on",
                "options-2-option_text": "New distractor",
            },
        )

        question.refresh_from_db()
        self.assertRedirects(
            response,
            f"{reverse('question_create')}?subject={subject.pk}",
        )
        self.assertEqual(question.question_text, "Updated question")
        self.assertEqual(question.options.count(), 2)
        self.assertEqual(
            question.options.get(is_answer=True).option_text,
            "Updated answer",
        )
        self.assertTrue(
            question.options.filter(option_text="New distractor").exists()
        )

        response = self.client.post(
            reverse("question_delete", args=(question.pk,)),
        )
        self.assertRedirects(
            response,
            f"{reverse('question_create')}?subject={subject.pk}",
        )
        self.assertFalse(Question.objects.filter(pk=question.pk).exists())
        self.assertFalse(Option.objects.filter(question_id=question.pk).exists())

    def test_students_cannot_create_questions(self):
        student_user = self.create_user("questionstudent")
        self.client.force_login(student_user)

        response = self.client.get(reverse("question_create"))

        self.assertEqual(response.status_code, 403)

    def test_dashboards_require_authentication(self):
        response = self.client.get(reverse("student_dashboard"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('student_dashboard')}",
        )

    def test_logout_uses_django_authentication(self):
        user = self.create_user("testadmin", is_staff=True)
        self.client.force_login(user)

        response = self.client.post(reverse("logout"))

        self.assertRedirects(response, reverse("login"))
        self.assertRedirects(
            self.client.get(reverse("admin_dashboard")),
            f"{reverse('login')}?next={reverse('admin_dashboard')}",
        )

    def test_login_page_has_branded_form(self):
        response = self.client.get(reverse("login"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sign in to continue")
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')


class ProfileAndCatalogTests(TestCase):
    def create_student(self):
        user = get_user_model().objects.create_user(
            username="student",
            password="secure-test-password",
        )
        student = Student.objects.create(
            user=user,
            name="Current Student",
            email="current@example.com",
            phone="555-0100",
        )
        return user, student

    def test_student_profile_view_shows_profile_and_edit_link(self):
        user, student = self.create_student()
        self.client.force_login(user)

        response = self.client.get(reverse("profile"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, student.name)
        self.assertContains(response, reverse("student_profile_edit"))

    def test_student_profile_shows_request_status_and_timestamps(self):
        user, student = self.create_student()
        reviewed_at = timezone.now()
        change = StudentProfileChange.objects.create(
            student=student,
            name="Former Request",
            email="former@example.com",
            phone="555-0111",
            status=StudentProfileChange.Status.REJECTED,
            reviewed_at=reviewed_at,
        )
        self.client.force_login(user)

        response = self.client.get(reverse("profile"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, change.get_status_display())
        self.assertContains(response, change.created_at.strftime("%b"))
        self.assertContains(response, reviewed_at.strftime("%b"))
        self.assertContains(response, "Profile update requests")

    def test_profile_edit_form_starts_with_current_student_details(self):
        user, student = self.create_student()
        self.client.force_login(user)

        response = self.client.get(reverse("student_profile_edit"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'value="{student.name}"')
        self.assertContains(response, f'value="{student.email}"')

    def test_admin_profile_view_uses_admin_record(self):
        user = get_user_model().objects.create_user(
            username="admin",
            password="secure-test-password",
            is_staff=True,
        )
        Admin.objects.create(
            user=user,
            name="Quizopedia Admin",
            email="admin@example.com",
            phone="555-0110",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("profile"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Quizopedia Admin")
        self.assertContains(response, "admin@example.com")

    def test_student_update_is_pending_until_admin_approves(self):
        user, student = self.create_student()
        self.client.force_login(user)

        response = self.client.post(
            reverse("student_profile_edit"),
            {
                "name": "Updated Student",
                "email": "updated@example.com",
                "phone": "555-0199",
            },
        )

        self.assertRedirects(response, reverse("profile"))
        student.refresh_from_db()
        self.assertEqual(student.name, "Current Student")
        change = StudentProfileChange.objects.get(student=student)
        self.assertEqual(change.status, StudentProfileChange.Status.PENDING)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_admin_approval_applies_profile_update_and_emails_student(self):
        _, student = self.create_student()
        change = StudentProfileChange.objects.create(
            student=student,
            name="Updated Student",
            email="updated@example.com",
            phone="555-0199",
        )
        admin_user = get_user_model().objects.create_user(
            username="reviewer",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        dashboard = self.client.get(reverse("admin_dashboard"))
        self.assertContains(dashboard, "Updated Student")
        self.assertContains(dashboard, "Approve")
        self.assertContains(dashboard, "Submitted")
        self.assertContains(dashboard, "Reviewed")
        self.assertContains(dashboard, change.created_at.strftime("%b"))

        response = self.client.post(
            reverse(
                "review_student_profile_change",
                args=(change.id, StudentProfileChange.Status.APPROVED),
            )
        )

        self.assertRedirects(
            response,
            reverse("admin_dashboard"),
            fetch_redirect_response=False,
        )
        student.refresh_from_db()
        change.refresh_from_db()
        self.assertEqual(student.name, "Updated Student")
        self.assertEqual(student.email, "updated@example.com")
        self.assertEqual(change.status, StudentProfileChange.Status.APPROVED)
        self.assertIsNotNone(change.reviewed_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["updated@example.com"])
        self.assertIn("approved", mail.outbox[0].subject)
        self.assertContains(
            self.client.get(reverse("admin_dashboard")),
            "notification emailed",
        )

    def test_admin_dashboard_shows_resolved_request_status_and_review_time(self):
        _, student = self.create_student()
        reviewed_at = timezone.now()
        change = StudentProfileChange.objects.create(
            student=student,
            name="Rejected Student",
            email="rejected@example.com",
            phone="555-0199",
            status=StudentProfileChange.Status.REJECTED,
            reviewed_at=reviewed_at,
        )
        admin_user = get_user_model().objects.create_user(
            username="historyreviewer",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("admin_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, change.get_status_display())
        self.assertContains(response, reviewed_at.strftime("%b"))
        self.assertNotContains(
            response,
            reverse(
                "review_student_profile_change",
                args=(change.id, StudentProfileChange.Status.APPROVED),
            ),
        )

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_admin_rejection_does_not_change_student_profile_and_emails_student(self):
        _, student = self.create_student()
        change = StudentProfileChange.objects.create(
            student=student,
            name="Rejected Student",
            email="rejected@example.com",
            phone="555-0199",
        )
        admin_user = get_user_model().objects.create_user(
            username="reviewer",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse(
                "review_student_profile_change",
                args=(change.id, StudentProfileChange.Status.REJECTED),
            )
        )

        student.refresh_from_db()
        change.refresh_from_db()
        self.assertEqual(student.name, "Current Student")
        self.assertEqual(change.status, StudentProfileChange.Status.REJECTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [student.email])
        self.assertIn("rejected", mail.outbox[0].subject)
        self.assertRedirects(response, reverse("admin_dashboard"))

    def test_admin_can_create_update_and_delete_subjects(self):
        admin_user = get_user_model().objects.create_user(
            username="subjectadmin",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("subject_create"),
            {"name": "History", "description": "Past events and societies."},
        )
        self.assertRedirects(response, reverse("subject_list"))
        subject = Subject.objects.get(name="History")

        response = self.client.post(
            reverse("subject_update", args=(subject.pk,)),
            {"name": "World History", "description": "Global history."},
        )
        self.assertRedirects(response, reverse("subject_list"))
        subject.refresh_from_db()
        self.assertEqual(subject.name, "World History")
        self.assertEqual(subject.description, "Global history.")

        self.assertEqual(
            self.client.get(reverse("subject_delete", args=(subject.pk,))).status_code,
            200,
        )
        response = self.client.post(reverse("subject_delete", args=(subject.pk,)))
        self.assertRedirects(response, reverse("subject_list"))
        self.assertFalse(Subject.objects.filter(pk=subject.pk).exists())

    def test_students_cannot_manage_subjects_and_delete_requires_post(self):
        user, _ = self.create_student()
        subject = Subject.objects.create(name="Protected Subject")
        self.client.force_login(user)

        response = self.client.get(reverse("subject_list"))
        self.assertEqual(response.status_code, 403)

        admin_user = get_user_model().objects.create_user(
            username="subjectdeleteadmin",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)
        response = self.client.get(reverse("subject_delete", args=(subject.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Subject.objects.filter(pk=subject.pk).exists())

    def test_subject_list_searches_and_paginates(self):
        admin_user = get_user_model().objects.create_user(
            username="subjectpagination",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)
        for number in range(12):
            Subject.objects.create(
                name=f"Subject {number:02d}",
                description="Pagination category",
            )

        response = self.client.get(reverse("subject_list"), {"page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_paginated"])
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertLessEqual(len(response.context["subjects"]), 10)

        response = self.client.get(
            reverse("subject_list"),
            {"q": "Pagination"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Subject 00")
        self.assertContains(response, "Subject 09")
        self.assertEqual(response.context["search_query"], "Pagination")

    def test_subject_form_rejects_duplicate_names_and_shows_errors(self):
        admin_user = get_user_model().objects.create_user(
            username="subjectvalidation",
            password="secure-test-password",
            is_staff=True,
        )
        Subject.objects.create(name="Validation Duplicate", description="Numbers")
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("subject_create"),
            {"name": " validation duplicate ", "description": "Duplicate"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A subject with this name already exists.")
        self.assertContains(response, "Please correct the errors below.")
        self.assertEqual(
            Subject.objects.filter(name__iexact="validation duplicate").count(),
            1,
        )

    def test_student_cannot_review_profile_change(self):
        user, student = self.create_student()
        change = StudentProfileChange.objects.create(
            student=student,
            name="Updated Student",
            email="updated@example.com",
            phone="555-0199",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse(
                "review_student_profile_change",
                args=(change.id, StudentProfileChange.Status.APPROVED),
            )
        )

        self.assertEqual(response.status_code, 403)
        change.refresh_from_db()
        self.assertEqual(change.status, StudentProfileChange.Status.PENDING)

    def test_subject_and_question_models_are_related(self):
        subject = Subject.objects.create(
            name="Catalog Test Mathematics",
            description="Numbers and problem solving.",
        )
        question = Question.objects.create(
            subject=subject,
            question_text="What is 2 + 2?",
        )
        answer = Option.objects.create(
            question=question,
            option_text="4",
            is_answer=True,
        )

        self.assertEqual(subject.questions.get(), question)
        self.assertEqual(question.options.get(), answer)


class StudentTestHistoryTests(TestCase):
    def create_student(self, username, name):
        user = get_user_model().objects.create_user(username=username)
        student = Student.objects.create(
            user=user,
            name=name,
            email=f"{username}@example.com",
            phone="555-0100",
        )
        return user, student

    def create_attempt(self, student, subject, question, selected_option):
        attempt = TestAttempt.objects.create(
            student=student,
            subject=subject,
            completed_at=timezone.now(),
        )
        TestResult.objects.create(
            attempt=attempt,
            question=question,
            selected_option=selected_option,
        )
        return attempt

    def setUp(self):
        self.user, self.student = self.create_student(
            "historystudent",
            "History Student",
        )
        self.subject = Subject.objects.create(name="Algebra")
        self.question = Question.objects.create(
            subject=self.subject,
            question_text="What is 2 + 2?",
        )
        self.correct_option = Option.objects.create(
            question=self.question,
            option_text="4",
            is_answer=True,
        )
        self.wrong_option = Option.objects.create(
            question=self.question,
            option_text="5",
        )
        self.client.force_login(self.user)

    def test_dashboard_shows_only_logged_in_students_completed_attempts(self):
        _, other_student = self.create_student("otherhistory", "Other Student")
        other_subject = Subject.objects.create(name="Geography")
        other_question = Question.objects.create(
            subject=other_subject,
            question_text="Where is Rome?",
        )
        other_option = Option.objects.create(
            question=other_question,
            option_text="Italy",
            is_answer=True,
        )
        self.create_attempt(
            self.student,
            self.subject,
            self.question,
            self.correct_option,
        )
        self.create_attempt(other_student, other_subject, other_question, other_option)
        TestAttempt.objects.create(student=self.student, subject=self.subject)

        response = self.client.get(reverse("student_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Algebra")
        self.assertNotContains(response, "Geography")
        self.assertEqual(response.context["paginator"].count, 1)

    def test_dashboard_sorts_scores_and_paginates_history(self):
        attempts = [
            self.create_attempt(
                self.student,
                self.subject,
                self.question,
                self.wrong_option if index == 0 else self.correct_option,
            )
            for index in range(11)
        ]

        response = self.client.get(
            reverse("student_dashboard"),
            {"sort": "score_asc", "page": 2},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(len(response.context["attempts"]), 1)
        self.assertEqual(response.context["attempts"][0].score, 100)
        self.assertContains(response, "sort=score_asc&amp;page=1")

        first_page = self.client.get(
            reverse("student_dashboard"),
            {"sort": "score_asc", "page": 1},
        )
        self.assertEqual(first_page.context["attempts"][0].pk, attempts[0].pk)
        self.assertEqual(first_page.context["attempts"][0].score, 0)

    def test_result_detail_is_owner_only_and_shows_answer_review(self):
        own_attempt = self.create_attempt(
            self.student,
            self.subject,
            self.question,
            self.wrong_option,
        )
        _, other_student = self.create_student("privatehistory", "Private Student")
        other_attempt = self.create_attempt(
            other_student,
            self.subject,
            self.question,
            self.correct_option,
        )

        response = self.client.get(
            reverse("student_test_result", args=(own_attempt.pk,)),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your answer:")
        self.assertContains(response, "Correct answer:")
        self.assertContains(response, "4")
        self.assertEqual(response.context["score_percent"], 0)
        self.assertEqual(
            self.client.get(
                reverse("student_test_result", args=(other_attempt.pk,)),
            ).status_code,
            404,
        )


class StudentTestTakingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="quizstudent")
        self.student = Student.objects.create(
            user=self.user,
            name="Quiz Student",
            email="quizstudent@example.com",
            phone="555-0100",
        )
        self.subject = Subject.objects.create(
            name="Test Biology",
            description="Explore living systems.",
        )
        self.question = Question.objects.create(
            subject=self.subject,
            question_text="Which organ pumps blood?",
        )
        self.correct_option = Option.objects.create(
            question=self.question,
            option_text="Heart",
            is_answer=True,
        )
        self.wrong_option = Option.objects.create(
            question=self.question,
            option_text="Lung",
        )
        self.client.force_login(self.user)

    def test_subject_selection_shows_ready_subjects_and_starts_a_test(self):
        unavailable = Subject.objects.create(name="Unavailable Subject")
        response = self.client.get(reverse("student_subject_selection"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Biology")
        self.assertContains(response, "1 question")
        self.assertNotContains(response, unavailable.name)

        response = self.client.post(
            reverse("student_test_start", args=(self.subject.pk,)),
        )

        attempt = TestAttempt.objects.get(student=self.student, subject=self.subject)
        self.assertRedirects(
            response,
            reverse("student_test_take", args=(attempt.pk,)),
        )
        self.assertEqual(attempt.results.count(), 1)

    def test_test_submission_records_answers_and_completes_attempt(self):
        attempt = TestAttempt.objects.create(
            student=self.student,
            subject=self.subject,
        )
        TestResult.objects.create(attempt=attempt, question=self.question)

        response = self.client.get(reverse("student_test_take", args=(attempt.pk,)))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Which organ pumps blood?")
        self.assertContains(response, "Submit answers")

        response = self.client.post(
            reverse("student_test_take", args=(attempt.pk,)),
            {f"answer_{self.question.pk}": self.correct_option.pk},
        )

        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.completed_at)
        self.assertEqual(
            attempt.results.get().selected_option,
            self.correct_option,
        )
        self.assertRedirects(
            response,
            reverse("student_test_result", args=(attempt.pk,)),
        )
        self.assertEqual(
            self.client.get(reverse("student_test_take", args=(attempt.pk,))).status_code,
            404,
        )

    def test_test_rejects_an_option_from_another_question_without_completing(self):
        other_question = Question.objects.create(
            subject=self.subject,
            question_text="Which organ helps you breathe?",
        )
        other_option = Option.objects.create(
            question=other_question,
            option_text="Heart",
            is_answer=True,
        )
        attempt = TestAttempt.objects.create(
            student=self.student,
            subject=self.subject,
        )
        TestResult.objects.create(attempt=attempt, question=self.question)

        response = self.client.post(
            reverse("student_test_take", args=(attempt.pk,)),
            {f"answer_{self.question.pk}": other_option.pk},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "One of your answers was invalid", status_code=400)
        attempt.refresh_from_db()
        self.assertIsNone(attempt.completed_at)
        self.assertIsNone(attempt.results.get().selected_option)

    def test_test_rejects_malformed_option_id_without_server_error(self):
        attempt = TestAttempt.objects.create(
            student=self.student,
            subject=self.subject,
        )
        TestResult.objects.create(attempt=attempt, question=self.question)

        response = self.client.post(
            reverse("student_test_take", args=(attempt.pk,)),
            {f"answer_{self.question.pk}": "not-an-option"},
        )

        self.assertEqual(response.status_code, 400)
        attempt.refresh_from_db()
        self.assertIsNone(attempt.completed_at)


class ContactMessageTests(TestCase):
    def create_student(self, *, email="student@example.com", profile=True):
        user = get_user_model().objects.create_user(
            username="contactstudent",
            password="secure-test-password",
            email=email,
        )
        student = (
            Student.objects.create(
                user=user,
                name="Contact Student",
                email="profile@example.com",
                phone="555-0100",
            )
            if profile
            else None
        )
        return user, student

    def test_student_can_submit_contact_message_from_dashboard(self):
        user, student = self.create_student()
        self.client.force_login(user)

        dashboard = self.client.get(reverse("student_dashboard"))
        self.assertContains(dashboard, "Contact the administrator")
        self.assertContains(dashboard, 'name="subject"')
        self.assertContains(dashboard, 'name="message"')

        response = self.client.post(
            reverse("student_contact_create"),
            {"subject": "Login help", "message": "I cannot access my quiz."},
        )

        self.assertRedirects(response, reverse("student_dashboard"))
        contact = ContactMessage.objects.get()
        self.assertEqual(contact.user, user)
        self.assertEqual(contact.sender_name, student.name)
        self.assertEqual(contact.sender_email, student.email)
        self.assertEqual(contact.subject, "Login help")
        self.assertEqual(contact.message, "I cannot access my quiz.")

    def test_student_without_profile_uses_account_email(self):
        user, _ = self.create_student(profile=False)
        self.client.force_login(user)

        response = self.client.post(
            reverse("student_contact_create"),
            {"subject": "Question", "message": "Please contact me."},
        )

        self.assertRedirects(response, reverse("student_dashboard"))
        self.assertEqual(ContactMessage.objects.get().sender_email, user.email)

    def test_student_cannot_submit_contact_without_reply_email(self):
        user, _ = self.create_student(email="", profile=False)
        self.client.force_login(user)

        response = self.client.post(
            reverse("student_contact_create"),
            {"subject": "Question", "message": "Please contact me."},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add an email address to your account")
        self.assertFalse(ContactMessage.objects.exists())

    def test_contact_subject_cannot_inject_email_headers(self):
        user, _ = self.create_student()
        self.client.force_login(user)

        response = self.client.post(
            reverse("student_contact_create"),
            {"subject": "Question\r\nBcc: other@example.com", "message": "Help."},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the subject on a single line.")
        self.assertFalse(ContactMessage.objects.exists())

    def test_contact_inbox_is_admin_only(self):
        user, student = self.create_student()
        ContactMessage.objects.create(
            user=user,
            sender_name=student.name,
            sender_email=student.email,
            subject="A question",
            message="A message",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("contact_message_list"))

        self.assertEqual(response.status_code, 403)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_admin_can_reply_and_email_is_recorded(self):
        user, student = self.create_student()
        contact = ContactMessage.objects.create(
            user=user,
            sender_name=student.name,
            sender_email=student.email,
            subject="Quiz access",
            message="I need help signing in.",
        )
        admin_user = get_user_model().objects.create_user(
            username="contactadmin",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        inbox = self.client.get(reverse("contact_message_list"))
        self.assertContains(inbox, contact.subject)
        self.assertContains(inbox, contact.message)
        self.assertContains(inbox, contact.sender_email)
        self.assertContains(inbox, "Pending")
        self.assertContains(inbox, "Send reply by email")

        response = self.client.post(
            reverse("contact_message_reply", args=(contact.pk,)),
            {"reply": "Please try resetting your password."},
        )

        self.assertRedirects(response, reverse("contact_message_list"))
        contact.refresh_from_db()
        self.assertEqual(contact.reply, "Please try resetting your password.")
        self.assertIsNotNone(contact.replied_at)
        inbox = self.client.get(reverse("contact_message_list"))
        self.assertContains(inbox, "Replied")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [student.email])
        self.assertEqual(mail.outbox[0].subject, "Re: Quiz access")
        self.assertEqual(mail.outbox[0].body, contact.reply)

        self.client.post(
            reverse("contact_message_reply", args=(contact.pk,)),
            {"reply": "A second reply"},
        )
        self.assertEqual(len(mail.outbox), 1)

    @patch("report_cards.views.send_mail", side_effect=OSError("SMTP unavailable"))
    def test_reply_is_not_recorded_when_email_cannot_be_sent(self, send_mail):
        user, student = self.create_student()
        contact = ContactMessage.objects.create(
            user=user,
            sender_name=student.name,
            sender_email=student.email,
            subject="Question",
            message="Please help.",
        )
        admin_user = get_user_model().objects.create_user(
            username="failedcontactadmin",
            password="secure-test-password",
            is_staff=True,
        )
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("contact_message_reply", args=(contact.pk,)),
            {"reply": "A reply that cannot be sent."},
            follow=True,
        )

        contact.refresh_from_db()
        self.assertEqual(contact.reply, "")
        self.assertIsNone(contact.replied_at)
        self.assertContains(response, "The reply could not be emailed.")
        send_mail.assert_called_once()

    def test_student_cannot_send_admin_reply(self):
        user, student = self.create_student()
        contact = ContactMessage.objects.create(
            user=user,
            sender_name=student.name,
            sender_email=student.email,
            subject="Question",
            message="Please help.",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse("contact_message_reply", args=(contact.pk,)),
            {"reply": "Unauthorized"},
        )

        self.assertEqual(response.status_code, 403)
        contact.refresh_from_db()
        self.assertEqual(contact.reply, "")


class StudentAdminRegistrationTests(TestCase):
    def setUp(self):
        admin_user = get_user_model().objects.create_superuser(
            username="studentregistrationadmin",
            email="admin@example.com",
            password="secure-admin-password",
        )
        self.client.force_login(admin_user)

    def registration_data(self):
        return {
            "name": "New Student",
            "email": "new.student@example.com",
            "phone": "555-0177",
            "username": "new.student",
            "password1": "GarnetRiver!94Orbit",
            "password2": "GarnetRiver!94Orbit",
            "_save": "Save",
        }

    def test_custom_admin_dashboard_can_register_student(self):
        dashboard = self.client.get(reverse("admin_dashboard"))
        self.assertContains(dashboard, reverse("admin_student_create"))

        page = self.client.get(reverse("admin_student_create"))
        self.assertContains(page, "Create student account")
        self.assertContains(page, 'name="username"')

        data = self.registration_data()
        data.pop("_save")

        response = self.client.post(
            reverse("admin_student_create"),
            data,
        )

        self.assertRedirects(response, reverse("admin_dashboard"))
        student = Student.objects.get(email="new.student@example.com")
        self.assertEqual(student.user.username, "new.student")
        self.assertTrue(student.user.check_password("GarnetRiver!94Orbit"))
        self.assertFalse(student.user.is_staff)

    def test_student_cannot_access_admin_registration_page(self):
        user = get_user_model().objects.create_user(
            username="studentregistrationdenied",
            password="secure-student-password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin_student_create"))

        self.assertEqual(response.status_code, 403)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_admin_registration_creates_linked_student_login(self):
        response = self.client.post(
            reverse("admin:report_cards_student_add"),
            self.registration_data(),
        )

        self.assertEqual(response.status_code, 302)
        student = Student.objects.get(email="new.student@example.com")
        self.assertIsNotNone(student.user)
        self.assertEqual(student.user.username, "new.student")
        self.assertEqual(student.user.email, student.email)
        self.assertTrue(student.user.check_password("GarnetRiver!94Orbit"))
        self.assertFalse(student.user.is_staff)

        login_response = self.client.post(
            reverse("login"),
            {
                "username": student.user.username,
                "password": "GarnetRiver!94Orbit",
            },
        )
        self.assertRedirects(login_response, reverse("student_otp_verify"))
        self.assertTrue(StudentOTP.objects.filter(student=student).exists())
        self.assertEqual(len(mail.outbox), 1)

    def test_admin_registration_rejects_mismatched_passwords(self):
        data = self.registration_data()
        data["password2"] = "DifferentPassword!87"

        response = self.client.post(
            reverse("admin:report_cards_student_add"),
            data,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The two password fields did not match.")
        self.assertFalse(
            Student.objects.filter(email="new.student@example.com").exists()
        )
        self.assertFalse(
            get_user_model().objects.filter(username="new.student").exists()
        )
