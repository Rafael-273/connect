from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('website', '0157_audiocatalogauthorization')]

    operations = [
        migrations.AddField(
            model_name='member',
            name='editor_audio_presets',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
