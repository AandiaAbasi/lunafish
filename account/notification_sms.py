"""Transactional SMS.ir notifications for completed student actions."""
import logging
import re
from django.db import transaction
from .utils import send_sms_general

logger = logging.getLogger(__name__)

STUDENT_REGISTRATION_TEMPLATE = 399880
PLACEMENT_TEMPLATE = 514159
TEACHER_ENROLLMENT_TEMPLATE = 446437


def _mobile(value):
    # PhoneNumberField values may be PhoneNumber objects rather than strings.
    number = str(value or '').translate(str.maketrans(
        '۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789'
    ))
    number = re.sub(r'[\s\-()]', '', number)
    for prefix in ('0098', '+98', '98'):
        if number.startswith(prefix):
            number = '0' + number[len(prefix):]
            break
    if re.fullmatch(r'9[0-9]{9}', number):
        number = '0' + number
    return number if re.fullmatch(r'09[0-9]{9}', number) else None


def _deliver(template, student_phone, teacher_phone=None):
    """No provider failure may change the result of a committed action."""
    try:
        if template == TEACHER_ENROLLMENT_TEMPLATE:
            recipient = _mobile(teacher_phone)
        else:
            from core.models import Contact
            contact = Contact.objects.filter(type='sms').first()
            recipient = _mobile(contact.value) if contact else None

        if not recipient:
            logger.warning('SMS notification skipped: no valid recipient for template %s', template)
            return
        response = send_sms_general(
            phone_number=recipient,
            template_id=template,
            parameters=[{'name': 'PHONE', 'value': student_phone}],
        )
        if not isinstance(response, dict) or str(response.get('status')) != '1':
            logger.warning('SMS.ir notification not accepted for template %s', template)
    except Exception:
        # Do not log telephone numbers, API keys or provider response bodies.
        logger.warning('SMS notification failed for template %s', template)


def _schedule(template, student, teacher=None):
    if getattr(student, 'role', None) != 'user':
        return
    phone = _mobile(getattr(student, 'phone', None))
    if not phone:
        logger.info('SMS notification skipped: student has no Iranian mobile number')
        return
    recipient = _mobile(getattr(teacher, 'phone', None)) if teacher is not None else None
    transaction.on_commit(lambda: _deliver(template, phone, recipient), robust=True)


def notify_student_registered(student):
    _schedule(STUDENT_REGISTRATION_TEMPLATE, student)


def notify_placement_completed(student):
    _schedule(PLACEMENT_TEMPLATE, student)


def notify_teacher_purchase(student, teacher):
    _schedule(TEACHER_ENROLLMENT_TEMPLATE, student, teacher)
