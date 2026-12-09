"""Restore the original foreground over all visual elements in the rear group."""
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
import math

from django.conf import settings

from .auto_reframe import AutoReframePlan
from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .media_input import media_input_factory
from .segmentation import SegmentationError, applied_masks, identity_for

MISSING_MASK = 'Há um Recorte Inteligente sem máscara compatível. Gere a cobertura ou desative o efeito.'


def active_cutouts(timeline):
    return any(item['enabled'] for item in timeline.get('person_cutouts', []))


def split_depth(timeline, kind, items):
    depth = timeline.get('person_depth') or {}
    behind, front = [], []
    for item in items:
        root_id = (item.get('parent_id') or item['id']) if kind == 'overlay' else item['id']
        group = behind if depth.get(f'{kind}:{root_id}') == 'behind' else front
        group.append(item)
    return behind, front


def ready_masks(project, revision, *, verify_storage=False):
    timeline = revision.timeline
    if not active_cutouts(timeline):
        return {}
    lookup = defaultdict(list)
    visible = defaultdict(list)
    for clip in timeline.get('clips', []):
        visible[clip['asset_id']].append((clip['source_in_ms'], clip['source_out_ms']))

    def present(source_id, start, end):
        return any(left < end and right > start for left, right in visible[source_id])

    expected = {item['request_id'] for item in timeline['person_cutouts'] if item['enabled']
                and present(item['source_id'], item['start_ms'], item['end_ms'])}
    resolved = set()
    identities = {}
    checked_files = set()
    for request, start, end, mask in applied_masks(project, timeline):
        if not present(request.source_id, start, end):
            continue
        if mask is None:
            raise SegmentationError(MISSING_MASK)
        if verify_storage:
            if (request.source_id, mask.source_key) not in identities:
                identities[(request.source_id, mask.source_key)] = identity_for(project, revision, request.source_id, mask.recipe)[2]
            if identities[(request.source_id, mask.source_key)] != request.source_key:
                raise SegmentationError(MISSING_MASK)
            if mask.pk not in checked_files:
                if not mask.file.storage.exists(mask.file.name):
                    raise SegmentationError(MISSING_MASK)
                checked_files.add(mask.pk)
        resolved.add(request.pk)
        lookup[request.source_id].append((start, end, mask))
    if expected - resolved:
        raise SegmentationError(MISSING_MASK)
    return lookup


def unoccluded(start, end, camera_segments):
    cursor = start
    for camera in sorted(camera_segments, key=lambda item: item['start_ms']):
        left, right = camera['start_ms'], camera['end_ms']
        if right <= cursor or left >= end:
            continue
        if left > cursor:
            yield cursor, left
        cursor = max(cursor, right)
    if cursor < end:
        yield cursor, end


def placements(timeline, masks, source_intervals=(), fallback_reframes=()):
    """Return source/timeline intersections, with the assembly framing for each cut."""
    framed = []
    clock = 0
    for interval in source_intervals:
        duration = interval['end_ms'] - interval['start_ms']
        index = interval['source_index']
        fallback = fallback_reframes[index] if index < len(fallback_reframes) else None
        framed.append((clock, clock + duration, interval, fallback))
        clock += duration
    for clip in timeline.get('clips', []):
        clip_start, clip_end = clip['timeline_in_ms'], clip['timeline_out_ms']
        source_start, source_end = clip['source_in_ms'], clip['source_out_ms']
        rate = Fraction(source_end - source_start, clip_end - clip_start)
        source_masks = masks.get(clip['asset_id'], [])
        frames = [(start, end, settings, fallback) for start, end, settings, fallback in framed
                  if start < clip_end and end > clip_start] if source_masks else []
        if not frames:
            frames = [(clip_start, clip_end, {}, None)]
        for start, end, asset in source_masks:
            left, right = max(start, source_start), min(end, source_end)
            if right <= left:
                continue
            base_start = clip_start + (left - source_start) / rate
            base_end = clip_start + (right - source_start) / rate
            for segment_start, segment_end, framing, fallback in frames:
                visible_start, visible_end = max(base_start, segment_start), min(base_end, segment_end)
                for t0, t1 in unoccluded(visible_start, visible_end, timeline.get('camera_segments', [])):
                    s0 = source_start + (t0 - clip_start) * rate
                    transform = framing.get('manual_transform') or next(
                        (effect for effect in clip.get('effects', []) if effect['type'] == 'transform'), None,
                    )
                    auto = None if framing.get('restore_original') or transform else framing.get('auto_reframe_plan') or fallback
                    yield {
                        'start': t0, 'end': t1, 'source_start': s0, 'rate': rate, 'mask': asset,
                        'transform': transform, 'plan': auto, 'contain': clip.get('skip_extra_processing', False),
                    }


