from django.db import models
from django.utils.translation import get_language, gettext_lazy as _
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from account.models import User
from core.abstract_models import BaseModel
import jdatetime
from datetime import datetime
from decimal import Decimal
from core.utils import upload_to_dynamic
from account.utils import send_sms_general


# ===== Classroom & Scheduling Models =====
class TeacherAvailability(BaseModel):
    """
    زمان‌های دسترسی معلم برای تدریس کلاس‌ها
    هر معلم می‌تواند بازه های زمانی خاص برای تاریخ‌های مشخص تنظیم کند
    """
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'teacher'}, verbose_name=_("معلم"), related_name='availabilities')
    date = models.DateField(verbose_name=_("تاریخ"), help_text=_("تاریخ مشخص برای این دسترسی"))
    start_time = models.TimeField(verbose_name=_("ساعت شروع"), help_text=_("زمانی که معلم تدریس را شروع می‌کند (مثال: 09:00)"))
    end_time = models.TimeField(verbose_name=_("ساعت پایان"), help_text=_("زمانی که معلم تدریس را پایان می‌دهد (مثال: 17:00)"))
    is_available = models.BooleanField(default=True, verbose_name=_("در دسترس"), help_text=_("آیا این بازه زمانی برای رزرو در دسترس است؟"))
    is_booked = models.BooleanField(default=False, verbose_name=_("رزرو شده"), help_text=_("آیا این بازه زمانی قبلاً رزرو شده است؟"))
    is_expired = models.BooleanField(default=False, verbose_name=_("منقضی شده"), help_text=_("آیا این بازه زمانی منقضی شده است؟"))
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("قیمت"), help_text=_("قیمت تدریس برای این بازه زمانی"))
    discount_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name=_("قیمت با تخفیف"), help_text=_("قیمت تدریس با تخفیف برای این بازه زمانی"))
    notes = models.TextField(blank=True, null=True, verbose_name=_("یادداشت‌ها"), help_text=_("یادداشت‌های اضافی درباره این دسترسی"))
    
    class Meta:
        ordering = ['date', 'start_time']
        verbose_name = _("زمان‌بندی کلاس معلم")
        verbose_name_plural = _("زمان‌بندی کلاس‌های معلم")
        unique_together = ('teacher', 'date', 'start_time', 'end_time')
        indexes = [
            models.Index(fields=['teacher', 'date']),
            models.Index(fields=['teacher', 'is_available']),
            models.Index(fields=['date', 'is_available']),
            models.Index(fields=['is_expired']),
        ]
    
    def __str__(self):
        date_str = jdatetime.datetime.fromgregorian(
            datetime=datetime.combine(self.date, self.start_time)
        ).strftime('%Y/%m/%d')
        status = "منقضی" if self.is_expired else "فعال"
        return f"{self.teacher.name} - {date_str} {self.start_time}-{self.end_time} ({status})"
    
    def get_jalali_date(self):
        """نمایش تاریخ شمسی"""
        return jdatetime.datetime.fromgregorian(
            datetime=datetime.combine(self.date, self.start_time)
        ).strftime('%Y/%m/%d')
    
    def check_and_expire(self):
        """بررسی و منقضی کردن اگر زمان گذشته باشد"""
        from datetime import datetime as dt
        now = dt.now()
        slot_datetime = datetime.combine(self.date, self.end_time)
        
        if now > slot_datetime and not self.is_expired:
            self.is_expired = True
            self.is_available = False
            self.save()
            return True
        return False
    
    def is_past(self):
        """بررسی اینکه آیا زمان گذشته است"""
        from datetime import datetime as dt
        now = dt.now()
        slot_datetime = datetime.combine(self.date, self.end_time)
        return now > slot_datetime
    
    def reserve(self):
        """رزرو این بازه زمانی"""
        if not self.is_booked and not self.is_expired:
            self.is_booked = True
            self.save()
            return True
        return False
    
    def release(self):
        """آزاد کردن این بازه زمانی"""
        if self.is_booked:
            self.is_booked = False
            self.save()
            return True
        return False
    

class TeachingSubject(BaseModel):
    STATUS_CHOICES = [
        ('pending', _('در انتظار تایید')),
        ('approved', _('تایید شده')),
        ('rejected', _('رد شده')),
    ]
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'teacher'}, related_name='subjects', verbose_name=_("معلم"))
    title = models.CharField(max_length=200, verbose_name=_("عنوان"), help_text=_("مثال: انگلیسی مبتدی - الفبا"))
    description = models.TextField(verbose_name=_("توضیح"),help_text=_("توضیح در مورد آنچه در این درس تدریس خواهد شد"))
    cover_image = models.ImageField(upload_to=upload_to_dynamic, null=True, blank=True, verbose_name=_("عکس کاور"))
    demo_video = models.FileField(upload_to=upload_to_dynamic, null=True, blank=True, verbose_name=_("ویدیوی نمونه"), help_text=_("ویدیوی نمونه کوتاه تدریس (MP4, WebM, etc)"))
    min_age = models.PositiveIntegerField(null=True, blank=True, verbose_name=_("حداقل سن"))
    max_age = models.PositiveIntegerField(null=True, blank=True, verbose_name=_("حداکثر سن"))
    level = models.CharField(max_length=50, choices=[('beginner', _("مبتدی")), ('intermediate', _("متوسط")), ('advanced', _("پیشرفته"))], verbose_name=_("سطح"))
    is_active = models.BooleanField(default=True, verbose_name=_("فعال"))
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name=_("وضعیت تایید"))
    rejection_reason = models.TextField(null=True, blank=True, verbose_name=_("دلیل رد"), help_text=_("در صورت رد، دلیل را وارد کنید"))

    class Meta:
        verbose_name = _("موضوع تدریس")
        verbose_name_plural = _("موضوعات تدریس")

    def __str__(self):
        return f"{self.title} - {self.teacher.name}"




