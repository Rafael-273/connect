"""Adapt spatial values in an editable snapshot; its time coordinates stay intact."""
from hashlib import sha256
import json


from ..models.external_media import RenderPreset, SubtitleStyle
from .auto_reframe import AutoReframePlan, AutoReframeService, ReframeKeyframe
from .text_composition import is_graphic


FORMATS = (
    ('screen', 'Telão Filadélfia', 3840, 1200),
    ('horizontal', 'Horizontal Full HD', 1920, 1080),
    ('reels', 'Reels, Stories e Shorts', 1080, 1920),
    ('square', 'Feed quadrado', 1080, 1080),
    ('portrait', 'Feed vertical', 1080, 1350),
)
FRAMING_CHOICES = (
    ('preserve', 'Preservar enquadramento'),
    ('cover', 'Preencher'),
    ('contain', 'Ajustar sem cortar'),
    ('center', 'Centralizar'),
)


def parse_format(data):
    formats = {key: (label, width, height) for key, label, width, height in FORMATS}
    choice = data.get('format')
    framing = data.get('framing')
    if framing not in dict(FRAMING_CHOICES):
        raise ValueError('Escolha uma estratégia de enquadramento.')
    if choice in formats:
        return (*formats[choice], framing)
    if choice == 'custom':
        try:
            width, height = int(data['width']), int(data['height'])
            if all(64 <= side <= 4096 and side % 2 == 0 for side in (width, height)):
                return ('Personalizado', width, height, framing)
        except (KeyError, TypeError, ValueError):
            pass
    raise ValueError('Use uma resolução válida, com dimensões pares de 64 a 4096 px.')


def adapted_preset(source, label, width, height):
    # Reuse a preset only if its encoding settings match the source edition.
    recipe = {
        'width': width, 'height': height, 'video_codec': source.video_codec,
        'audio_codec': source.audio_codec, 'video_crf': source.video_crf,
        'extra_ffmpeg_args': source.extra_ffmpeg_args,
    }
    existing = RenderPreset.objects.filter(**recipe).order_by('-is_active', 'pk').first()
    if existing:
        return existing
    digest = sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:12]
    return RenderPreset.objects.get_or_create(
        code=f'editor-{width}x{height}-{digest}',
        defaults={**recipe, 'name': f'{label} · {width} × {height} · {digest}', 'is_active': False},
    )[0]


def adapt_caption_style(style, source, width, height):
    if not style:
        return None
    scale = min(width, height) / min(source['width'], source['height'])
    margin = .20 if height / width >= 1.7 and style.alignment <= 3 else .08 if height > width else .04
    measurements = ('font_size', 'outline_width', 'shadow', 'shadow_size', 'shadow_blur',
                    'background_padding_x', 'background_padding_y', 'background_radius')
    values = {field.name: getattr(style, field.name) for field in SubtitleStyle._meta.fields
              if field.name not in {'id', 'name', 'deleted', 'deleted_by_cascade', 'created_at', 'update_at', 'is_active'}}
    values.update({key: round(values[key] * scale) for key in measurements})
    values['font_size'] = max(4, values['font_size'])
    values['margin_bottom'] = max(round(style.margin_bottom * scale), round(height * margin))
    values['max_characters'] = min(style.max_characters, max(8, round(width * 1.45 / values['font_size'])))
    if all(getattr(style, key) == value for key, value in values.items()):
        return style
    digest = sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:12]
    return SubtitleStyle.objects.get_or_create(
        name=f'Legenda adaptada · {digest}', defaults={**values, 'is_active': False},
    )[0]


