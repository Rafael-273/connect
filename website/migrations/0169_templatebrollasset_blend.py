import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('website', '0168_externalmediajob_original_transcript')]

    operations = [
        migrations.AddField(
            model_name='templatebrollasset', name='blend_mode',
            field=models.CharField(default='normal', max_length=20),
        ),
        migrations.AddField(
            model_name='templatebrollasset', name='opacity',
            field=models.FloatField(default=1, validators=[
                django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(1),
            ]),
        ),
    ]
