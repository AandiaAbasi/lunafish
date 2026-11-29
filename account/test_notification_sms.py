from datetime import timedelta, time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from account.models import User, VerificationToken
from account.services import complete_registration, complete_teacher_registration
from account.notification_sms import (
    notify_student_registered, notify_placement_completed, notify_teacher_purchase,
)
from core.models import Contact
from classroom.models import ClassBooking, Course, CourseEnrollment, TeacherAvailability, TeachingSubject
from api.views import InitiatePaymentAPIView, EnrollCourseView


class NotificationSMSTests(TestCase):
    def setUp(self):
        Contact.objects.create(title='Admin SMS', type='sms', value='+989121234567')
        self.student = User.objects.create_user(username='sms-student', role='user', phone='+989123456789')
        self.teacher = User.objects.create_user(username='sms-teacher', role='teacher', phone='+989351234567')
        self.sms = patch('account.notification_sms.send_sms_general', return_value={'status': 1}).start()
        self.addCleanup(patch.stopall)

    def assert_sms(self, recipient, template, phone='09123456789'):
        self.sms.assert_called_once_with(phone_number=recipient, template_id=template,
                                        parameters=[{'name': 'PHONE', 'value': phone}])

    def token(self, role='user', phone='+989121111111'):
        return VerificationToken.objects.create(token='sms-' + role, phone=phone,
            expires_at=timezone.now() + timedelta(minutes=30), target_role=role)

    def test_registration_notifies_admin_once_after_commit(self):
        token = self.token()
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = complete_registration(token.token, password='StrongPass123!')
            self.assertTrue(ok)
            self.sms.assert_not_called()
        self.assert_sms('09121234567', 399880, '09121111111')
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = complete_registration(token.token, password='StrongPass123!')
            self.assertFalse(ok)
        self.assertEqual(self.sms.call_count, 1)

    def test_teacher_registration_does_not_notify_admin(self):
        token = self.token('teacher')
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = complete_teacher_registration(token.token, password='StrongPass123!')
            self.assertTrue(ok)
        self.sms.assert_not_called()

    def test_placement_template_and_normalization(self):
        with self.captureOnCommitCallbacks(execute=True):
            notify_placement_completed(SimpleNamespace(role='user', phone='۰۹۱۲۳۴۵۶۷۸۹'))
        self.assert_sms('09121234567', 514159)

    def test_purchase_sends_to_teacher_not_admin(self):
        with self.captureOnCommitCallbacks(execute=True):
            notify_teacher_purchase(self.student, self.teacher)
        self.assert_sms('09351234567', 446437)

    def test_rollback_does_not_send(self):
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    notify_teacher_purchase(self.student, self.teacher)
                    raise RuntimeError('rollback')
        self.sms.assert_not_called()

    def test_provider_failure_does_not_break_registration(self):
        self.sms.side_effect = TimeoutError('provider unavailable')
        token = self.token()
        with self.captureOnCommitCallbacks(execute=True):
            ok, user = complete_registration(token.token, password='StrongPass123!')
        self.assertTrue(ok)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_missing_admin_contact_or_student_phone_is_skipped(self):
        Contact.objects.filter(type='sms').delete()
        with self.captureOnCommitCallbacks(execute=True):
            notify_student_registered(self.student)
            notify_teacher_purchase(SimpleNamespace(role='user', phone=None), self.teacher)
        self.sms.assert_not_called()

    def test_provider_rejection_does_not_raise(self):
        self.sms.return_value = {'status': 0}
        with self.captureOnCommitCallbacks(execute=True):
            notify_teacher_purchase(self.student, self.teacher)
        self.assert_sms('09351234567', 446437)

    def test_free_session_only_notifies_once(self):
        subject = TeachingSubject.objects.create(teacher=self.teacher, title='English',
            description='Test', level='beginner', status='approved')
        slot = TeacherAvailability.objects.create(teacher=self.teacher,
            date=timezone.localdate() + timedelta(days=1), start_time=time(10), end_time=time(11), price=0)
        booking = ClassBooking.objects.create(availability=slot, teacher=self.teacher,
            student=self.student, subject=subject, status='reserved', price=0, final_price=0)
        factory = APIRequestFactory()
        for _ in range(2):
            request = factory.post('/', {'booking_id': booking.pk}, format='json')
            force_authenticate(request, user=self.student)
            with self.captureOnCommitCallbacks(execute=True):
                response = InitiatePaymentAPIView.as_view()(request, booking_id=booking.pk)
            booking.refresh_from_db()
            self.assertEqual(booking.payment_status, 'paid', response.data)
        self.assert_sms('09351234567', 446437)

    def test_free_course_notifies_once_not_per_session(self):
        subject = TeachingSubject.objects.create(teacher=self.teacher, title='English course',
            description='Test', level='beginner', status='approved')
        course = Course.objects.create(subject=subject, title='Free course', description='Test',
            price=0, session_count=2, status='approved')
        for day in (1, 2):
            TeacherAvailability.objects.create(teacher=self.teacher,
                date=timezone.localdate() + timedelta(days=day), start_time=time(10), end_time=time(11), price=0)
        factory = APIRequestFactory()
        for _ in range(2):
            request = factory.post('/', {}, format='json')
            force_authenticate(request, user=self.student)
            with self.captureOnCommitCallbacks(execute=True):
                response = EnrollCourseView.as_view()(request, course_id=course.pk)
        enrollment = CourseEnrollment.objects.get(course=course, student=self.student)
        self.assertEqual(enrollment.payment_status, 'paid', response.data)
        self.assertEqual(enrollment.bookings.count(), 2)
        self.assert_sms('09351234567', 446437)
