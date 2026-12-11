from website.models import MediaSubTeamMembership
from website.services.ministry_organization import media_ministry
from website.services.schedule_visibility import can_manage_media_schedules

MANAGE = 'manage_media_publications'
CORRECT = 'correct_media_publication'
SCHEDULES = 'manage_media_secretariat_schedules'


def is_publicity_leader(user):
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_staff or user.user_type == 'admin':
        return True
    ministry = media_ministry()
    return bool(ministry and can_manage_media_schedules(user, ministry))


def can_use_publicity(user, permission=MANAGE):
    if not user.is_authenticated or not user.is_active:
        return False
    if is_publicity_leader(user) or user.has_perm(f'website.{permission}'):
        return True
    ministry = media_ministry()
    return bool(ministry and ministry.is_active and MediaSubTeamMembership.objects.filter(
        is_active=True, member__user=user, member__is_active=True, member__deleted__isnull=True,
        member__ministry_memberships__ministry=ministry, member__ministry_memberships__is_active=True,
        member__ministry_memberships__deleted__isnull=True,
        sub_team__ministry=ministry, sub_team__is_active=True, sub_team__deleted__isnull=True,
        sub_team__permission_group__permissions__content_type__app_label='website',
        sub_team__permission_group__permissions__content_type__model='mediapublication',
        sub_team__permission_group__permissions__codename=permission,
    ).exists())