class Course(BaseModel):
    subject = models.ForeignKey(TeachingSubject, on_delete=models.PROTECT, related_name='courses', verbose_name=_("موضوع"))
    title = models.CharField(max_length=200, verbose_name=_("عنوان دوره"))
    description = models.TextField(verbose_name=_("توضیحات"))
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("قیمت"))
    discounted_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name=_("قیمت با تخفیف"))
    session_count = models.PositiveIntegerField(verbose_name=_("تعداد جلسات"))
    is_active = models.BooleanField(default=True, verbose_name=_("فعال"))
    cover_image = models.ImageField(upload_to=upload_to_dynamic, null=True, blank=True, verbose_name=_("عکس کاور"))
    
    status = models.CharField(
        max_length=20,
        choices=[
            ('pending', _('در انتظار تایید')),
            ('approved', _('تایید شده')),
            ('rejected', _('رد شده'))
        ],
        default='pending',
        verbose_name=_("وضعیت تایید")
    )
    rejection_reason = models.TextField(blank=True, null=True, verbose_name=_("علت رد"))

    class Meta:
        verbose_name = _("دوره آموزشی")
        verbose_name_plural = _("دوره‌های آموزشی")

    def __str__(self):
        return self.title

    @property
    def final_price(self):
        return self.discounted_price if self.discounted_price else self.price
    

class CourseEnrollment(BaseModel):
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name='enrollments', verbose_name=_("دوره"))
    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name='enrollments', verbose_name=_("دانش‌آموز"))
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("مبلغ پرداختی"))
    payment_status = models.CharField(
        max_length=20,
        choices=[
            ('not_paid', _("پرداخت نشده")),
            ('paid', _("پرداخت شده")),
            ('failed', _("ناموفق")),
        ],
        default='not_paid',
        verbose_name=_("وضعیت پرداخت")
    )
    payment_ref = models.CharField(max_length=255, blank=True, null=True, verbose_name=_("شناسه تراکنش"))
    paid_at = models.DateTimeField(blank=True, null=True, verbose_name=_("تاریخ پرداخت"))

    class Meta:
        verbose_name = _("ثبت‌نام دوره")
        verbose_name_plural = _("ثبت‌نام‌های دوره")
        unique_together = ('course', 'student')

    def __str__(self):
        return f"{self.student.name} - {self.course.title}"

    # def confirm_payment(self, payment_ref):
    #     """تایید پرداخت و ثبت خودکار کلاس‌ها"""
    #     from django.utils import timezone

    #     self.payment_status = 'paid'
    #     self.payment_ref = payment_ref
    #     self.paid_at = timezone.now()
    #     self.save()

    #     self._create_bookings()
    
    def confirm_payment(self, payment_ref):
        from django.utils import timezone
        from django.db import transaction
    
        with transaction.atomic():
            self.payment_status = 'paid'
            self.payment_ref = payment_ref
            self.paid_at = timezone.now()
            self.save()
    
            self._create_bookings()
        
    def _create_bookings(self):
        availabilities = list(
            TeacherAvailability.objects.select_for_update()
            .filter(
                teacher=self.course.subject.teacher,
                is_booked=False,
                is_available=True,
                is_expired=False,
            ).order_by('date')[:self.course.session_count]
        )
    
        if len(availabilities) < self.course.session_count:
            raise ValueError('ظرفیت کافی برای ثبت تمام جلسات وجود ندارد.')
    
        price_per_session = self.course.final_price / self.course.session_count
    
        bookings = [
            ClassBooking(
                availability=a,
                teacher=self.course.subject.teacher,
                student=self.student,
                subject=self.course.subject,
                status='reserved',
                price=price_per_session,
                final_price=price_per_session,
                payment_status='paid',
                enrollment=self,
            )
            for a in availabilities
        ]
    
        ClassBooking.objects.bulk_create(bookings)
        TeacherAvailability.objects.filter(id__in=[a.id for a in availabilities]).update(
            is_booked=True,
            is_available=False
        )

    # def _create_bookings(self):
    #     """ساخت رزرو برای هر جلسه دوره"""
    #     # availabilityهای آزاد معلم رو بگیر به تعداد جلسات
    #     availabilities = TeacherAvailability.objects.filter(
    #         teacher=self.course.subject.teacher,
    #         is_booked=False
    #     ).order_by('date')[:self.course.session_count]

    #     bookings = []
    #     for availability in availabilities:
    #         bookings.append(ClassBooking(
    #             availability=availability,
    #             teacher=self.course.subject.teacher,
    #             student=self.student,
    #             subject=self.course.subject,
    #             status='reserved',
    #             price=self.course.final_price / self.course.session_count,
    #             final_price=self.course.final_price / self.course.session_count,
    #             payment_status='paid',
    #             enrollment=self,  # ← ربط به enrollment
    #         ))

    #     ClassBooking.objects.bulk_create(bookings)

    #     # mark availabilities as booked
    #     availabilities_ids = [a.id for a in availabilities]
    #     TeacherAvailability.objects.filter(id__in=availabilities_ids).update(is_booked=True)    



class ClassBookingBatch(BaseModel):
    """One checkout for independent class bookings of the same teaching subject."""
    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name='class_booking_batches')
    subject = models.ForeignKey(TeachingSubject, on_delete=models.PROTECT, related_name='booking_batches')
    total_amount = models.DecimalField(max_digits=18, decimal_places=2)
    payment_status = models.CharField(max_length=20, choices=[
        ('not_paid', _('پرداخت نشده')),
        ('paid', _('پرداخت شده')),
        ('failed', _('ناموفق')),
    ], default='not_paid')
    track_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("خرید گروهی جلسات")
        verbose_name_plural = _("خریدهای گروهی جلسات")


