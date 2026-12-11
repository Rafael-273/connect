"""Editable graphic overlays stored in InternalTimeline revisions."""

import io
import math
import re
import uuid
from copy import deepcopy

from PIL import Image, ImageColor

from .transitions import normalize_transitions, number

VERSION = 1
GROUP = 'TEXT_GROUP'
POSE = {'x': .5, 'y': .5, 'scale': 1, 'rotation': 0, 'opacity': 1}
TRANSFORMS = {
    'x': (-4, 5), 'y': (-4, 5), 'scale': (.05, 8), 'rotation': (-3600, 3600),
    'opacity': (0, 1), 'box_width': (16, 4096), 'box_height': (16, 4096),
}
STYLE_NUMBERS = {
    'font_size': (4, 600), 'letter_spacing': (-20, 100), 'line_height': (.5, 4),
    'fill_opacity': (0, 1), 'stroke_opacity': (0, 1), 'stroke_width': (0, 40),
    'shadow_opacity': (0, 1), 'shadow_distance': (0, 120), 'shadow_angle': (-360, 360),
    'shadow_blur': (0, 60), 'background_opacity': (0, 1), 'padding': (0, 200),
    'border_radius': (0, 300),
}
COLORS = ('color', 'stroke_color', 'shadow_color', 'background')
OPTIONS = {
    'alignment': ('left', 'center', 'right'), 'vertical_alignment': ('top', 'middle', 'bottom'),
    'text_case': ('none', 'upper', 'lower'),
}
TOGGLES = ('wrap', 'underline', 'strike', 'stroke_enabled', 'shadow_enabled', 'background_enabled')


def is_graphic(item):
    return item.get('graphic_version') == VERSION and item.get('type') in ('TEXT', GROUP)


