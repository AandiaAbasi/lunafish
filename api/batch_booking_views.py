"""Multi-slot checkout using the existing Zibal merchant and handoff page."""
import logging
from decimal import Decimal
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.notification_sms import notify_teacher_purchase
from classroom.models import (
    ClassBooking, ClassBookingBatch, ClassRevenue, StudentTransaction,
    TeacherAvailability, TeachingSubject, TeacherWallet,
)
from .views import (
    _zibal_callback_source, _zibal_json, _zibal_payment_start_url,
    _zibal_rial_to_toman, _zibal_toman_to_rial,
)

logger = logging.getLogger(__name__)


class BatchBookingSerializer(serializers.Serializer):
    subject = serializers.IntegerField(min_value=1)
    availability_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False)

    def validate_availability_ids(self, value):
        return sorted(set(value))


def error(message, code=400):
    return Response({'success': False, 'error': message}, status=code)


def batch_data(batch):
    bookings = list(batch.bookings.order_by('pk').values('id', 'availability_id', 'availability__date',
        'availability__start_time', 'availability__end_time', 'price', 'final_price'))
    return {
        'id': batch.pk,
        'booking_ids': [row['id'] for row in bookings],
        'slots': [{
            'id': row['availability_id'], 'date': str(row['availability__date']),
            'start_time': str(row['availability__start_time']), 'end_time': str(row['availability__end_time']),
            'price': str(row['price']), 'final_price': str(row['final_price']),
        } for row in bookings],
        'final_price': str(batch.total_amount),
        'payment_status': batch.payment_status,
        'is_paid': batch.payment_status == 'paid',
        'has_payment_track': bool(batch.track_id),
    }


class CreateBatchBookingAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role != 'user':
            return error(_('تنها دانش‌آموزان می‌توانند کلاس خریداری کنند'), 403)
        serializer = serializers.IntegerField(min_value=1)
        try:
            subject_id = serializer.run_validation(request.query_params.get('subject'))
        except serializers.ValidationError:
            return error(_('موضوع آموزشی نامعتبر است'))
        batches = ClassBookingBatch.objects.filter(student=request.user, subject_id=subject_id,
                                                   payment_status='not_paid').order_by('-pk')
        return Response({'success': True, 'data': [batch_data(batch) for batch in batches]})

    def post(self, request):
        if request.user.role != 'user':
            return error(_('تنها دانش‌آموزان می‌توانند کلاس خریداری کنند'), 403)
        serializer = BatchBookingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data['availability_ids']
        subject_id = serializer.validated_data['subject']
        try:
            with transaction.atomic():
                # Lock all selected slots in a stable order before reserving any.
                slots = list(TeacherAvailability.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
                if len(slots) != len(ids):
                    return error(_('بازه زمانی یافت نشد'), 404)
                subject = TeachingSubject.objects.filter(pk=subject_id, is_active=True).first()
                if subject is None:
                    return error(_('موضوع آموزشی یافت نشد'), 404)
                if any(slot.teacher_id != subject.teacher_id for slot in slots):
                    return error(_('زمان انتخاب‌شده با مدرس موضوع مطابقت ندارد.'))
                existing = list(ClassBooking.objects.filter(availability_id__in=ids).order_by('pk'))
                if existing:
                    batch_id = existing[0].batch_id
                    if (batch_id and len(existing) == len(ids)
                            and all(row.batch_id == batch_id and row.student_id == request.user.pk
                                    and row.subject_id == subject_id for row in existing)):
                        batch = ClassBookingBatch.objects.get(pk=batch_id)
                        actual_ids = set(batch.bookings.values_list('availability_id', flat=True))
                        if actual_ids == set(ids) and batch.payment_status != 'failed':
                            return Response({'success': True, 'data': batch_data(batch)})
                    return error(_('حداقل یکی از زمان‌ها قبلاً رزرو شده است'), 409)
                if any(not slot.is_available or slot.is_booked or slot.is_expired or slot.is_past() for slot in slots):
                    return error(_('یکی از زمان‌های انتخاب‌شده دیگر در دسترس نیست'), 409)
                prices = [(slot.price, slot.discount_price if slot.discount_price is not None else slot.price)
                          for slot in slots]
                if any(final < 0 for _, final in prices):
                    return error(_('مبلغ رزرو نامعتبر است'))
                batch = ClassBookingBatch.objects.create(
                    student=request.user, subject=subject,
                    total_amount=sum((final for _, final in prices), Decimal('0')),
                )
                # Like existing course bookings, create explicit rows without premature revenue signals.
                ClassBooking.objects.bulk_create([
                    ClassBooking(batch=batch, availability=slot, student=request.user, teacher_id=subject.teacher_id,
                                 subject=subject, status='reserved', price=original,
                                 discount_amount=original-final, final_price=final)
                    for slot, (original, final) in zip(slots, prices)
                ])
                TeacherAvailability.objects.filter(pk__in=ids).update(is_booked=True, is_available=False)
                return Response({'success': True, 'data': batch_data(batch)}, status=201)
        except IntegrityError:
            return error(_('یکی از زمان‌های انتخاب‌شده قبلاً رزرو شده است'), 409)


def _finalize(batch):
    """Caller holds the batch row lock in an atomic transaction."""
    if batch.payment_status == 'paid':
        return
    bookings = list(batch.bookings.select_for_update().select_related('availability', 'subject', 'student', 'teacher').order_by('pk'))
    if (not bookings or any(b.status != 'reserved' or b.payment_status != 'not_paid'
                            or b.teacher_id != bookings[0].teacher_id for b in bookings)
            or sum((b.final_price for b in bookings), Decimal('0')) != batch.total_amount):
        raise ValueError('Batch bookings do not match checkout')
    paid_at = timezone.now()
    wallet, _ = TeacherWallet.objects.get_or_create(teacher_id=bookings[0].teacher_id)
    TeacherWallet.objects.select_for_update().get(pk=wallet.pk)
    for booking in bookings:
        booking.paid_amount = booking.final_price
        booking.payment_status = 'paid'
        booking.payment_ref = batch.track_id
        booking.paid_at = paid_at
        booking.save(update_fields=['paid_amount', 'payment_status', 'payment_ref', 'paid_at'])
        ClassRevenue.objects.get_or_create(
            booking=booking,
            defaults={'teacher': booking.teacher, 'original_price': booking.price,
                      'discount_amount': booking.discount_amount, 'total_amount': booking.final_price,
                      'platform_fee_percentage': 30, 'platform_fee': booking.final_price * Decimal('0.3'),
                      'teacher_share': booking.final_price * Decimal('0.7'), 'is_confirmed': False},
        )
        StudentTransaction.objects.get_or_create(
            student=booking.student, transaction_type='class_payment', booking=booking,
            defaults={'amount': booking.final_price, 'status': 'completed', 'payment_date': paid_at,
                      'description': f'پرداخت کلاس {booking.subject.title} - تاریخ: {booking.availability.date}'},
        )
    batch.payment_status = 'paid'
    batch.paid_at = paid_at
    batch.save(update_fields=['payment_status', 'paid_at'])
    notify_teacher_purchase(batch.student, bookings[0].teacher)


def _payment_data(batch):
    return {'success': True, 'data': {
        'batch_id': batch.pk, 'amount': str(batch.total_amount), 'currency': 'IRT',
        'is_free': batch.total_amount == 0, 'is_paid': batch.payment_status == 'paid',
        'payment_url': _zibal_payment_start_url(batch.track_id) if batch.track_id and batch.payment_status != 'paid' else None,
    }}


class InitiateBatchPaymentAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, batch_id):
        try:
            with transaction.atomic():
                batch = ClassBookingBatch.objects.select_for_update().filter(pk=batch_id, student=request.user).first()
                if batch is None or request.user.role != 'user':
                    return error(_('رزرو یافت نشد'), 404)
                if batch.payment_status == 'paid':
                    return Response(_payment_data(batch))
                if batch.payment_status == 'failed':
                    return error(_('پرداخت ناموفق بود. لطفاً زمان‌ها را دوباره انتخاب کنید.'), 409)
                if batch.total_amount == 0:
                    _finalize(batch)
                    return Response(_payment_data(batch))
                if batch.track_id:
                    return Response(_payment_data(batch))
                response = requests.post(settings.ZIBAL_REQUEST_URL, json={
                    'merchant': settings.ZIBAL_MERCHANT_ID,
                    'amount': _zibal_toman_to_rial(batch.total_amount),
                    'callbackUrl': 'https://lunafish.app' + reverse('api:batch_booking_callback'),
                    'description': f'خرید جلسات {batch.subject.title}',
                    'orderId': str(batch.pk),
                    'linkingRef': f'batch_order_{batch.pk}',
                }, timeout=10)
                if response.status_code != 200:
                    return error(_('خطا در اتصال به درگاه پرداخت'), 503)
                data = _zibal_json(response)
                if data.get('result') != 100 or not data.get('trackId'):
                    return error(_('خطا در دریافت شناسه پرداخت'))
                batch.track_id = str(data['trackId'])
                batch.save(update_fields=['track_id'])
                return Response(_payment_data(batch))
        except (requests.RequestException, ValueError):
            logger.exception('Batch payment request failed batch_id=%s', batch_id)
            return error(_('خطا در برقراری ارتباط با درگاه پرداخت'), 503)
        except Exception:
            logger.exception('Batch payment initialization failed batch_id=%s', batch_id)
            return error(_('خطای داخلی سرور'), 500)