class ClassBooking(BaseModel):
    batch = models.ForeignKey(ClassBookingBatch, on_delete=models.PROTECT, null=True, blank=True,
                              related_name='bookings', verbose_name=_("خرید گروهی"))
    availability = models.OneToOneField(TeacherAvailability, on_delete=models.PROTECT, verbose_name=_("دسترسی"))
    teacher = models.ForeignKey(User, on_delete=models.PROTECT, related_name='booked_classes', verbose_name=_("معلم"))
    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name='classes', verbose_name=_("دانش‌آموز"))
    subject = models.ForeignKey(TeachingSubject, on_delete=models.PROTECT, related_name='bookings', verbose_name=_("موضوع"))
    status = models.CharField(max_length=20, choices=[('reserved', _("رزرو شده")), ('completed', _("تکمیل شده")), ('cancelled', _("لغو شده")), ('no_show', _("حاضر نشد"))], verbose_name=_("وضعیت"))
    
    # قیمت
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("قیمت"))
    
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name=_("مبلغ تخفیف")) 
    final_price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("قیمت نهایی"))
    
    # پرداخت
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name=_("مبلغ پرداختی"))
    payment_status = models.CharField(
        max_length=20,
        choices=[
            ('not_paid', _("پرداخت نشده")),
            ('partial', _("جزئی")),
            ('paid', _("پرداخت شده")),
            ('failed', _("ناموفق"))
        ],
        default='not_paid',
        verbose_name=_("وضعیت پرداخت")
    )
    payment_ref = models.CharField(max_length=255, blank=True, null=True, verbose_name=_("شناسه تراکنش"))
    paid_at = models.DateTimeField(blank=True, null=True, verbose_name=_("تاریخ پرداخت"))
    enrollment = models.ForeignKey(
        'CourseEnrollment',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='bookings',
        verbose_name=_("دوره مرتبط")
    )
    class Meta:
        verbose_name = _("رزرو کلاس")
        verbose_name_plural = _("رزروهای کلاس")

    def __str__(self):
        return f"{self.subject.title} - {self.teacher.name} با {self.student.name} در {self.availability.date}"
    
    def apply_discount(self, discount_code):
        """اعمال کد تخفیف بر روی رزرو"""
        if not discount_code.is_valid():
            return False, _("Discount code is not valid")
        
        # محاسبه تخفیف
        discount_amount = discount_code.calculate_discount(self.price)
        
        if discount_amount <= 0:
            return False, _("Discount amount is zero")
        
        # اعمال تخفیف
        self.discount_code = discount_code
        self.discount_amount = discount_amount
        self.final_price = self.price - discount_amount
        self.save()
        
        # افزایش تعداد استفاده کد تخفیف
        discount_code.apply()
        
        return True, _("Discount applied successfully")
    
    def save(self, *args, **kwargs):
        # اگر final_price تعیین نشده، برابر با price باشد
        if not self.final_price or self.final_price == 0:
            self.final_price = self.price - self.discount_amount
        
        super().save(*args, **kwargs)

    
# ===== Wallet & Commission Models =====
class TeacherWallet(BaseModel):
    """کیف پول معلم برای مدیریت درآمد و تسویه"""
    teacher = models.OneToOneField(User, on_delete=models.CASCADE, limit_choices_to={'role': 'teacher'}, related_name='wallet', verbose_name=_("معلم"))
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name=_("موجودی کل"), help_text=_("کل موجودی"))
    pending_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name=_("موجودی در انتظار"), help_text=_("درآمدهای در انتظار تایید"))
    available_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name=_("موجودی قابل برداشت"), help_text=_("موجودی قابل برداشت")) 
    bank_name = models.CharField(max_length=100, blank=True, verbose_name=_("نام بانک"))
    account_number = models.CharField(max_length=50, blank=True, verbose_name=_("شماره حساب")) 
    iban = models.CharField(max_length=26, blank=True, verbose_name=_("شماب (IBAN)"), help_text=_("IR + 24 رقم"))
    card_number = models.CharField(max_length=16, blank=True, verbose_name=_("شماره کارت"))
    account_holder_name = models.CharField(max_length=255, blank=True, verbose_name=_("نام صاحب حساب"))
    minimum_settlement_amount = models.DecimalField(max_digits=10, decimal_places=2, default=100000, verbose_name=_("حداقل مبلغ تسویه"), help_text=_("حداقل موجودی برای درخواست تسویه"))
    next_settlement_date = models.DateField(null=True, blank=True, verbose_name=_("تاریخ تسویه بعدی"))
    total_earned = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name=_("درآمد کل"), help_text=_("مجموع کل درآمدهای دریافتی"))
    total_withdrawn = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name=_("برداشت کل"), help_text=_("مجموع کل مبالغ تسویه شده"))
    is_active = models.BooleanField(default=True, verbose_name=_("فعال"))
    is_verified = models.BooleanField(default=False, verbose_name=_("تایید شده"), help_text=_("اطلاعات بانکی تایید شده"))
    verified_at = models.DateTimeField(null=True, blank=True, verbose_name=_("تاریخ تایید"))
    
    class Meta:
        verbose_name = _("کیف پول معلم")
        verbose_name_plural = _("کیف پول‌های معلم")
        ordering = ['-created_at']

    def __str__(self):
        return f"کیف پول {self.teacher.username} - {self.available_balance:,} تومان"
    
    def add_revenue(self, amount):
        """اضافه کردن درآمد به کیف پول"""
        self.balance += Decimal(str(amount))
        self.pending_balance += Decimal(str(amount))
        self.total_earned += Decimal(str(amount))
        self.save()
    
    def confirm_revenue(self, amount):
        """تایید درآمد و انتقال به موجودی قابل برداشت"""
        amount = Decimal(str(amount))
        if self.pending_balance >= amount:
            self.pending_balance -= amount
            self.available_balance += amount
            self.save()
            return True
        return False
    
    def withdraw(self, amount):
        """برداشت از کیف پول"""
        amount = Decimal(str(amount))
        if self.available_balance >= amount:
            self.available_balance -= amount
            self.balance -= amount
            self.total_withdrawn += amount
            self.save()
            return True
        return False
    
    def can_request_settlement(self):
        """بررسی امکان درخواست تسویه"""
        return (
            self.is_active and 
            self.is_verified and 
            self.available_balance >= self.minimum_settlement_amount
        )

    def save(self, *args, **kwargs):
        # If wallet is being verified for the first time
        if self.is_verified and self.verified_at is None:
            self.verified_at = timezone.now()

        # Optional: if verification is removed, clear date
        if not self.is_verified:
            self.verified_at = None

        super().save(*args, **kwargs)


