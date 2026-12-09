"""Linear B-roll transforms on the same relative clock as the layer."""

from copy import deepcopy

from .text_composition import keyframes, sample_pose
from .transitions import normalize_transitions

AXES = ('x', 'y', 'scale', 'opacity')


def base_transform(item):
    overlay = item.get('display_mode') == 'OVERLAY'
    return {
        'x': .82 if overlay else .5,
        'y': .78 if overlay else .5,
        'scale': .28 if overlay else 1,
        'opacity': 1,
        **(item.get('transform') or {}),
    }


def sample(item, elapsed):
    current = sample_pose({'position': base_transform(item), 'keyframes': item.get('transform_keyframes', [])}, elapsed)
    return {key: current[key] for key in AXES}


def split(item, right, at):
    points = item.get('transform_keyframes', [])
    if not points:
        return
    boundary = sample(item, at)
    item['transform_keyframes'] = [point for point in points if point['time_ms'] < at] + [{'time_ms': at, **boundary}]
    right['transform'] = {**(right.get('transform') or {}), **boundary}
    right['transform_keyframes'] = [{**point, 'time_ms': point['time_ms'] - at} for point in points if point['time_ms'] > at]


def set_points(item, value):
    points = keyframes(value, item['end_ms'] - item['start_ms'])
    item['transform_keyframes'] = [{key: point[key] for key in ('time_ms', *AXES) if key in point} for point in points]
    if points and 'transitions' not in item:
        sides = {}
        for side, name in [('in', 'entry'), ('out', 'exit')]:
            edge = item.get(name) or {}
            effects = []
            if edge.get('type') in ('FADE', 'SCALE'):
                effects.append({'type': 'blur_fade', 'blur': 0})
            if edge.get('type') == 'SCALE':
                effects.append({'type': 'zoom', 'scale': .82})
            if edge.get('type') == 'SLIDE':
                effects.append({'type': 'slide', 'direction': 'left' if side == 'in' else 'right'})
            if effects:
                sides[side] = {'effects': effects, 'duration_ms': edge.get('duration_ms') or 300, 'easing': 'linear'}
        item['transitions'] = normalize_transitions(sides)


def expression(item, key, clock, segment_start_ms):
    base = base_transform(item)[key]
    frames = item.get('transform_keyframes', [])
    if not frames:
        return str(float(base))
    frames = deepcopy(frames)
    if frames[0]['time_ms'] > 0:
        frames.insert(0, {'time_ms': 0})
    time = f'({clock}+{(segment_start_ms-item["start_ms"]) / 1000:.9f})'
    value = str(float(frames[-1].get(key, base)))
    for left, right in reversed(list(zip(frames, frames[1:]))):
        start, stop = left['time_ms'] / 1000, right['time_ms'] / 1000
        beginning = float(left.get(key, base))
        change = float(right.get(key, base)) - beginning
        section = f'{beginning}+({change})*clip(({time}-{start})/{stop-start},0,1)'
        value = f'if(lt({time},{stop}),{section},{value})'
    return value
