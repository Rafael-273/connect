from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('website', '0165_processing_metric_details')]

    operations = [
        migrations.AddField(
            model_name='subtitlestyle',
            name='uppercase',
            field=models.BooleanField(default=False),
        ),
    ]
