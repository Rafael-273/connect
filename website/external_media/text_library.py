"""Font import, immutable storage, and on-demand loading for graphic overlays."""
import hashlib
import io
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import transaction
from fontTools.ttLib import TTFont, TTLibError
from PIL import ImageFont

from ..models.external_media import GraphicFontFace, get_external_media_storage

MAX_FONT_BYTES = 12 * 1024 * 1024
BUNDLED_FACES = {
    f'montserrat-{weight}': {
        'id': f'montserrat-{weight}', 'family': 'Montserrat', 'weight': weight, 'italic': False,
        'filename': f'Montserrat-{style}.ttf', 'source': 'bundled',
    }
    for weight, style in [(400, 'Regular'), (600, 'SemiBold'), (700, 'Bold')]
}


def describe_face(face):
    return {
        'id': face.pk, 'family': face.family, 'weight': face.weight, 'italic': face.italic,
        'source': face.source, 'license': face.license,
    }


def resolve_face(value, *, active=True):
    if not isinstance(value, str) or value not in BUNDLED_FACES and len(value) != 64:
        raise ValueError('Fonte inválida.')
    if value not in BUNDLED_FACES:
        faces = GraphicFontFace.objects.filter(pk=value)
        if active:
            faces = faces.filter(is_active=True)
        if not faces.exists():
            raise ValueError('A fonte selecionada não está disponível na biblioteca.')
    return value


@lru_cache(maxsize=24)
def font_bytes(face_id):
    if face_id in BUNDLED_FACES:
        path = Path(settings.BASE_DIR) / 'static' / 'fonts' / 'subtitles' / BUNDLED_FACES[face_id]['filename']
        return path.read_bytes()
    face = GraphicFontFace.objects.get(pk=face_id)
    with get_external_media_storage().open(face.storage_name, 'rb') as source:
        return source.read(MAX_FONT_BYTES + 1)


def import_face(data, member, *, source, license_text):
    if not data or len(data) > MAX_FONT_BYTES:
        raise ValueError('Selecione uma fonte de até 12 MB.')
    try:
        with TTFont(io.BytesIO(data), recalcTimestamp=False) as font:
            names = font['name']
            family = names.getDebugName(16) or names.getDebugName(1)
            metrics = font['OS/2']
            weight = max(1, min(1000, metrics.usWeightClass))
            italic = bool(metrics.fsSelection & 1)
            if not family or not font.getBestCmap():
                raise ValueError('A fonte precisa ter uma família e glifos Unicode.')
            if source == 'upload' and metrics.fsType & (0x2 | 0x200):
                raise ValueError('A fonte tem restrições de incorporação.')
            if not license_text:
                license_text = names.getDebugName(14) or names.getDebugName(13) or ''
            # FreeType can open the same SFNT bytes served to the browser.
            if font.flavor:
                font.flavor = None
                output = io.BytesIO()
                font.save(output)
                data = output.getvalue()
        if len(data) > MAX_FONT_BYTES:
            raise ValueError('A fonte descompactada excede 12 MB.')
        ImageFont.truetype(io.BytesIO(data), 24)
    except (TTLibError, OSError, KeyError, AssertionError, ImportError, OverflowError) as error:
        raise ValueError('Arquivo de fonte incompatível. Use TTF, OTF, WOFF ou WOFF2.') from error
    digest = hashlib.sha256(data).hexdigest()
    extension = 'otf' if data.startswith(b'OTTO') else 'ttf'
    with transaction.atomic():
        face, created = GraphicFontFace.objects.get_or_create(pk=digest, defaults={
            'family': family[:150], 'weight': weight, 'italic': italic,
            'source': source, 'license': license_text[:500], 'uploaded_by': member,
        })
        if created:
            storage = get_external_media_storage()
            path = f'external_media/graphic-fonts/{digest}.{extension}'
            face.storage_name = path if storage.exists(path) else storage.save(path, ContentFile(data))
            face.save(update_fields=['storage_name'])
        elif not face.is_active:
            face.is_active = True
            face.save(update_fields=['is_active'])
    return face


def google_catalog():
    api_key = getattr(settings, 'GOOGLE_FONTS_API_KEY', '')
    if not api_key:
        return []
    result = cache.get('external-media:google-fonts:v1')
    if result is not None:
        return result
    try:
        response = requests.get('https://www.googleapis.com/webfonts/v1/webfonts',
                                params={'key': api_key, 'sort': 'popularity'}, timeout=(4, 12))
        response.raise_for_status()
        result = response.json()['items']
    except (requests.RequestException, ValueError, KeyError) as error:
        raise ValueError('O catálogo do Google Fonts está temporariamente indisponível.') from error
    cache.set('external-media:google-fonts:v1', result, 86400)
    return result


def import_google_font(family, variant, member):
    catalog = next((item for item in google_catalog() if item['family'] == family), None)
    url = (catalog or {}).get('files', {}).get(variant, '')
    parts = urlsplit(url)
    if parts.hostname != 'fonts.gstatic.com' or not parts.path.startswith('/s/'):
        raise ValueError('Família ou variante indisponível no Google Fonts.')
    try:
        with requests.get(f'https://fonts.gstatic.com{parts.path}', stream=True, allow_redirects=False,
                          timeout=(4, 15)) as response:
            if response.status_code != 200:
                raise ValueError('O arquivo selecionado está indisponível no Google Fonts.')
            data = bytearray()
            for chunk in response.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_FONT_BYTES:
                    raise ValueError('A fonte excede 12 MB.')
    except requests.RequestException as error:
        raise ValueError('Não foi possível baixar a fonte selecionada.') from error
    return import_face(bytes(data), member, source='google', license_text='')