def _reproject_plan(reference, source, width, height):
    if not reference or not reference.get('plan'):
        return reference
    sw, sh = reference.get('analysis_width'), reference.get('analysis_height')
    if not sw or not sh:
        return None
    try:
        old = AutoReframePlan.from_dict(reference['plan'])
    except (KeyError, TypeError, ValueError):
        return None
    if not old.crop_width or not old.crop_height:
        return None
    old_w, old_h = AutoReframeService.cover_crop_size(sw, sh, source['width'], source['height'])
    new_w, new_h = AutoReframeService.cover_crop_size(sw, sh, width, height)
    zoom = max(1, min(old_w / old.crop_width, old_h / old.crop_height))
    new_w, new_h = max(2, int(new_w / zoom) // 2 * 2), max(2, int(new_h / zoom) // 2 * 2)
    frames = tuple(ReframeKeyframe(
        frame.time_seconds,
        min(sw - new_w, max(0, frame.x + (old.crop_width - new_w) / 2)),
        min(sh - new_h, max(0, frame.y + (old.crop_height - new_h) / 2)),
    ) for frame in old.keyframes)
    return {**reference, 'plan': AutoReframePlan(new_w, new_h, frames).as_dict()}


def _safe_position(value, half_extent):
    if value is None or not 0 <= value <= 1:
        return value
    margin = min(.5, .06 + half_extent)
    return min(1 - margin, max(margin, value))


def _adapt_overlays(items, source, width, height):
    # Graphic units already follow the short side. Preserve type hierarchy and
    # off-canvas motion, and reflow a box when the new canvas cannot fit it.
    unit = min(width, height) / 1080
    resize = min(width, height) / min(source['width'], source['height'])
    width_ratio = source['width'] * resize / width
    group_ids = {item['id'] for item in items if item.get('type') == 'TEXT_GROUP'}
    for item in items:
        position = item.get('position') or {}
        poses = [position, *item.get('keyframes', [])]
        height_ratio = 0
        if is_graphic(item):
            max_scale = max(float(pose.get('scale', position.get('scale', 1))) for pose in poses)
            box = position.get('box_width', 720)
            limit = .88 * width / (unit * max(.05, max_scale))
            position['box_width'] = max(16, min(box, limit))
            if item['type'] == 'TEXT' and box > limit:
                item.setdefault('style', {})['wrap'] = True
            extent = position['box_width'] * unit / width
            height_ratio = position.get('box_height', 0) * unit / height
            if item.get('parent_id') in group_ids or item['id'] in group_ids:
                # Origins and child positions share the same coordinate space.
                # Rebase that space together to retain the layout of the group.
                factor = min(1, width_ratio)
                for pose in [*poses, item.get('origin', {})]:
                    if 'x' in pose and 0 <= pose['x'] <= 1:
                        pose['x'] = .5 + (pose['x'] - .5) * factor
                if item.get('parent_id') in group_ids:
                    continue
        else:
            extent = min(.88, position.get('width', .24) * width_ratio)
            position['width'] = extent
            style = item.get('style') or {}
            for key in ('font_size', 'padding', 'border_radius'):
                if key in style:
                    style[key] = max(0, round(style[key] * resize))
        for pose in poses:
            scale = float(pose.get('scale', position.get('scale', 1)))
            if 'x' in pose:
                pose['x'] = _safe_position(pose['x'], extent * scale / 2)
            if 'y' in pose:
                pose['y'] = _safe_position(pose['y'], height_ratio * scale / 2)


def _adapt_brolls(items, source, width, height, framing):
    for item in items:
        if item.get('display_mode') == 'OVERLAY':
            ratio = min(width, height) * source['width'] / (min(source['width'], source['height']) * width)
            for pose in (item.setdefault('transform', {}), *item.get('transform_keyframes', [])):
                if 'scale' in pose:
                    pose['scale'] = min(.88, max(.08, pose['scale'] * ratio))
                if 'x' in pose:
                    pose['x'] = _safe_position(pose['x'], pose.get('scale', item['transform'].get('scale', .28)) / 2)
        elif framing != 'preserve':
            item['fit'] = 'CONTAIN' if framing == 'contain' else 'COVER'
            if framing == 'center':
                item['transform'] = {'x': .5, 'y': .5, 'scale': 1}


def adapt_snapshot(project, timeline, decisions, settings, *, dimensions):
    _, width, height, framing = dimensions
    source = dict(timeline['sequence'])
    timeline['sequence'].update(width=width, height=height)
    settings['format_framing'] = framing
    _adapt_overlays(timeline.get('overlays', []), source, width, height)
    _adapt_brolls(timeline.get('brolls', []), source, width, height, framing)
    for key, items in (('overlays', timeline.get('overlays', [])), ('brolls', timeline.get('brolls', []))):
        for track in timeline.get('overlay_tracks' if key == 'overlays' else 'broll_tracks', []):
            track['clips'] = items
        for track in timeline.get('video_tracks', []):
            if track.get('role') == ('overlay' if key == 'overlays' else 'broll'):
                track['clips'] = items
    for operation in decisions.get('operations', []):
        if operation.get('type') != 'reframe':
            continue
        if framing in {'preserve', 'contain'}:
            operation['plan_reference'] = (
                _reproject_plan(operation.get('plan_reference'), source, width, height) if framing == 'preserve' else None
            )
        else:
            operation.pop('plan_reference', None)
        if framing == 'center':
            (operation.get('metadata') or {}).pop('manual_transform', None)
    if framing == 'center':
        for clip in timeline.get('clips', []):
            clip['effects'] = [effect for effect in clip.get('effects', []) if effect.get('type') != 'transform']
        for track in timeline.get('video_tracks', []):
            if track.get('role') == 'main':
                track['clips'] = timeline.get('clips', [])
    timeline['sequence']['format_framing'] = framing
    timeline['decisions'] = decisions.get('operations', [])
    settings['auto_reframe_plans'] = [
        _reproject_plan(item, source, width, height) if framing == 'preserve' else None
        for item in settings.get('auto_reframe_plans') or []
    ]
    if project.render_job_id:
        from .preview import PreviewCompositionService
        job = project.render_job
        job.subtitle_style = adapt_caption_style(job.subtitle_style, source, width, height)
        job.translated_subtitle_style = adapt_caption_style(job.translated_subtitle_style, source, width, height)
        job.save(update_fields=['subtitle_style', 'translated_subtitle_style', 'update_at'])
        timeline['caption_styles'] = PreviewCompositionService.caption_styles(project)
