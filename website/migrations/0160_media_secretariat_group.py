from django.db import migrations


def create_secretariat_team(apps, schema_editor):
    alias = schema_editor.connection.alias
    ministry_model = apps.get_model('website', 'Ministry')
    ministry = ministry_model.objects.using(alias).filter(code='midia_externa', deleted__isnull=True).first()
    if not ministry:
        ministry = ministry_model.objects.using(alias).filter(name__iexact='Mídia Externa', deleted__isnull=True).first()
    if not ministry:
        return

    content_type, _ = apps.get_model('contenttypes', 'ContentType').objects.using(alias).get_or_create(
        app_label='website', model='mediapublication',
    )
    group, _ = apps.get_model('auth', 'Group').objects.using(alias).get_or_create(name='Mídia · Secretaria de Divulgação')
    permissions = apps.get_model('auth', 'Permission').objects.using(alias)
    for codename, name in (
        ('manage_media_publications', 'Pode gerenciar o planejamento de divulgação'),
        ('manage_media_secretariat_schedules', 'Pode gerenciar escalas pela Secretaria da Mídia'),
    ):
        permission, _ = permissions.get_or_create(content_type=content_type, codename=codename, defaults={'name': name})
        group.permissions.add(permission)
    teams = apps.get_model('website', 'MediaSubTeam').objects.using(alias)
    team = teams.filter(ministry=ministry, name__iexact='Secretaria', deleted__isnull=True).first()
    if team is None:
        # Retain any archived team and its participation history.
        team, _ = teams.get_or_create(ministry=ministry, name='Secretaria')
        if team.deleted:
            teams.filter(pk=team.pk).update(deleted=None, deleted_by_cascade=False, is_active=True)
    teams.filter(pk=team.pk).update(permission_group=group)


class Migration(migrations.Migration):
    dependencies = [('website', '0159_media_publicity')]

    operations = [migrations.RunPython(create_secretariat_team, migrations.RunPython.noop)]
