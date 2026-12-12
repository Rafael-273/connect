from datetime import datetime, timezone
from decimal import Decimal

from django.db import migrations, models
from django.utils import timezone as django_timezone


def prepare_reconciliation(apps, schema_editor):
    run = apps.get_model('website', 'ProcessingRun')
    rate = apps.get_model('website', 'ProcessingRate')
    db = schema_editor.connection.alias
    now = django_timezone.now()
    # Revisit legacy snapshots once to capture the immutable task ID and price attempts.
    run.objects.using(db).filter(
        provider='render', external_id__isnull=False, last_synced_at__isnull=False,
        status__in=['completed', 'succeeded', 'failed', 'canceled'], next_sync_at__isnull=True,
    ).exclude(external_id='').update(next_sync_at=now)

    # The September change kept Pro Plus on fixed billing. Use the first full
    # UTC day after the public rollout date to avoid assuming its cutoff hour.
    fixed = {'4c-8g': '1.00', 'pro_plus': '1.00'}
    for plan, hourly in fixed.items():
        tariffs = rate.objects.using(db).filter(provider='render', plan=plan)
        if not tariffs.exists():
            tariffs.create(plan=plan, provider='render', fixed_hour_usd=Decimal(hourly),
                           effective_from=datetime(2026, 9, 2, tzinfo=timezone.utc),
                           source='https://render.com/docs/workflows-limits')


class Migration(migrations.Migration):
    dependencies = [('website', '0161_mediacontent_in_progress_label')]

    operations = [
        migrations.AddField(
            model_name='processingrun',
            name='provider_task_id',
            field=models.CharField(blank=True, db_index=True, max_length=160),
        ),
        migrations.CreateModel(
            name='ProcessingSyncState',
            fields=[
                ('provider', models.CharField(max_length=32, primary_key=True, serialize=False)),
                ('next_allowed_at', models.DateTimeField(null=True)),
                ('last_checked_at', models.DateTimeField(null=True)),
                ('last_recheck_requested_at', models.DateTimeField(null=True)),
                ('last_error', models.CharField(blank=True, max_length=255)),
            ],
        ),
        migrations.RunPython(prepare_reconciliation, migrations.RunPython.noop),
    ]
