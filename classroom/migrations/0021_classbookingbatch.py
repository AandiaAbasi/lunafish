from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('classroom', '0020_withdrawalrequest_receipt_image'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ClassBookingBatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True, null=True, verbose_name='Created at')),
                ('updated_at', models.DateTimeField(auto_now=True, null=True, verbose_name='Updated at')),
                ('total_amount', models.DecimalField(max_digits=18, decimal_places=2)),
                ('payment_status', models.CharField(max_length=20, choices=[('not_paid', 'پرداخت نشده'), ('paid', 'پرداخت شده'), ('failed', 'ناموفق')], default='not_paid')),
                ('track_id', models.CharField(max_length=255, null=True, blank=True, unique=True)),
                ('paid_at', models.DateTimeField(null=True, blank=True)),
                ('student', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='class_booking_batches', to=settings.AUTH_USER_MODEL)),
                ('subject', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='booking_batches', to='classroom.teachingsubject')),
            ],
            options={'verbose_name': 'خرید گروهی جلسات', 'verbose_name_plural': 'خریدهای گروهی جلسات'},
        ),
        migrations.AddField(
            model_name='classbooking',
            name='batch',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='bookings', to='classroom.classbookingbatch', verbose_name='خرید گروهی'),
        ),
    ]