# ===== Revenue & Commission Models =====
class ClassRevenue(BaseModel):
    """درآمد معلم از کلاس‌های تدریس شده"""
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'teacher'}, related_name='class_revenues', verbose_name=_("معلم"))
    booking = models.OneToOneField(ClassBooking, on_delete=models.PROTECT, related_name='revenue', verbose_name=_("رزرو کلاس"))
    
    # مبلغ اصلی
    original_price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("قیمت اولیه"), help_text=_("قیمت اولیه کلاس"))
    
    # تخفیف اعمال شده
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name=_("مبلغ تخفیف"), help_text=_("مبلغ تخفیف اعمال شده"))
    
    # مبلغ نهایی (بعد از تخفیف)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("مبلغ کل"), help_text=_("قیمت نهایی کلاس"))
    
    platform_fee_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=30, validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=_("درصد کارمزد پلتفرم"), help_text=_("درصد کارمزد پلتفرم"))
    platform_fee = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name=_("کارمزد پلتفرم"), help_text=_("کارمزد پلتفرم (محاسبه خودکار)"))
    teacher_share = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name=_("سهم معلم"), help_text=_("سهم معلم (محاسبه خودکار)"))
    is_confirmed = models.BooleanField(default=False, verbose_name=_("تایید شده"), help_text=_("درآمد توسط ادمین تایید شده است"))
    confirmed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("تاریخ تایید"))
    is_settled = models.BooleanField(default=False, verbose_name=_("تسویه شده"))
    settled_at = models.DateTimeField(null=True, blank=True, verbose_name=_("تاریخ تسویه"))
    notes = models.TextField(blank=True, verbose_name=_("یادداشت‌ها"))
    
    class Meta:
        verbose_name = _("درآمد کلاس")
        verbose_name_plural = _("درآمدهای کلاس")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', '-created_at']),
            models.Index(fields=['is_confirmed', '-created_at']),
            models.Index(fields=['is_settled', '-created_at']),
        ]

    def __str__(self):
        return f"{self.teacher.username} - {self.total_amount} T ({self.booking})"
    
    def confirm(self):
        """تایید درآمد و انتقال به موجودی قابل برداشت"""
        if self.is_confirmed:
            return False, _("Revenue already confirmed")
        
        try:
            wallet = TeacherWallet.objects.get(teacher=self.teacher)
            
            # انتقال از pending به available
            if wallet.confirm_revenue(self.teacher_share):
                self.is_confirmed = True
                self.confirmed_at = timezone.now()
                self.save(update_fields=['is_confirmed', 'confirmed_at'])
                
                # ثبت تراکنش تایید
                WalletTransaction.objects.create(
                    wallet=wallet,
                    transaction_type='confirmation',
                    amount=self.teacher_share,
                    balance_before=wallet.pending_balance + self.teacher_share,
                    balance_after=wallet.available_balance,
                    revenue=self,
                    description=f"تایید درآمد کلاس: {self.booking}"
                )
                
                return True, _("Revenue confirmed successfully")
            else:
                return False, _("Insufficient pending balance")
        except TeacherWallet.DoesNotExist:
            return False, _("Wallet not found")

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        
        # محاسبه خودکار کارمزد و سهم بر اساس total_amount
        if self.platform_fee is None:
            self.platform_fee = self.total_amount * (self.platform_fee_percentage / Decimal('100'))
        if self.teacher_share is None:
            self.teacher_share = self.total_amount - self.platform_fee
        
        super().save(*args, **kwargs)
        
        # اضافه کردن درآمد به کیف پول (فقط برای رکوردهای جدید)
        if is_new:
            wallet, created = TeacherWallet.objects.get_or_create(
                teacher=self.teacher,
                defaults={
                    'account_holder_name': self.teacher.get_full_name() or self.teacher.username
                }
            )
            wallet.add_revenue(self.teacher_share)
            
            # ثبت تراکنش
            WalletTransaction.objects.create(
                wallet=wallet,
                transaction_type='revenue',
                amount=self.teacher_share,
                balance_before=wallet.balance - self.teacher_share,
                balance_after=wallet.balance,
                revenue=self,
                description=f"درآمد از کلاس: {self.booking}"
            )


# ===== Withdrawal Request Models =====
class WithdrawalRequest(BaseModel):
    """درخواست برداشت درآمد توسط معلم"""
    PAYMENT_METHOD_CHOICES = [
        ('bank_transfer', _("انتقال بانکی")),
        ('card_to_card', _("کارت به کارت")),
        ('wallet', _("کیف پول")),
        ('other', _("سایر")),
    ]
    STATUS_CHOICES = [
        ('pending', _("در انتظار")),
        ('processing', _("در حال پردازش")),
        ('completed', _("تکمیل شده")),
        ('failed', _("ناموفق")),
        ('cancelled', _("لغو شده")),
    ]
    teacher = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'teacher'}, related_name='withdrawal_requests', verbose_name=_("معلم"))
    amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("مبلغ"))
    revenues = models.ManyToManyField(ClassRevenue, related_name='withdrawal_request', verbose_name=_("درآمدها"))
    payment_method = models.CharField(max_length=50, choices=PAYMENT_METHOD_CHOICES, verbose_name=_("روش پرداخت"))
    account_info = models.JSONField(verbose_name=_("اطلاعات حساب"), help_text=_("شماره کارت، شماب و غیره"))
    transaction_id = models.CharField(max_length=255, blank=True, verbose_name=_("شناسه تراکنش"))
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', verbose_name=_("وضعیت"))
    notes = models.TextField(blank=True, verbose_name=_("یادداشت‌ها"))
    admin_notes = models.TextField(blank=True, verbose_name=_("یادداشت‌های ادمین"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("تاریخ تکمیل"))
    
    # ✅ فیلد جدید برای فیش واریزی
    receipt_image = models.ImageField(
        upload_to='withdrawal_receipts/%Y/%m/',
        blank=True,
        null=True,
        verbose_name=_("فیش واریزی")
    )
    
    class Meta:
        verbose_name = _("درخواست برداشت")
        verbose_name_plural = _("درخواست‌های برداشت")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', '-created_at']),
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['-created_at']),
        ]

    def __str__(self):
        return f"Withdrawal {self.amount} from {self.teacher.username} - {self.get_status_display()}"
    
    def complete_withdrawal(self):
        """Complete withdrawal and deduct from wallet"""
        if self.status == 'pending' or self.status == 'processing':
            try:
                wallet = self.teacher.wallet
                
                if wallet.available_balance >= self.amount:
                    if wallet.withdraw(self.amount):
                        self.status = 'completed'
                        self.completed_at = timezone.now()
                        self.save()
                        
                        WalletTransaction.objects.create(
                            wallet=wallet,
                            transaction_type='withdrawal',
                            amount=self.amount,
                            balance_before=wallet.balance + self.amount,
                            balance_after=wallet.balance,
                            withdrawal=self,
                            description=f"برداشت از طریق {self.get_payment_method_display()}"
                        )
                        
                        self.revenues.update(is_settled=True, settled_at=timezone.now())
                        
                        # ✅ ارسال SMS بعد از save
                        self._send_status_sms('تایید')
                        
                        return True, _("Withdrawal completed successfully")
                    else:
                        return False, _("Error withdrawing from wallet")
                else:
                    return False, f"Insufficient balance. Available: {wallet.available_balance:,} Toman"
            except TeacherWallet.DoesNotExist:
                return False, _("Wallet not found")
        
        return False, _("Withdrawal status cannot be completed")
    
    def cancel_withdrawal(self):
        """Cancel withdrawal"""
        if self.status in ['pending', 'processing']:
            self.status = 'cancelled'
            self.save()  # ✅ اول save کن
            
            # ✅ بعد SMS بفرست
            self._send_status_sms('رد')
            
            return True, _("Withdrawal cancelled")
        return False, _("Cannot cancel withdrawal in current status")
    
    def _send_status_sms(self, status_text):
        """ارسال SMS به معلم درباره وضعیت درخواست"""
        try:
            sms_phone = self.teacher.phone
            
            # ✅ بررسی خالی نبودن شماره
            if not sms_phone:
                print(f"No phone number for teacher {self.teacher.username}")
                return
            
            # تبدیل فرمت شماره
            if sms_phone.startswith('+98'):
                import phonenumbers
                phone_obj = phonenumbers.parse(sms_phone, None)
                sms_phone = '0' + str(phone_obj.national_number)
            
            # ✅ لاگ برای دیباگ
            print(f"Sending SMS to {sms_phone} for withdrawal {self.id} with status {status_text}")
            
            result = send_sms_general(
                sms_phone,
                "124238",
                [
                    {"name": "NAME", "value": self.teacher.username or self.teacher.name},
                    {"name": "ID", "value": str(self.id)},
                    {"name": "STATUS", "value": status_text}
                ]
            )
            
            # ✅ لاگ نتیجه
            print(f"SMS result: {result}")
            
        except Exception as e:
            # ✅ لاگ دقیق‌تر خطا
            import traceback
            print(f"SMS sending failed for withdrawal {self.id}: {e}")
            print(traceback.format_exc())

