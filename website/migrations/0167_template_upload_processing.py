from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('website', '0166_subtitlestyle_uppercase')]

    operations = [
        migrations.AddField(
            model_name='mediatemplateversion',
            name='upload_processing',
            field=models.CharField(
                choices=[
                    ('FULL', 'Preparar prévia e sugerir cortes por IA'),
                    ('PREVIEW_ONLY', 'Preparar prévia sem sugestões de IA'),
                    ('ON_GENERATE', 'Processar ao clicar em Gerar vídeo'),
                ],
                default='FULL',
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name='projectblockmedia',
            name='preview_status',
            field=models.CharField(
                choices=[
                    ('PENDING', 'Preparando preview'),
                    ('READY', 'Preview pronto'),
                    ('ERROR', 'Falha no preview'),
                    ('DEFERRED', 'Prévia adiada'),
                ],
                default='PENDING',
                max_length=16,
            ),
        ),
    ]
