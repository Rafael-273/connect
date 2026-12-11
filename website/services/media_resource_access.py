from django.db.models import Q

from website.models import MediaResource, MediaSubTeam
from website.services.ministry_organization import media_ministry


def member_media_teams(member):
    ministry = media_ministry()
    if not ministry or not member or not member.is_active or member.deleted:
        return MediaSubTeam.objects.none()
    if not member.ministry_memberships.filter(ministry=ministry, is_active=True, deleted__isnull=True).exists():
        return MediaSubTeam.objects.none()
    return MediaSubTeam.objects.filter(ministry=ministry, is_active=True).filter(
        Q(leader=member) | Q(memberships__member=member, memberships__is_active=True, memberships__deleted__isnull=True)
    ).distinct()


def accessible_media_resources(member, *, manager=False):
    if manager:
        return MediaResource.objects.all()
    return MediaResource.objects.filter(is_active=True, access_teams__in=member_media_teams(member)).distinct()
