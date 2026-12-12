from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('website', '0162_render_cost_reconciliation')]

    operations = [
        migrations.CreateModel(
            name='ProcessingCurrencyQuote',
            fields=[
                ('currency', models.CharField(max_length=3, primary_key=True, serialize=False)),
                ('brl_per_usd', models.DecimalField(decimal_places=8, max_digits=18)),
                ('quoted_at', models.DateTimeField()),
                ('checked_at', models.DateTimeField()),
            ],
        ),
    ]
