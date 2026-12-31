"""Resolve the caption design frozen in a timeline revision."""
from io import BytesIO
from shutil import copyfile

from django.urls import reverse
from fontTools.ttLib import TTFont

from ..models.external_media import GraphicFontFace, SubtitleStyle
from .text_library import BUNDLED_FACES, describe_face, font_bytes, resolve_face


SUBTITLE_FONT_CHOICES = [
    ('Arial', 'Arial'),
    ('Helvetica', 'Helvetica'),
    ('Verdana', 'Verdana'),
    ('Tahoma', 'Tahoma'),
    ('Trebuchet MS', 'Trebuchet MS'),
    ('Georgia', 'Georgia'),
    ('Times New Roman', 'Times New Roman'),
    ('Courier New', 'Courier New'),
    ('Montserrat', 'Montserrat'),
    ('Poppins', 'Poppins'),
    ('Inter', 'Inter'),
    ('Roboto', 'Roboto'),
    ('Open Sans', 'Open Sans'),
    ('Lato', 'Lato'),
    ('Bebas Neue', 'Bebas Neue'),
    ('Impact', 'Impact'),
]

CAPTION_GLOW_DEFAULTS = {
    'glow_enabled': False,
    'glow_color': '#ffcb64',
    'glow_opacity': 85,
    'glow_radius': 18,
    'glow_period_ms': 900,
}


def resolve_caption_style(job, revision, role):
    fallback = job.subtitle_style if role == 'source' else job.translated_subtitle_style or job.subtitle_style
    design = ((revision.timeline if revision else {}).get('caption_design') or {}).get(role)
    if not design:
        return fallback
    fields = {field.name: design[field.name] for field in SubtitleStyle._meta.fields if field.name in design}
    style = SubtitleStyle(**fields, font_name=design['font'], primary_color=design['color'])
    style.font_face = design.get('font_face')
    if design.get('glow_enabled') and design.get('glow_opacity', CAPTION_GLOW_DEFAULTS['glow_opacity']):
        style.caption_glow = {key: design.get(key, value) for key, value in CAPTION_GLOW_DEFAULTS.items()}
    return style


def caption_font_face(face_id, *, active=True):
    from .services import SubtitleService

    resolve_face(face_id, active=active)
    face = BUNDLED_FACES.get(face_id) or describe_face(GraphicFontFace.objects.get(pk=face_id))
    return {
        'id': face_id, 'family': face['family'], 'weight': face['weight'], 'italic': face['italic'],
        'url': reverse('external_media_graphic_font', args=[face_id]),
        'font_em_scale': SubtitleService.preview_font_em_scale(face['family'], face['weight'], face_id),
    }


def caption_font_family(face_id):
    return f'LabaredaCaption-{face_id[:40]}'


def caption_fonts_dir(bundled_dir, workdir, *styles):
    ids = {face['id'] for style in styles if (face := getattr(style, 'font_face', None))}
    if not ids:
        return bundled_dir
    directory = workdir / 'caption-fonts'
    directory.mkdir(exist_ok=True)
    for source in bundled_dir.glob('*.[ot]tf'):
        copyfile(source, directory / source.name)
    for face_id in ids:
        family = caption_font_family(face_id)
        # Give each selected face its own family so libass cannot pick a
        # different build or variant with the same installed font name.
        with TTFont(BytesIO(font_bytes(face_id)), recalcTimestamp=False) as font:
            names = font['name']
            for record in names.names[:]:
                if record.nameID in (1, 3, 4, 6, 16, 18, 21):
                    names.setName(family, record.nameID, record.platformID, record.platEncID, record.langID)
            suffix = 'otf' if font.sfntVersion == 'OTTO' else 'ttf'
            font.save(directory / f'{family}.{suffix}')
    return directory
