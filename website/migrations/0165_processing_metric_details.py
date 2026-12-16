from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('website', '0164_project_editor_versions')]

    operations = [
        migrations.AddField(
            model_name='processingmetric',
            name='details',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
