"""
PPPoE subscriptions now end at 23:59:59 Nairobi time (BillingPlan.expiry_from).
Move every live PPPoE subscription's expiry to the end of its own day, so the
existing customer base joins the midnight schedule at once instead of over a
billing cycle. Only ever later, never earlier: nobody loses time. Uses
QuerySet.update(), so no subscription signal (router call) fires.
"""
from django.db import migrations
from django.utils import timezone


def to_midnight(apps, schema_editor):
    Subscription = apps.get_model('billing', 'Subscription')
    live = Subscription.objects.filter(status='active', expiry_date__gt=timezone.now(),
                                       plan__service_type='pppoe')
    for pk, expiry in live.values_list('pk', 'expiry_date'):
        end = timezone.localtime(expiry).replace(hour=23, minute=59, second=59, microsecond=0)
        if end > expiry:
            Subscription.objects.filter(pk=pk).update(expiry_date=end)


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0020_free_trial'),
    ]

    operations = [
        migrations.RunPython(to_midnight, migrations.RunPython.noop),
    ]
