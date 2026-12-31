"""Resolve the caption design frozen in a timeline revision."""
from ..models.external_media import SubtitleStyle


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

def resolve_caption_style(job, revision, role):
    fallback = job.subtitle_style if role == 'source' else job.translated_subtitle_style or job.subtitle_style
    design = ((revision.timeline if revision else {}).get('caption_design') or {}).get(role)
    if not design:
        return fallback
    fields = {field.name: design[field.name] for field in SubtitleStyle._meta.fields if field.name in design}
    return SubtitleStyle(**fields, font_name=design['font'], primary_color=design['color'])
