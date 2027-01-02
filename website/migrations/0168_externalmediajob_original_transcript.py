from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('website', '0167_template_upload_processing')]

    operations = [
        migrations.CreateModel(
            name='ExternalMediaTranscript',
            fields=[
                ('job', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name='original_transcript', serialize=False, to='website.externalmediajob',
                )),
                ('segments', models.JSONField(editable=False)),
            ],
        ),
    ]