def clean_style(style, *, active_font=True):
    if not isinstance(style, dict):
        raise ValueError('Estilo de texto inválido.')
    result = {key: number(style[key], *limits) for key, limits in STYLE_NUMBERS.items() if key in style}
    for key in COLORS:
        if key in style:
            if not isinstance(style[key], str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', style[key]):
                raise ValueError('Informe uma cor hexadecimal de seis dígitos.')
            result[key] = style[key]
    for key, choices in OPTIONS.items():
        if key in style:
            if style[key] not in choices:
                raise ValueError('Opção tipográfica inválida.')
            result[key] = style[key]
    for key in TOGGLES:
        if key in style:
            if type(style[key]) is not bool:
                raise ValueError('Opção de texto inválida.')
            result[key] = style[key]
    if 'font_face' in style:
        from .text_library import resolve_face
        result['font_face'] = resolve_face(style['font_face'], active=active_font)
    return result


def keyframes(points, length):
    if not isinstance(points, list) or len(points) > 64:
        raise ValueError('Um elemento aceita até 64 keyframes.')
    unique = {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError('Keyframe inválido.')
        time = round(number(point.get('time_ms'), 0, length))
        unique[time] = {'time_ms': time, **{
            key: number(point[key], *TRANSFORMS[key]) for key in POSE if key in point
        }}
    return [unique[time] for time in sorted(unique)]


def sample_pose(item, elapsed):
    pose = {**POSE, **item.get('position', {})}
    points = item.get('keyframes', [])
    if not points:
        return pose
    before = next((point for point in reversed(points) if point['time_ms'] <= elapsed), None)
    after = next((point for point in points if point['time_ms'] > elapsed), None)
    if before is None:
        before = {'time_ms': 0}
    if after is None:
        return {**pose, **{key: before[key] for key in POSE if key in before}}
    factor = (elapsed - before['time_ms']) / (after['time_ms'] - before['time_ms'])
    for key in POSE:
        first = before.get(key, pose[key])
        pose[key] = first + (after.get(key, pose[key]) - first) * factor
    return pose


def descendants(overlays, item):
    children = [child for child in overlays if child.get('parent_id') == item['id']]
    return [child for child in children for child in (child, *descendants(overlays, child))]


def roots(overlays):
    return [item for item in overlays if not item.get('parent_id')]


def _legacy_color(value, fallback):
    try:
        rgb = ImageColor.getrgb(value or fallback)
    except (ValueError, TypeError):
        return fallback
    return '#{:02x}{:02x}{:02x}'.format(*rgb[:3])


def upgrade(item, sequence):
    if is_graphic(item):
        return
    from .text_library import BUNDLED_FACES

    style = item.get('style') or {}
    units = min(sequence['width'], sequence['height']) / 1080
    position = item.get('position') or {}
    width = position.get('width', style.get('max_width', .24))
    width = max(80, min(sequence['width'], width * sequence['width'] if width <= 1 else width))
    old_font = style.get('font')
    face = next((face for face in BUNDLED_FACES.values() if old_font == face['filename']), BUNDLED_FACES['montserrat-700'])
    item['position'] = {
        **POSE, 'x': position.get('x', .5), 'y': position.get('y', .82),
        'box_width': round(min(4096, width / units)),
        'opacity': position.get('opacity', style.get('opacity', 1)),
        'rotation': position.get('rotation', style.get('rotation', 0)),
    }
    item['style'] = {
        'font_face': face['id'], 'font_size': min(600, (style.get('font_size') or round(width * .11)) / units),
        'padding': min(200, (style.get('padding') or 24) / units),
        'border_radius': (style.get('border_radius') or 0) / units,
        'background_enabled': True, 'background': _legacy_color(style.get('background'), '#000000'),
        'background_opacity': style.get('background_opacity', .72),
        'color': _legacy_color(style.get('color'), '#FFFFFF'), 'alignment': style.get('alignment', 'center'),
    }
    item['graphic_version'] = VERSION
    animation = item.get('animation') or {}
    if 'transitions' not in item and animation.get('type') not in (None, 'NONE'):
        kind = animation['type']
        edge = {'duration_ms': max(50, round(1000 * float(animation.get('duration') or .35))),
                'easing': str(animation.get('easing') or 'ease-out').replace('-', '_')}
        if edge['easing'] == 'ease':
            edge['easing'] = 'ease_in_out'
        if kind.startswith('SLIDE_'):
            direction = {'UP': 'bottom', 'DOWN': 'top', 'LEFT': 'right', 'RIGHT': 'left'}[kind[6:]]
            item['transitions'] = normalize_transitions({'in': {**edge, 'effects': [{'type': 'slide', 'direction': direction}]}})
        elif kind in ('FADE', 'POP'):
            fade = {'type': 'blur_fade', 'blur': 0}
            entry = [fade, {'type': 'zoom', 'scale': .82}] if kind == 'POP' else [fade]
            item['transitions'] = normalize_transitions({
                'in': {**edge, 'effects': entry}, 'out': {**edge, 'effects': [fade]},
            })
    item['animation'] = {'type': 'NONE', 'delay': animation.get('delay', 0)}


def new_text(item, sequence):
    item['graphic_version'] = VERSION
    item['position'] = {'x': .5, 'y': .82, 'box_width': round(.65 * sequence['width'] * 1080 / min(sequence['width'], sequence['height']))}
    item['style'] = {'font_size': 64, 'font_face': 'montserrat-700'}
    item['animation'] = {'type': 'NONE'}
    item['transitions'] = {}


def move_span(item, start, end):
    old_length = item['end_ms'] - item['start_ms']
    item['start_ms'], item['end_ms'] = start, end
    span = end - start
    if 'keyframes' in item and span < old_length:
        points = item['keyframes']
        boundary = sample_pose(item, span)
        item['keyframes'] = [point for point in points if point['time_ms'] <= span]
        if any(point['time_ms'] > span for point in points):
            if not item['keyframes'] or item['keyframes'][-1]['time_ms'] < span:
                item['keyframes'].append({'time_ms': span, **{key: boundary[key] for key in POSE}})


def remap_span(item, old_start, start, factor):
    item['start_ms'] = start + round((item['start_ms'] - old_start) * factor)
    item['end_ms'] = max(item['start_ms'] + 1, start + round((item['end_ms'] - old_start) * factor))
    for point in item.get('keyframes', []):
        point['time_ms'] = round(point['time_ms'] * factor)
    for edge in (item.get('transitions') or {}).values():
        edge['duration_ms'] = max(1, round(edge['duration_ms'] * factor))
    if factor != 1 and item.get('animation', {}).get('delay'):
        item['animation']['delay'] *= factor


def _mapped_pose(position, pose, origin, sequence, inverse=False):
    width, height = sequence['width'], sequence['height']
    angle = math.radians(pose['rotation'])
    x, y = position.get('x', .5), position.get('y', .5)
    scale = pose['scale']
    if inverse:
        dx, dy = (x - pose['x']) * width / scale, (y - pose['y']) * height / scale
        x = origin['x'] + (math.cos(angle) * dx + math.sin(angle) * dy) / width
        y = origin['y'] + (-math.sin(angle) * dx + math.cos(angle) * dy) / height
    else:
        dx, dy = (x - origin['x']) * width * scale, (y - origin['y']) * height * scale
        x = pose['x'] + (math.cos(angle) * dx - math.sin(angle) * dy) / width
        y = pose['y'] + (math.sin(angle) * dx + math.cos(angle) * dy) / height
    direction = -1 if inverse else 1
    return {**position, 'x': x, 'y': y, 'scale': position.get('scale', 1) * scale ** direction,
            'rotation': position.get('rotation', 0) + pose['rotation'] * direction}


def reparent(item, group, sequence, *, inverse=False):
    group_pose = {**POSE, **group['position']}
    original = {**POSE, **item['position']}
    points = item.get('keyframes', [])
    group_points = group.get('keyframes', [])
    if group_points and not inverse:
        offset = item['start_ms'] - group['start_ms']
        duration = item['end_ms'] - item['start_ms']
        boundaries = {0, duration, *(point['time_ms'] for point in points)}
        boundaries.update(point['time_ms'] - offset for point in group_points
                          if 0 <= point['time_ms'] - offset <= duration)
        # Parent rotation and scale can curve a child's path between two
        # timestamps. Sample that composition while retaining authored points.
        times = sorted(boundaries)
        extra = 64 - len(times)
        if extra > 0 and duration > 0:
            times = sorted(boundaries | {round(duration * n / (extra + 1)) for n in range(1, extra + 1)})
        elif len(times) > 64:
            times = [times[round(n * (len(times) - 1) / 63)] for n in range(64)]

        def baked(at):
            parent = sample_pose(group, max(0, at + offset))
            child = sample_pose(item, at)
            mapped = _mapped_pose(child, parent, group['origin'], sequence)
            mapped['opacity'] *= parent['opacity']
            return {key: mapped[key] for key in POSE}

        rebased = [baked(at) for at in times]
        item['position'] = {**original, **rebased[0]}
        item['keyframes'] = [{'time_ms': at, **pose} for at, pose in zip(times, rebased)]
    else:
        item['position'] = _mapped_pose(original, group_pose, group['origin'], sequence, inverse)
        for index, point in enumerate(points):
            points[index] = _mapped_pose({**original, **point}, group_pose, group['origin'], sequence, inverse)
        if not inverse and group_pose['opacity'] != 1:
            for pose in [item['position'], *points]:
                pose['opacity'] *= group_pose['opacity']
    item['parent_id'] = group['id'] if inverse else group.get('parent_id')


def group_layers(overlays, ids, name, sequence):
    layers = [item for item in overlays if item['id'] in ids]
    if len(layers) < 2 or len(layers) != len(set(ids)) or any(
        item['type'] != 'TEXT' or item.get('parent_id') or item.get('locked')
        or item.get('source') not in ('MANUAL', 'USER') for item in layers
    ):
        raise ValueError('Selecione pelo menos dois textos livres desbloqueados.')
    from .text_raster import raster_key, text_png

    left, top, right, bottom = math.inf, math.inf, -math.inf, -math.inf
    design_unit = min(sequence['width'], sequence['height'])
    units = design_unit / 1080
    for item in layers:
        upgrade(item, sequence)
        p = {**POSE, **item['position']}
        angle = math.radians(p['rotation'])
        with Image.open(io.BytesIO(text_png(raster_key(item), design_unit))) as sprite:
            w, h = sprite.size
        dx = (w * abs(math.cos(angle)) + h * abs(math.sin(angle))) * p['scale'] / sequence['width'] / 2
        dy = (h * abs(math.cos(angle)) + w * abs(math.sin(angle))) * p['scale'] / sequence['height'] / 2
        left, top, right, bottom = min(left, p['x'] - dx), min(top, p['y'] - dy), max(right, p['x'] + dx), max(bottom, p['y'] + dy)
    origin = {'x': (left + right) / 2, 'y': (top + bottom) / 2}
    group = {
        'id': f'group-{uuid.uuid4()}', 'type': GROUP, 'graphic_version': VERSION, 'source': 'MANUAL',
        'purpose': str(name or 'Grupo de textos').strip()[:80],
        'start_ms': min(item['start_ms'] for item in layers),
        'end_ms': max(item['end_ms'] for item in layers),
        'position': {**origin, 'box_width': (right - left) * sequence['width'] / units,
                     'box_height': (bottom - top) * sequence['height'] / units},
        'origin': origin, 'style': {}, 'transitions': {},
        'allowed_overrides': ['position', 'style', 'timing', 'animation'],
    }
    for item in layers:
        item['parent_id'] = group['id']
    overlays.insert(overlays.index(layers[-1]) + 1, group)
    return group


def clone_items(items):
    copies = deepcopy(items)
    ids = {item['id']: f"graphic-{uuid.uuid4()}" for item in copies}
    for item in copies:
        item['id'] = ids[item['id']]
        item['parent_id'] = ids.get(item.get('parent_id'))
        item['source'] = 'MANUAL'
        item['locked'] = False
    return copies


def paste_text_items(source_overlays, ids, sequence, start_ms):
    """Copy selected texts and complete groups from an immutable revision."""
    if not isinstance(ids, list) or not ids or not all(isinstance(value, str) for value in ids):
        raise ValueError('Seleção de textos inválida.')
    selected = set(ids)
    by_id = {item['id']: item for item in source_overlays}
    if any(by_id.get(key, {}).get('type') not in ('TEXT', GROUP) for key in selected):
        raise ValueError('Os textos copiados não estão disponíveis.')
    included = selected | {child['id'] for key in selected for child in descendants(source_overlays, by_id[key])}
    items = deepcopy([item for item in source_overlays if item['id'] in included])
    start = int(start_ms)
    first = min(item['start_ms'] for item in items)
    span = max(item['end_ms'] for item in items) - first
    if start < 0 or start + span > sequence['duration_ms']:
        raise ValueError('Mova o cursor para uma posição onde todos os textos caibam na timeline.')
    for item in items:
        while item.get('parent_id') and item['parent_id'] not in included:
            reparent(item, by_id[item['parent_id']], sequence)
    copies = clone_items(items)
    for item in copies:
        remap_span(item, first, start, 1)
        item.pop('preview_asset_id', None)
    return copies


def adapt_items(items, source, destination, playhead):
    result = clone_items(items)
    original_start = min(item['start_ms'] for item in result)
    uniform = min(destination['width'] / source['width'], destination['height'] / source['height'])
    design_scale = uniform * min(source['width'], source['height']) / min(destination['width'], destination['height'])
    factors = {axis: source[side] * uniform / destination[side]
               for axis, side in (('x', 'width'), ('y', 'height'))}
    for item in result:
        remap_span(item, original_start, playhead, 1)
        poses = [item['position'], *item.get('keyframes', [])]
        for pose in [*poses, item.get('origin', {})]:
            for axis in factors.keys() & pose.keys():
                pose[axis] = .5 + (pose[axis] - .5) * factors[axis]
        if item['type'] == GROUP:
            for side in ('box_width', 'box_height'):
                item['position'][side] *= design_scale
        else:
            item['position']['scale'] = item['position'].get('scale', 1) * design_scale
            for point in item.get('keyframes', []):
                if 'scale' in point:
                    point['scale'] *= design_scale
    return result


def _span(payload, item, duration):
    start = round(number(payload.get('start_ms', item['start_ms']), 0, max(0, duration - 1)))
    end = round(number(payload.get('end_ms', item['end_ms']), start + 1, max(start + 1, duration)))
    return start, end


def validate_style_change(item, patch):
    if not isinstance(patch, dict):
        raise ValueError('Estilo de texto inválido.')
    return clean_style(patch, active_font=patch.get('font_face') != item.get('style', {}).get('font_face'))


def edit_graphics(overlays, item, overlay_id, payload, sequence, member, *, create=False, delete=False):
    duration = sequence['duration_ms']
    action = payload.get('graphic_action')
    if action == 'group':
        ids = payload.get('ids')
        if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
            raise ValueError('Seleção de textos inválida.')
        return group_layers(overlays, ids, payload.get('name'), sequence), 'GROUP_TEXT'
    if action in ('insert_preset', 'apply_style'):
        from ..models.external_media import GraphicPreset

        preset = GraphicPreset.objects.filter(owner=member, pk=payload.get('preset_id')).first()
        if preset is None:
            raise ValueError('Preset não encontrado.')
        if action == 'insert_preset' and preset.kind == GraphicPreset.Kind.COMPOSITION:
            if duration <= 0:
                raise ValueError('Adicione um vídeo antes de inserir a composição.')
            start = round(number(payload.get('start_ms', 0), 0, max(0, duration - 1)))
            copies = adapt_items(preset.snapshot['items'], preset.snapshot['sequence'], sequence, start)
            overlays.extend(copies)
            return roots(copies)[0], 'INSERT_GRAPHIC_PRESET'
        if action == 'apply_style' and preset.kind == GraphicPreset.Kind.STYLE and item and item['type'] == 'TEXT':
            if item.get('locked') or item.get('source') not in ('MANUAL', 'USER'):
                raise ValueError('Selecione um texto livre desbloqueado.')
            upgrade(item, sequence)
            item['style'] = deepcopy(preset.snapshot['style'])
            return item, 'APPLY_GRAPHIC_STYLE'
        raise ValueError('O preset não pode ser aplicado a esta seleção.')
    if create:
        if duration <= 0:
            raise ValueError('Adicione um vídeo antes de inserir texto.')
        item = {
            'id': overlay_id, 'type': 'TEXT', 'source': 'MANUAL', 'content': {},
            'start_ms': 0, 'end_ms': min(5000, duration),
            'allowed_overrides': ['content', 'style', 'position', 'timing', 'animation'],
        }
        new_text(item, sequence)
        overlays.append(item)
    if item is None or item['type'] not in ('TEXT', GROUP) or item.get('source') not in ('MANUAL', 'USER'):
        raise ValueError('Texto livre não encontrado.')
    upgrade(item, sequence)
    nested = descendants(overlays, item)
    parent = next((group for group in overlays if group['id'] == item.get('parent_id')), None)
    if parent and parent.get('locked') or item.get('locked') and set(payload) - {'locked', 'duplicate', '_editor_created_id'}:
        raise ValueError('Desbloqueie o elemento antes de editá-lo.')
    if delete:
        if item.get('locked') or parent and parent.get('locked'):
            raise ValueError('Desbloqueie o elemento antes de removê-lo.')
        for layer in [item, *nested]:
            overlays.remove(layer)
        if parent and not descendants(overlays, parent):
            overlays.remove(parent)
        return item, 'DELETE_GRAPHIC'
    if payload.get('duplicate'):
        copies = clone_items([item, *nested])
        if payload.get('_editor_created_id') and not nested:
            copies[0]['id'] = payload['_editor_created_id']
        delta = item['end_ms'] - item['start_ms']
        if item['end_ms'] + delta <= (parent['end_ms'] if parent else duration):
            for layer in copies:
                remap_span(layer, 0, delta, 1)
        copies[0]['parent_id'] = item.get('parent_id')
        overlays.extend(copies)
        return copies[0], 'DUPLICATE_GRAPHIC'
    if action == 'ungroup' and item['type'] == GROUP:
        for layer in nested:
            overlays.remove(layer)
            reparent(layer, item, sequence)
            if item.get('hidden'):
                layer['hidden'] = True
        index = overlays.index(item)
        overlays[index:index + 1] = nested
        return nested[0] if nested else item, 'UNGROUP_TEXT'
    if action == 'add_text' and item['type'] == GROUP:
        layer = {
            'id': f'graphic-{uuid.uuid4()}', 'type': 'TEXT', 'source': 'MANUAL',
            'start_ms': item['start_ms'], 'end_ms': item['end_ms'], 'content': {'text': 'Novo texto'},
            'allowed_overrides': ['content', 'style', 'position', 'timing', 'animation'],
            'parent_id': item['id'],
        }
        new_text(layer, sequence)
        layer['position'].update(item['origin'])
        overlays.append(layer)
        return layer, 'ADD_TEXT_TO_GROUP'
    if action == 'attach' and item['type'] == GROUP:
        child = next((layer for layer in overlays if layer['id'] == payload.get('child_id')), None)
        if not child or child['type'] != 'TEXT' or child.get('parent_id') or child.get('locked') or child.get('source') not in ('MANUAL', 'USER'):
            raise ValueError('Selecione um texto livre fora do grupo.')
        upgrade(child, sequence)
        reparent(child, item, sequence, inverse=True)
        if child['start_ms'] < item['start_ms']:
            shift = item['start_ms'] - child['start_ms']
            for point in item.get('keyframes', []):
                point['time_ms'] += shift
            item['start_ms'] = child['start_ms']
        item['end_ms'] = max(item['end_ms'], child['end_ms'])
        return child, 'ADD_TEXT_TO_GROUP'
    if action == 'detach' and parent:
        reparent(item, parent, sequence)
        if not descendants(overlays, parent):
            overlays.remove(parent)
        return item, 'REMOVE_TEXT_FROM_GROUP'
    if action == 'reorder':
        target = next((layer for layer in overlays if layer.get('id') == payload.get('target_id')), None)
        placement = payload.get('placement')
        if (not target or target is item or target.get('parent_id') != item.get('parent_id')
                or placement not in ('before', 'after')):
            raise ValueError('Destino de camada inválido.')
        overlays.remove(item)
        overlays.insert(overlays.index(target) + (placement == 'after'), item)
        return item, 'ORDER_GRAPHIC'
    if action in ('front', 'back'):
        overlays.remove(item)
        siblings = [layer for layer in overlays if layer.get('parent_id') == item.get('parent_id')]
        index = overlays.index(siblings[-1]) + 1 if siblings and action == 'front' else (
            overlays.index(siblings[0]) if siblings else len(overlays)
        )
        overlays.insert(index, item)
        return item, 'ORDER_GRAPHIC'
    if action not in (None, 'upgrade'):
        raise ValueError('Ação de composição inválida.')
    if 'split_at_ms' in payload:
        if item['type'] == GROUP:
            raise ValueError('Expanda o grupo para cortar uma camada de texto.')
        point = round(number(payload['split_at_ms'], 0, duration))
        start, end = item['start_ms'], item['end_ms']
        if min(point - start, end - point) < 1000 // sequence.get('fps', 30):
            raise ValueError('O corte precisa deixar pelo menos um quadro em cada lado.')
        sample = sample_pose(item, point - start)
        boundary = {'time_ms': point - start, **{key: sample[key] for key in POSE}}
        right = clone_items([item])[0]
        if payload.get('_editor_created_id'):
            right['id'] = payload['_editor_created_id']
        right['parent_id'] = item.get('parent_id')
        right['start_ms'] = point
        right['position'].update({key: sample[key] for key in POSE})
        right['keyframes'] = [{**point_data, 'time_ms': point_data['time_ms'] - (point - start)}
                              for point_data in item.get('keyframes', []) if point_data['time_ms'] > point - start]
        item['keyframes'] = [point_data for point_data in item.get('keyframes', [])
                             if point_data['time_ms'] < point - start] + [boundary]
        item['end_ms'] = point
        item.get('transitions', {}).pop('out', None)
        right.get('transitions', {}).pop('in', None)
        right['animation'] = {'type': 'NONE'}
        overlays.insert(overlays.index(item) + 1, right)
        return right, 'SPLIT_GRAPHIC'
    if 'start_ms' in payload or 'end_ms' in payload:
        start, end = _span(payload, item, duration)
        if parent:
            new_parent_start = min(start, parent['start_ms'])
            offset = parent['start_ms'] - new_parent_start
            for point in parent.get('keyframes', []):
                point['time_ms'] += offset
            parent['start_ms'] = new_parent_start
            parent['end_ms'] = max(parent['end_ms'], end)
        if nested:
            old_start = item['start_ms']
            factor = (end - start) / max(1, item['end_ms'] - old_start)
            for layer in [item, *nested]:
                remap_span(layer, old_start, start, factor)
        else:
            move_span(item, start, end)
    if 'position' in payload:
        position = payload['position']
        if not isinstance(position, dict):
            raise ValueError('Transformação inválida.')
        for key in TRANSFORMS.keys() & position.keys():
            if key == 'box_height' and position[key] is None and item['type'] == 'TEXT':
                item['position'].pop(key, None)
            elif key in POSE or item['type'] == 'TEXT':
                item['position'][key] = number(position[key], *TRANSFORMS[key])
    if 'content' in payload and item['type'] == 'TEXT':
        content = payload['content']
        if not isinstance(content, dict):
            raise ValueError('Conteúdo de texto inválido.')
        item['content'].update({key: str(value)[:2048] for key, value in content.items()})
    if 'style' in payload and item['type'] == 'TEXT':
        item['style'].update(validate_style_change(item, payload['style']))
    if 'keyframes' in payload:
        item['keyframes'] = keyframes(payload['keyframes'], item['end_ms'] - item['start_ms'])
    if 'transitions' in payload:
        item['transitions'] = normalize_transitions(payload['transitions'])
    if 'purpose' in payload:
        item['purpose'] = str(payload['purpose']).strip()[:80]
    for key in ('hidden', 'locked'):
        if key in payload:
            if type(payload[key]) is not bool:
                raise ValueError('Estado de camada inválido.')
            item[key] = payload[key]
    return item, 'CREATE_GRAPHIC' if create else 'UPDATE_GRAPHIC'
