from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from account.models import User
from classroom.models import ClassBooking, ClassBookingBatch, TeacherAvailability, TeachingSubject


class BatchBookingCancelTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(username='batch-student', role='user')
        self.other = User.objects.create_user(username='batch-other', role='user')
        self.teacher = User.objects.create_user(username='batch-teacher', role='teacher')
        self.subject = TeachingSubject.objects.create(teacher=self.teacher, title='English',
            description='Test', level='beginner', status='approved')
        self.batch = ClassBookingBatch.objects.create(student=self.student, subject=self.subject,
            total_amount=Decimal('300'))
        self.slots = []
        for day in (1, 2, 3):
            slot = TeacherAvailability.objects.create(teacher=self.teacher,
                date=timezone.localdate() + timedelta(days=day), start_time=time(10), end_time=time(11),
                price=100, is_available=False, is_booked=True)
            self.slots.append(slot)
            ClassBooking.objects.create(batch=self.batch, availability=slot, teacher=self.teacher,
                student=self.student, subject=self.subject, status='reserved', price=100, final_price=100)
        self.client = APIClient()
        self.client.force_authenticate(self.student)
        self.url = reverse('api:batch_booking_cancel', args=[self.batch.pk])

    def test_cancel_unstarted_checkout_releases_all_slots(self):
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['payment_status'], 'failed')
        self.assertFalse(self.batch.bookings.exists())
        for slot in self.slots:
            slot.refresh_from_db()
            self.assertTrue(slot.is_available)
            self.assertFalse(slot.is_booked)
        self.assertEqual(self.client.post(self.url, {}, format='json').status_code, 200)

    def test_other_student_cannot_cancel(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(self.url, {}, format='json').status_code, 404)
        self.assertEqual(self.batch.bookings.count(), 3)

    def test_paid_batch_not_released(self):
        self.batch.payment_status = 'paid'
        self.batch.save(update_fields=['payment_status'])
        self.batch.bookings.update(payment_status='paid')
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['is_paid'])
        self.assertEqual(self.batch.bookings.count(), 3)

    @patch('api.batch_booking_views.requests.post')
    def test_uncertain_gateway_status_preserves_bookings(self, post):
        self.batch.track_id = '12345'
        self.batch.save(update_fields=['track_id'])
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'result': 202}
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.batch.bookings.count(), 3)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.payment_status, 'not_paid')

    @patch('api.batch_booking_views.requests.post')
    def test_confirmed_gateway_cancellation_releases_all_slots(self, post):
        self.batch.track_id = '12345'
        self.batch.save(update_fields=['track_id'])
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'result': 202, 'status': 3}
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['payment_status'], 'failed')
        self.assertFalse(self.batch.bookings.exists())
        self.assertFalse(TeacherAvailability.objects.filter(pk__in=[s.pk for s in self.slots], is_booked=True).exists())

    @patch('api.batch_booking_views.requests.post')
    def test_verify_without_status_uses_inquiry_for_cancelled_track(self, post):
        from unittest.mock import Mock
        self.batch.track_id = '12345'
        self.batch.save(update_fields=['track_id'])
        verify = Mock(status_code=200)
        verify.json.return_value = {'result': 202, 'message': 'transaction failed'}
        inquiry = Mock(status_code=200)
        inquiry.json.return_value = {'result': 100, 'status': 3, 'orderId': str(self.batch.pk)}
        post.side_effect = [verify, inquiry]
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['payment_status'], 'failed')
        self.assertFalse(self.batch.bookings.exists())
        self.assertTrue(post.call_args_list[1].args[0].endswith('/inquiry'))

    @patch('api.batch_booking_views.requests.post')
    def test_still_payable_track_is_not_released(self, post):
        from unittest.mock import Mock
        self.batch.track_id = '12345'
        self.batch.save(update_fields=['track_id'])
        verify = Mock(status_code=200)
        verify.json.return_value = {'result': 202}
        inquiry = Mock(status_code=200)
        inquiry.json.return_value = {'result': 100, 'status': -1}
        post.side_effect = [verify, inquiry]
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.batch.bookings.count(), 3)

    @patch('api.batch_booking_views.requests.post')
    def test_inquiry_for_other_order_does_not_release_slots(self, post):
        from unittest.mock import Mock
        self.batch.track_id = '12345'
        self.batch.save(update_fields=['track_id'])
        verify = Mock(status_code=200)
        verify.json.return_value = {'result': 202}
        inquiry = Mock(status_code=200)
        inquiry.json.return_value = {'result': 100, 'status': 3, 'orderId': str(self.batch.pk + 1)}
        post.side_effect = [verify, inquiry]
        response = self.client.post(self.url, {}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.batch.bookings.count(), 3)