# ===== Transaction Models =====
class WalletTransaction(BaseModel):
    """تراکنش‌های کیف پول معلم"""
    TRANSACTION_TYPE_CHOICES = [
        ('revenue', _("درآمد")),
        ('confirmation', _("تایید")),
        ('withdrawal', _("برداشت")),
        ('refund', _("بازگشت")),
        ('adjustment', _("تعدیل")),
        ('bonus', _("جایزه")),
        ('penalty', _("جریمه")),
    ]
    wallet = models.ForeignKey(TeacherWallet, on_delete=models.CASCADE, related_name='transactions', verbose_name=_("کیف پول"))
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPE_CHOICES, verbose_name=_("نوع تراکنش"))
    amount = models.DecimalField(max_digits=12, decimal_places=2, verbose_name=_("مبلغ"))
    balance_before = models.DecimalField(max_digits=12, decimal_places=2, verbose_name=_("موجودی قبل"))
    balance_after = models.DecimalField(max_digits=12, decimal_places=2, verbose_name=_("موجودی بعد"))
    revenue = models.ForeignKey(ClassRevenue, on_delete=models.SET_NULL, null=True, blank=True, related_name='wallet_transactions', verbose_name=_("درآمد"))
    withdrawal = models.ForeignKey(WithdrawalRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name='wallet_transactions', verbose_name=_("برداشت"))
    description = models.TextField(blank=True, verbose_name=_("توضیح"))
    admin_note = models.TextField(blank=True, verbose_name=_("یادداشت ادمین"))
    
    class Meta:
        verbose_name = _("تراکنش کیف پول")
        verbose_name_plural = _("تراکنش‌های کیف پول")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['wallet', '-created_at']),
            models.Index(fields=['transaction_type', '-created_at']),
        ]

    def __str__(self):
        sign = '+' if self.transaction_type in ['revenue', 'refund', 'bonus'] else '-'
        return f"{self.get_transaction_type_display()}: {sign}{self.amount:,} T"


class StudentTransaction(BaseModel):
    """تراکنش‌های دانش‌آموز (پرداخت برای کلاس‌ها)"""
    TRANSACTION_TYPE_CHOICES = [
        ('class_payment', _("پرداخت کلاس")),
        ('refund', _("بازگشت")),
    ]
    STATUS_CHOICES = [
        ('pending', _("در انتظار")),
        ('completed', _("تکمیل شده")),
        ('failed', _("ناموفق")),
        ('refunded', _("بازگشت‌شده")),
    ]
    student = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'user'}, related_name='class_transactions', verbose_name=_("دانش‌آموز"))
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPE_CHOICES, verbose_name=_("نوع تراکنش"))
    amount = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_("مبلغ"))
    booking = models.ForeignKey(ClassBooking, on_delete=models.SET_NULL, null=True, blank=True, related_name='student_transactions', verbose_name=_("رزرو کلاس")) 
    description = models.TextField(blank=True, verbose_name=_("توضیح"))
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='completed', verbose_name=_("وضعیت"))
    payment_date = models.DateTimeField(auto_now_add=True, verbose_name=_("تاریخ پرداخت"))
    
    class Meta:
        verbose_name = _("تراکنش دانش‌آموز")
        verbose_name_plural = _("تراکنش‌های دانش‌آموز")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['student', '-created_at']),
            models.Index(fields=['transaction_type', '-created_at']),
            models.Index(fields=['status', '-created_at']),
        ]

    def __str__(self):
        return f"{self.student.username} - {self.get_transaction_type_display()}: {self.amount:,} T"


