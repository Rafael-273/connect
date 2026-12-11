from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('website', '0160_media_secretariat_group')]

    operations = [
        migrations.AlterField(
            model_name='mediacontent',
            name='status',
            field=models.CharField(
                choices=[
                    ('pending', 'Pendente'),
                    ('in_progress', 'Em andamento'),
                    ('review', 'Em Revisão'),
                    ('approved', 'Finalizado'),
                    ('scheduled', 'Agendado'),
                    ('published', 'Publicado'),
                ],
                default='pending',
                max_length=20,
                verbose_name='Status',
            ),
        ),
    ]