def geometry_filters(placement, width, height):
    mask = placement['mask']
    plan_data = placement['plan'] or {}
    if plan_data.get('plan'):
        meta = mask.metadata
        plan = AutoReframePlan.from_dict(plan_data['plan']).scaled(
            meta['width'] / (plan_data.get('analysis_width') or meta['width']),
            meta['height'] / (plan_data.get('analysis_height') or meta['height']),
        )
        return plan.ffmpeg_filters(width, height)
    if placement['contain'] and not placement['transform']:
        return [
            f'scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos',
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black',
        ]
    geometry = mask.metadata['source_geometry']
    display_width, display_height = geometry['display_width'], geometry['display_height']
    factor = max(width / display_width, height / display_height)
    framing_w = math.ceil(display_width * factor / 2) * 2
    framing_h = math.ceil(display_height * factor / 2) * 2
    transform = placement['transform'] or {}
    zoom = max(1, min(2, float(transform.get('scale', 1))))
    x = max(-1, min(1, float(transform.get('x', 0))))
    y = max(-1, min(1, float(transform.get('y', 0))))
    return [
        f'scale={framing_w}:{framing_h}:flags=lanczos',
        f'crop=trunc({width}/{zoom:.5f}/2)*2:trunc({height}/{zoom:.5f}/2)*2:'
        f'(iw-ow)*(1-({x:.5f}))/2:(ih-oh)*(1-({y:.5f}))/2',
        f'scale={width}:{height}:flags=lanczos',
    ]


def restore_foreground(runner, background, original, output, composition, width, height):
    # Snap each slice to the delivery frame grid, preserving half-open bounds.
    slices = [(entry, math.ceil(entry['start']*30/1000), math.ceil(entry['end']*30/1000)) for entry in composition]
    slices = [entry for entry in slices if entry[1] < entry[2]]
    if not slices:
        return background
    if len(slices) > 48:
        raise ExternalMediaError('O Recorte Inteligente ultrapassou o limite de 48 trechos na exportação.')
    command = [settings.FFMPEG_BINARY, '-y', '-filter_complex_threads', '1',
               '-threads', '2', '-i', runner.input_arg(background), '-threads', '2', '-i', runner.input_arg(original)]
    labels = ''.join(f'[person_source_{n}]' for n in range(len(slices)))
    filters = [f'[1:v]split={len(slices)}{labels}']
    previous = '[0:v]'
    for index, (entry, first, end) in enumerate(slices):
        mask = entry['mask']
        asset_start = mask.start_ms / 1000
        start = first / 30
        source_time = float(entry['source_start']) / 1000 + (start - float(entry['start']) / 1000) * float(entry['rate'])
        sample_frame = max(0, math.floor((source_time - asset_start) * 30 + .00001))
        # Use a bounded input seek before opening the mask. Crop in its real
        # source clock, then put both streams on the same composition clock.
        command.extend(['-ss', f'{sample_frame/30:.6f}', '-threads', '1', '-i',
                        runner.input_arg(media_input_factory(mask.file).get_ffmpeg_input())])
        duration = (end - first) / 30
        geometry = geometry_filters(entry, width, height)
        mask_filters = [
            f'setpts=PTS-STARTPTS+{source_time:.9f}/TB', *geometry,
            'scale=in_range=limited:out_range=full', 'format=gray', 'setsar=1',
            f'setpts=(PTS-STARTPTS)/{float(entry["rate"]):.9f}', 'fps=30',
            'tpad=stop_mode=clone:stop_duration=0.04', f'trim=duration={duration:.9f}',
            'settb=1/90000', f'setpts=PTS-STARTPTS+{first}*3000',
        ]
        filters.extend([
            f'[{index+2}:v]{",".join(mask_filters)}[alpha_{index}]',
            f'[person_source_{index}]trim=start_frame={first}:end_frame={end},'
            f'format=yuv420p,settb=1/90000,setpts=PTS-STARTPTS+{first}*3000[person_{index}]',
            f'[person_{index}][alpha_{index}]alphamerge[matte_{index}]',
            f"{previous}[matte_{index}]overlay=eof_action=pass:repeatlast=0:format=auto:"
            f"enable='gte(t,{start:.9f})*lt(t,{end/30:.9f})'[depth_{index}]",
        ])
        previous = f'[depth_{index}]'
    command.extend(FFmpegRunner.filter_graph_args(filters, Path(output).with_suffix('.filters')))
    command.extend(['-map', previous, '-map', '0:a?',
                    '-c:v', 'libx264', '-threads', '2', '-preset', settings.EXTERNAL_MEDIA_INTERMEDIATE_PRESET,
                    '-crf', str(settings.EXTERNAL_MEDIA_INTERMEDIATE_CRF), '-pix_fmt', 'yuv420p',
                    '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
                    '-c:a', 'copy', '-movflags', '+faststart', str(output)])
    runner.run(command)
    return output


def require_masks_for_export(project, revision):
    if revision and active_cutouts(revision.timeline):
        try:
            return ready_masks(project, revision, verify_storage=True)
        except Exception as exc:
            raise ExternalMediaError(MISSING_MASK) from exc
    return {}