# ===== Attendance Model =====
class Attendance(BaseModel):
    """
    ثبت حضور و غیاب دانش‌آموز در کلاس‌ها
    هر دانش‌آموز برای هر کلاس یک رکورد حضور/غیاب دارد
    """
    booking = models.OneToOneField(ClassBooking, on_delete=models.CASCADE, verbose_name=_("رزرو کلاس"), related_name='attendance')
    student = models.ForeignKey(User, on_delete=models.CASCADE, limit_choices_to={'role': 'user'}, verbose_name=_("دانش‌آموز"), related_name='attendances')
    status = models.CharField(
        max_length=10,
        choices=[
            ('present', _("حاضر")),
            ('absent', _("غایب"))
        ],
        verbose_name=_("وضعیت")
    )
    marked_at = models.DateTimeField(auto_now=True, verbose_name=_("تاریخ ثبت"))
    
    class Meta:
        verbose_name = _("حضور و غیاب")
        verbose_name_plural = _("حضور و غیاب")
        unique_together = ('booking', 'student')
        indexes = [
            models.Index(fields=['student', 'marked_at']),
            models.Index(fields=['booking', 'student']),
        ]
    
    def __str__(self):
        return f"{self.student.name} - {self.booking.subject.title} - {self.status}"
        
    def _format_datetime(self, dt):
        if not dt:
            return "-"

        try:
            dt = timezone.localtime(dt)
        except Exception:
            pass

        lang = get_language()  

        if lang and lang.startswith("fa"):
            return jdatetime.datetime.fromgregorian(
                datetime=dt
            ).strftime('%H:%M:%S %Y-%m-%d')
        else:
            return dt.strftime('%H:%M:%S %Y-%m-%d')

    def marked_at_display(self):
        return self._format_datetime(self.marked_at)
    marked_at_display.short_description =_("تاریخ ثبت")


# ===== Platform Settings (Commission Configuration) =====
class PlatformSettings(models.Model):
    """
    تنظیمات پلتفرم کمیسیون و نرخ‌ها
    Singleton model - فقط یک نمونه وجود دارد
    """
    # نرخ کمیسیون برای انواع مختلف (به صورت درصد)
    commission_rate_class = models.DecimalField(max_digits=5, decimal_places=2, default=30.00, validators=[MinValueValidator(0), MaxValueValidator(100)], verbose_name=_("درصد کمیسیون کلاس"), help_text=_("درصد کمیسیون پلتفرم برای کلاس‌های تدریس شده (0-100)"))
    # سایر تنظیمات
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='platform_settings_updates', verbose_name=_("به‌روزرسانی‌شده توسط"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=_("تاریخ به‌روزرسانی"))
    
    def _format_datetime(self, dt):
        if not dt:
            return "-"

        try:
            dt = timezone.localtime(dt)
        except Exception:
            pass

        lang = get_language()  

        if lang and lang.startswith("fa"):
            return jdatetime.datetime.fromgregorian(
                datetime=dt
            ).strftime('%H:%M:%S %Y-%m-%d')
        else:
            return dt.strftime('%H:%M:%S %Y-%m-%d')

    def updated_at_display(self):
        return self._format_datetime(self.updated_at)
    updated_at_display.short_description = _("Updated at")
    
    class Meta:
        verbose_name = _("تنظیمات پلتفرم")
        verbose_name_plural = _("تنظیمات پلتفرم")

    def __str__(self):
        return f"Platform Settings - Class Commission: {self.commission_rate_class}%"
    
    @staticmethod
    def get_settings():
        """دریافت تنظیمات (یا ایجاد اگر وجود ندارد)"""
        obj, created = PlatformSettings.objects.get_or_create(pk=1)
        return obj


# ===== Support Message Model =====
class SupportMessageAttachment(BaseModel):
    """
    فایل‌های پیوست شده به پیام‌های پشتیبانی
    """
    message = models.ForeignKey(
        'SupportMessage',
        on_delete=models.CASCADE,
        related_name='attachments',
        verbose_name=_("Support Message")
    )
    file = models.FileField(
        upload_to=upload_to_dynamic,
        verbose_name=_("Attachment file"),
        help_text=_("فایل پیوست (عکس، PDF، صدا، و غیره)")
    )
    
    class Meta:
        verbose_name = _("Support Message Attachment")
        verbose_name_plural = _("Support Message Attachments")
    
    def __str__(self):
        return f"{self.message.id} - {self.file.name}"