def _redirect(request, batch_id, state):
    url = request.build_absolute_uri(reverse('api:payment_redirect'))
    return HttpResponseRedirect(url + '?' + urlencode({'status': state, 'orderId': f'batch-{batch_id}'}))


def _release_unpaid_batch(batch):
    """Release every unpaid slot atomically; the caller holds the batch lock."""
    if batch.payment_status != 'not_paid':
        return batch.payment_status
    ids = list(batch.bookings.values_list('availability_id', flat=True))
    slots = list(TeacherAvailability.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    bookings = list(batch.bookings.select_for_update().order_by('pk'))
    if any(b.payment_status != 'not_paid' or b.status != 'reserved' for b in bookings):
        raise ValueError('Cannot release a batch containing finalized bookings')
    batch.bookings.all().delete()
    for slot in slots:
        slot.is_booked = False
        slot.is_available = not slot.is_expired and not slot.is_past()
        slot.save(update_fields=['is_booked', 'is_available'])
    batch.payment_status = 'failed'
    batch.save(update_fields=['payment_status'])
    return 'failed'


def _inquire(batch):
    """Ask the same configured Zibal gateway for the actual transaction status."""
    from urllib.parse import urlsplit, urlunsplit

    verify_url = urlsplit(settings.ZIBAL_VERIFY_URL)
    path = verify_url.path.rstrip('/')
    if not path.endswith('/verify'):
        raise ValueError('Unexpected Zibal verify URL')
    inquiry_url = urlunsplit(verify_url._replace(path=path.rsplit('/', 1)[0] + '/inquiry'))
    response = requests.post(inquiry_url, json={
        'merchant': settings.ZIBAL_MERCHANT_ID, 'trackId': batch.track_id,
    }, timeout=10)
    if response.status_code != 200:
        logger.warning('Batch inquiry HTTP %s batch_id=%s', response.status_code, batch.pk)
        return None
    data = _zibal_json(response)
    logger.info('Batch inquiry batch_id=%s result=%s status=%s',
                batch.pk, data.get('result'), data.get('status'))
    if str(data.get('result')) != '100':
        return None
    if data.get('orderId') not in (None, '') and str(data['orderId']) != str(batch.pk):
        return None
    if data.get('trackId') not in (None, '') and str(data['trackId']) != batch.track_id:
        return None
    return data


def _verify(batch):
    """Only trust a response for the server-stored track, not callback flags."""
    if batch.payment_status != 'not_paid' or not batch.track_id:
        return batch.payment_status
    response = requests.post(settings.ZIBAL_VERIFY_URL, json={
        'merchant': settings.ZIBAL_MERCHANT_ID, 'trackId': batch.track_id,
    }, timeout=10)
    if response.status_code != 200:
        return 'not_paid'
    data = _zibal_json(response)
    if data.get('orderId') not in (None, '') and str(data['orderId']) != str(batch.pk):
        return 'not_paid'
    result = str(data.get('result'))
    logger.info('Batch verify batch_id=%s result=%s status=%s', batch.pk, result, data.get('status'))
    if result in ('100', '201') and data.get('amount') is not None:
        if _zibal_rial_to_toman(data['amount']) != batch.total_amount:
            logger.error('Batch verified amount mismatch batch_id=%s', batch.pk)
            return 'not_paid'
        _finalize(batch)
        return 'paid'
    if result == '202' and str(data.get('status')) == '3':
        return _release_unpaid_batch(batch)
    # Verify can return 202 without a status, or 201 without the original
    # amount. Inquiry distinguishes a cancelled track from a payable one.
    if result not in ('100', '201', '202'):
        return 'not_paid'
    inquiry = _inquire(batch)
    if inquiry is None:
        return 'not_paid'
    gateway_status = str(inquiry.get('status'))
    if result == '202' and gateway_status == '3':
        return _release_unpaid_batch(batch)
    if gateway_status == '1' and inquiry.get('amount') is not None:
        if _zibal_rial_to_toman(inquiry['amount']) != batch.total_amount:
            logger.error('Batch inquiry amount mismatch batch_id=%s', batch.pk)
            return 'not_paid'
        _finalize(batch)
        return 'paid'
    # A track still awaiting payment (-1), an unverified payment (2),
    # and unknown states must not release slots or create another payment.
    return 'not_paid'


class BatchPaymentCallbackAPIView(APIView):
    permission_classes = [AllowAny]

    def _process(self, request):
        source = _zibal_callback_source(request)
        try:
            batch_id = int(source.get('orderId'))
        except (TypeError, ValueError):
            return error(_('اطلاعات ناقص'))
        try:
            with transaction.atomic():
                batch = ClassBookingBatch.objects.select_for_update().filter(pk=batch_id).first()
                if not batch or not batch.track_id or str(source.get('trackId')) != batch.track_id:
                    return error(_('اطلاعات پرداخت نامعتبر است'))
                state = _verify(batch)
        except Exception:
            logger.exception('Batch verification pending batch_id=%s', batch_id)
            state = 'not_paid'
        return _redirect(request, batch_id, 'success' if state == 'paid' else 'failed' if state == 'failed' else 'pending')

    def get(self, request):
        return self._process(request)

    def post(self, request):
        return self._process(request)


class BatchPaymentStatusAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, batch_id):
        try:
            with transaction.atomic():
                batch = ClassBookingBatch.objects.select_for_update().filter(pk=batch_id, student=request.user).first()
                if not batch or request.user.role != 'user':
                    return error(_('رزرو یافت نشد'), 404)
                if batch.track_id and batch.payment_status == 'not_paid':
                    _verify(batch)
                return Response({'success': True, 'data': batch_data(batch)})
        except Exception:
            logger.exception('Batch status verification pending batch_id=%s', batch_id)
            return error(_('بررسی پرداخت موقتاً امکان‌پذیر نیست'), 503)


class CancelBatchBookingAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, batch_id):
        if request.user.role != 'user':
            return error(_('شما دسترسی ندارید'), 403)
        try:
            with transaction.atomic():
                batch = ClassBookingBatch.objects.select_for_update().filter(
                    pk=batch_id, student=request.user).first()
                if batch is None:
                    return error(_('رزرو یافت نشد'), 404)
                if batch.payment_status == 'not_paid':
                    if batch.track_id:
                        # A payable gateway track must not be discarded blindly.
                        # If Verify confirms payment, finalize; if cancellation
                        # is confirmed, release; otherwise keep it recoverable.
                        state = _verify(batch)
                        if state == 'not_paid':
                            return error(_('وضعیت تراکنش زیبال هنوز قطعی نیست. رزرو محفوظ است؛ لطفاً دوباره وضعیت پرداخت را بررسی کنید.'), 409)
                    else:
                        _release_unpaid_batch(batch)
                return Response({'success': True, 'data': batch_data(batch)})
        except (requests.RequestException, ValueError):
            logger.exception('Could not confirm cancellation batch_id=%s', batch_id)
            return error(_('بررسی وضعیت پرداخت موقتاً امکان‌پذیر نیست'), 503)
        except Exception:
            logger.exception('Batch cancellation failed batch_id=%s', batch_id)
            return error(_('خطای داخلی سرور در لغو رزرو'), 500)
