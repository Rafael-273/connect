from urllib.parse import urljoin

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.http import require_safe


CALENDAR = '\r\n'.join((
    'BEGIN:VCALENDAR',
    'VERSION:2.0',
    'PRODID:-//Igreja Filadélfia//Espetáculo de Natal//PT-BR',
    'BEGIN:VEVENT',
    'UID:espetaculo-de-natal-2026@filadelfia',
    'DTSTAMP:20261214T130000Z',
    'DTSTART:20261220T220000Z',  # 19h em Brasília (UTC-3).
    'SUMMARY:Espetáculo de Natal - Igreja Filadélfia',
    r'LOCATION:Rua Van Lerbergue com a Rua 47\, Itaipuaçu\, Maricá - RJ',
    'END:VEVENT',
    'END:VCALENDAR',
    '',
))


@require_safe
def christmas_invitation(request):
    path = reverse('christmas_invitation')
    site_domain = settings.SITE_DOMAIN
    if site_domain and site_domain != 'localhost:8000' and site_domain != request.get_host():
        canonical_url = f'https://{site_domain}{path}'
    else:
        canonical_url = request.build_absolute_uri(path)

    return render(request, 'front/christmas_invitation.html', {
        'canonical_url': canonical_url,
        'og_image_url': urljoin(canonical_url, static('christmas_invitation/share.jpg')),
    })


@require_safe
def christmas_invitation_calendar(request):
    return HttpResponse(
        CALENDAR,
        content_type='text/calendar; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="natal-filadelfia.ics"'},
    )