class SupportMessage(BaseModel):
    """
    پیام‌های پشتیبانی معلمان به تیم پشتیبانی پلتفرم
    """
    teacher = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        limit_choices_to={'role': 'teacher'},
        related_name='support_messages',
        verbose_name=_("Teacher"),
        help_text=_("معلمی که پیام را ارسال کرد")
    )
    sender = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='sent_support_messages',
        verbose_name=_("Sender"),
        help_text=_("فردی که پیام را فرستاد (معلم یا پشتیبان)")
    )
    message_text = models.TextField(
        null=True,
        blank=True,
        verbose_name=_("Message text"),
        help_text=_("متن پیام")
    )
    status = models.CharField(
        max_length=10,
        choices=[
            ('sent', _("Sent")),
            ('read', _("Read"))
        ],
        default='sent',
        verbose_name=_("Status"),
        help_text=_("وضعیت پیام")
    )
    read_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Read at"),
        help_text=_("زمان خواندن پیام")
    )
    
    class Meta:
        verbose_name = _("Support Message")
        verbose_name_plural = _("Support Messages")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', '-created_at']),
            models.Index(fields=['status', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.teacher.name} - {self.created_at_display()}"
    
    def mark_as_read(self):
        """پیام را به عنوان خوانده شده علامت‌گذاری کنید"""
        if self.status != 'read':
            self.status = 'read'
            self.read_at = timezone.now()
            self.save()
            return True
        return False


# ===== Package & Installment Models =====
class Package(BaseModel):
    """
    پکیج آموزشی
    معلم می‌تواند پکیج‌های آموزشی تعریف کند که شامل تعداد مشخصی جلسه است
    و می‌تواند قسط‌بندی اختیاری برای آن تعریف کند
    """
    teacher = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        limit_choices_to={'role': 'teacher'},
        related_name='packages',
        verbose_name=_("معلم"),
        help_text=_("معلمی که این پکیج را تعریف کرده")
    )
    title = models.CharField(
        max_length=200,
        verbose_name=_("نام پکیج"),
        help_text=_("نام پکیج آموزشی (مثال: انگلیسی مبتدی - ۳۰ جلسه)")
    )
    description = models.TextField(
        blank=True,
        verbose_name=_("توضیح پکیج"),
        help_text=_("توضیح تفصیلی درباره محتوای پکیج")
    )
    cover_image = models.ImageField(
        upload_to=upload_to_dynamic,
        null=True,
        blank=True,
        verbose_name=_("تصویر پکیج"),
        help_text=_("تصویر کاور برای نمایش در فروشگاه")
    )
    subjects = models.ManyToManyField(
        TeachingSubject,
        related_name='packages',
        verbose_name=_("موضوعات"),
        help_text=_("یک یا چند موضوع تدریس که این پکیج شامل آن است")
    )
    total_sessions = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        verbose_name=_("تعداد کل جلسات"),
        help_text=_("کل تعداد جلسات در این پکیج")
    )
    total_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        verbose_name=_("قیمت کل پکیج"),
        help_text=_("قیمت کل پکیج (جمع همه اقساط)")
    )
    has_installment = models.BooleanField(
        default=False,
        verbose_name=_("قسط‌بندی تعریف‌شده"),
        help_text=_("آیا معلم قسط‌بندی برای این پکیج تعریف کرده؟")
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name=_("فعال"),
        help_text=_("آیا این پکیج برای فروش فعال است؟")
    )
    
    class Meta:
        verbose_name = _("پکیج آموزشی")
        verbose_name_plural = _("پکیج‌های آموزشی")
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', 'is_active']),
            models.Index(fields=['is_active', '-created_at']),
            models.Index(fields=['teacher', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.title} ({self.total_sessions} جلسه) - {self.teacher.name}"
    
    def get_installments(self):
        """دریافت اقساط مرتب‌شده این پکیج"""
        return self.installments.all().order_by('installment_number')
    
    def get_installment_count(self):
        """تعداد اقساط تعریف‌شده"""
        return self.installments.count()


class PackageInstallment(BaseModel):
    """
    قسط‌بندی پکیج آموزشی
    هر قسط شامل:
    - مبلغ قسط
    - شماره جلسه ای که این قسط تا قبل از آن باید پرداخت شود
    
    مثال:
    - قسط 1: ۲۰۰,۰۰۰ تومان (قبل از جلسه ۱)
    - قسط 2: ۱۸۰,۰۰۰ تومان (قبل از جلسه ۱۰)
    - قسط 3: ۱۲۰,۰۰۰ تومان (قبل از جلسه ۲۰)
    """
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='installments',
        verbose_name=_("پکیج"),
        help_text=_("پکیجی که این قسط متعلق به آن است")
    )
    installment_number = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        verbose_name=_("شماره قسط"),
        help_text=_("ترتیب قسط (1، 2، 3، ...)")
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        verbose_name=_("مبلغ قسط"),
        help_text=_("مبلغ این قسط به تومان")
    )
    session_number = models.PositiveIntegerField(
        verbose_name=_("شماره جلسه"),
        help_text=_("قسط باید قبل از شروع این جلسه پرداخت شود")
    )
    description = models.TextField(
        blank=True,
        verbose_name=_("توضیح"),
        help_text=_("توضیح اضافی درباره این قسط")
    )
    
    class Meta:
        verbose_name = _("قسط پکیج")
        verbose_name_plural = _("اقساط پکیج")
        # ترکیب unique: هر پکیج نمی‌تواند بیش از یک قسط برای یک شماره داشته باشد
        unique_together = [
            ('package', 'installment_number'),
            ('package', 'session_number'),
        ]
        ordering = ['package', 'installment_number']
        indexes = [
            models.Index(fields=['package', 'installment_number']),
            models.Index(fields=['package', 'session_number']),
        ]
    
    def __str__(self):
        return f"{self.package.title} - قسط {self.installment_number}: {self.amount:,} T (جلسه {self.session_number})"
    
    def clean(self):
        """تصدیق صحت داده‌های قسط"""
        from django.core.exceptions import ValidationError
        
        if self.session_number > self.package.total_sessions:
            raise ValidationError(
                _("شماره جلسه نمی‌تواند بیشتر از تعداد کل جلسات (%(total)d) باشد"),
                code='session_number_too_high',
                params={'total': self.package.total_sessions},
            )
        
        if self.session_number < 1:
            raise ValidationError(
                _("شماره جلسه باید حداقل ۱ باشد"),
                code='session_number_too_low',
            )


class StudentPackageEnrollment(BaseModel):
    """
    ثبت‌نام دانش‌آموز به پکیج آموزشی
    هر دانش‌آموز می‌تواند برای یک پکیج ثبت‌نام کند و می‌بایست اقساط آن را بپردازد
    """
    STATUS_CHOICES = [
        ('active', _("فعال")),
        ('completed', _("تکمیل‌شده")),
        ('cancelled', _("لغو‌شده")),
        ('suspended', _("تعلیق‌شده")),
    ]
    
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        limit_choices_to={'role': 'user'},
        related_name='package_enrollments',
        verbose_name=_("دانش‌آموز"),
        help_text=_("دانش‌آموزی که برای پکیج ثبت‌نام کرد")
    )
    package = models.ForeignKey(
        Package,
        on_delete=models.PROTECT,
        related_name='enrollments',
        verbose_name=_("پکیج"),
        help_text=_("پکیج آموزشی")
    )
    enrollment_date = models.DateTimeField(
        auto_now_add=True,
        verbose_name=_("تاریخ ثبت‌نام"),
        help_text=_("تاریخ و زمان ثبت‌نام دانش‌آموز")
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='active',
        verbose_name=_("وضعیت"),
        help_text=_("وضعیت فعلی ثبت‌نام")
    )
    completed_sessions_count = models.PositiveIntegerField(
        default=0,
        verbose_name=_("تعداد جلسات تکمیل‌شده"),
        help_text=_("تعداد جلسات‌ای که دانش‌آموز حضور داشته است")
    )
    notes = models.TextField(
        blank=True,
        verbose_name=_("یادداشت‌ها"),
        help_text=_("یادداشت‌های اضافی درباره ثبت‌نام")
    )
    
    class Meta:
        verbose_name = _("ثبت‌نام دانش‌آموز به پکیج")
        verbose_name_plural = _("ثبت‌نام‌های دانش‌آموزان به پکیج‌ها")
        unique_together = [('student', 'package')]
        ordering = ['-enrollment_date']
        indexes = [
            models.Index(fields=['student', 'status']),
            models.Index(fields=['package', 'status']),
            models.Index(fields=['status', '-enrollment_date']),
        ]
    
    def __str__(self):
        return f"{self.student.name} - {self.package.title} ({self.get_status_display()})"
    
    def get_paid_installments(self):
        """دریافت اقساط پرداخت‌شده"""
        return self.installment_payments.filter(payment_status='paid')
    
    def get_pending_installments(self):
        """دریافت اقساط در انتظار پرداخت"""
        return self.installment_payments.filter(payment_status__in=['pending', 'partial'])
    
    def can_attend_session(self, session_number):
        """
        بررسی آیا دانش‌آموز می‌تواند در این جلسه شرکت کند
        شرط: تمام اقساط قبل از این جلسه باید پرداخت شده باشند
        """
        if self.status != 'active':
            return False
        
        # پیدا کردن آخرین قسطی که باید قبل از این جلسه پرداخت شده باشد
        installment = self.package.installments.filter(
            session_number__lte=session_number
        ).last()
        
        if not installment:
            return True  # هیچ قسطی برای این جلسه یا قبل از آن تعریف نشده
        
        # بررسی پرداخت این قسط
        payment = self.installment_payments.filter(
            installment=installment
        ).first()
        
        return payment and payment.payment_status == 'paid'
    
    def get_next_due_installment(self):
        """دریافت اولین قسط پرداخت‌نشده"""
        return self.installment_payments.filter(
            payment_status__in=['pending', 'partial']
        ).order_by('installment__installment_number').first()


