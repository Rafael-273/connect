"""Resolve the caption design frozen in a timeline revision."""
from ..models.external_media import SubtitleStyle


def resolve_caption_style(job, revision, role):
    fallback = job.subtitle_style if role == 'source' else job.translated_subtitle_style or job.subtitle_style
    design = ((revision.timeline if revision else {}).get('caption_design') or {}).get(role)
    if not design:
        return fallback
    fields = {field.name: design[field.name] for field in SubtitleStyle._meta.fields if field.name in design}
    return SubtitleStyle(**fields, font_name=design['font'], primary_color=design['color'])