class StudentPackagePayment(BaseModel):
    """
    پرداخت اقساط پکیج توسط دانش‌آموز
    هر دانش‌آموز برای هر قسط از هر پکیج باید یک رکورد پرداخت داشته باشد
    """
    PAYMENT_STATUS_CHOICES = [
        ('pending', _("در انتظار پرداخت")),
        ('partial', _("جزئی")),
        ('paid', _("پرداخت‌شده")),
        ('failed', _("ناموفق")),
        ('refunded', _("بازگشت‌شده")),
    ]
    
    enrollment = models.ForeignKey(
        StudentPackageEnrollment,
        on_delete=models.CASCADE,
        related_name='installment_payments',
        verbose_name=_("ثبت‌نام"),
        help_text=_("ثبت‌نام دانش‌آموز به پکیج")
    )
    installment = models.ForeignKey(
        PackageInstallment,
        on_delete=models.PROTECT,
        related_name='payments',
        verbose_name=_("قسط"),
        help_text=_("قسطی که پرداخت برای آن است")
    )
    amount_due = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name=_("مبلغ مقرر"),
        help_text=_("مبلغ مقرر برای این قسط")
    )
    amount_paid = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
        verbose_name=_("مبلغ پرداختی"),
        help_text=_("مبلغ پرداخت‌شده (ممکن است جزئی باشد)")
    )
    payment_status = models.CharField(
        max_length=20,
        choices=PAYMENT_STATUS_CHOICES,
        default='pending',
        verbose_name=_("وضعیت پرداخت"),
        help_text=_("وضعیت فعلی پرداخت")
    )
    payment_ref = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        verbose_name=_("شناسه تراکنش"),
        help_text=_("شناسه تراکنش درگاه پرداخت")
    )
    first_payment_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("تاریخ اولین پرداخت"),
        help_text=_("تاریخ اولین پرداخت برای این قسط")
    )
    last_payment_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("تاریخ آخرین پرداخت"),
        help_text=_("تاریخ آخرین پرداخت برای این قسط")
    )
    completed_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("تاریخ تکمیل"),
        help_text=_("تاریخ تکمیل پرداخت (زمانی که مبلغ کامل پرداخت شود)")
    )
    notes = models.TextField(
        blank=True,
        verbose_name=_("یادداشت‌ها"),
        help_text=_("یادداشت‌های اضافی درباره پرداخت")
    )
    
    class Meta:
        verbose_name = _("پرداخت قسط پکیج")
        verbose_name_plural = _("پرداخت‌های قسط‌های پکیج")
        # هر دانش‌آموز برای هر قسط یک رکورد پرداخت داشته باشد
        unique_together = [('enrollment', 'installment')]
        ordering = ['enrollment', 'installment__installment_number']
        indexes = [
            models.Index(fields=['enrollment', 'payment_status']),
            models.Index(fields=['installment', 'payment_status']),
            models.Index(fields=['payment_status', '-last_payment_date']),
        ]
    
    def __str__(self):
        return f"{self.enrollment.student.name} - {self.installment.package.title} قسط {self.installment.installment_number}"
    
    def is_overdue(self):
        """بررسی آیا این قسط سررسیده است"""
        if self.payment_status == 'paid':
            return False
        
        # بررسی اینکه آیا برای جلسه مشخص‌شده زمان خوب تعریف است
        # (این بخش نیازمند تاریخ جلسات است که در مدل جداگانه قرار می‌گیرد)
        return False
    
    def get_remaining_amount(self):
        """مبلغ باقی‌مانده برای پرداخت"""
        return self.amount_due - self.amount_paid
    
    def is_fully_paid(self):
        """بررسی آیا این قسط به طور کامل پرداخت‌شده است"""
        return self.payment_status == 'paid' or self.amount_paid >= self.amount_due
    
    def save(self, *args, **kwargs):
        is_new = self.pk is None
        
        # تنظیم تاریخ اولین پرداخت
        if is_new and self.payment_status != 'pending':
            self.first_payment_date = timezone.now()
            self.last_payment_date = timezone.now()
        
        # بروزرسانی تاریخ آخرین پرداخت
        if self.payment_status != 'pending' and not is_new:
            self.last_payment_date = timezone.now()
        
        # تنظیم وضعیت بر اساس مبلغ پرداختی
        if self.amount_paid >= self.amount_due:
            self.payment_status = 'paid'
            self.completed_date = timezone.now()
        elif self.amount_paid > 0:
            self.payment_status = 'partial'
            self.last_payment_date = timezone.now()
        
        super().save(*args, **kwargs)
