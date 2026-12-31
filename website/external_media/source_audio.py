"""Original audio clips on the InternalTimeline's edited and source clocks."""
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from struct import unpack_from
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist

from .audio_effects import clip_speed, is_processed
from .canonical import SourceManifestBuilder
from .exceptions import ExternalMediaError
from .s3_upload import S3DirectUpload
from ..models.external_media import ProjectBlockMedia, ProjectSourceProxy


MIN_CLIP_MS = 33


# Preview MP4s place their metadata near the beginning with +faststart.
_PREVIEW_HEADER_LIMIT = 4 * 1024 * 1024


def _mp4_boxes(data):
    offset = 0
    while offset + 8 <= len(data):
        size, kind = unpack_from('>I4s', data, offset)
        header = 8
        if size == 1:
            if offset + 16 > len(data):
                break
            size = unpack_from('>Q', data, offset + 8)[0]
            header = 16
        if size < header or offset + size > len(data):
            break
        yield kind, data[offset + header:offset + size]
        offset += size


def _preview_header_has_audio(preview):
    try:
        if settings.USE_S3:
            source = S3DirectUpload(preview.storage)
            result = source.client.get_object(
                **source.target(preview.name), Range=f'bytes=0-{_PREVIEW_HEADER_LIMIT - 1}',
            )
            with result['Body'] as stream:
                data = stream.read(_PREVIEW_HEADER_LIMIT)
        else:
            with preview.open('rb') as stream:
                data = stream.read(_PREVIEW_HEADER_LIMIT)
    except (BotoCoreError, ClientError, OSError, ValueError):
        return None
    for kind, movie in _mp4_boxes(memoryview(data)):
        if kind != b'moov':
            continue
        handlers = [
            handler[8:12].tobytes()
            for track_kind, track in _mp4_boxes(movie) if track_kind == b'trak'
            for media_kind, media in _mp4_boxes(track) if media_kind == b'mdia'
            for handler_kind, handler in _mp4_boxes(media) if handler_kind == b'hdlr' and len(handler) >= 12
        ]
        if b'soun' in handlers:
            return True
        if b'vide' in handlers:
            return False
    return None


def detect_source_audio(project, manifest, timeline, storage, assembly):
    """Cache stream detection per original. A failed probe remains unknown."""
    assets = {str(asset['id']): asset for asset in timeline.get('assets', [])}
    proxies = {proxy.source_id: proxy for proxy in project.source_proxies.filter(
        status=ProjectSourceProxy.Status.READY,
    ) if proxy.proxy_file}
    for source in manifest.get('sources', []):
        asset = assets.get(str(source['id']))
        if not asset:
            continue
        metadata = source.setdefault('metadata', {})
        has_audio = metadata.get('has_audio')
        if has_audio is None:
            identity = source.get('storage_name') or ''
            if not identity:
                continue
            key = 'editor-source-audio:' + sha256(identity.encode()).hexdigest()
            has_audio = cache.get(key)
            if has_audio is None:
                try:
                    field = SourceManifestBuilder.resolve_field(project, source)
                    has_audio = assembly._has_audio(storage.ffmpeg_input(field))
                except (ExternalMediaError, ObjectDoesNotExist, OSError, ValueError):
                    source_id = str(source.get('proxy_source_id') or source['id'])
                    proxy = proxies.get(source_id)
                    if not proxy and '-trecho-' in source_id:
                        proxy = proxies.get(source_id.rsplit('-trecho-', 1)[0])
                    preview = proxy.proxy_file if proxy else None
                    if not preview and source.get('kind') in {'upload', 'custom_upload', 'project_upload'}:
                        media = project.block_media.filter(
                            pk=source.get('source_reference'), preview_status=ProjectBlockMedia.PreviewStatus.READY,
                        ).first()
                        preview = media.preview_file if media else None
                    if not preview:
                        continue
                    try:
                        has_audio = assembly._has_audio(storage.ffmpeg_input(preview))
                    except (ExternalMediaError, OSError, ValueError):
                        has_audio = _preview_header_has_audio(preview)
                        if has_audio is None:
                            continue
                cache.set(key, has_audio, timeout=86400)
            metadata['has_audio'] = has_audio
        asset['has_audio'] = has_audio


def video_key(clip):
    # Numbered clip IDs change after a ripple edit or reorder.
    return f"{clip['asset_id']}:{clip['master_in_ms']}:{clip['master_out_ms']}"


def original_audio(clip, group):
    return {
        'id': f'original:{video_key(clip)}',
        'origin': 'embedded',
        'asset_id': clip['asset_id'],
        'start_ms': clip['timeline_in_ms'],
        'end_ms': clip['timeline_out_ms'],
        'source_in_ms': clip['source_in_ms'],
        'link_group_id': group,
        'volume': 1.0,
        'muted': False,
        'fade_in_ms': 0,
        'fade_out_ms': 0,
    }


def _limit_fades(audio):
    length = audio['end_ms'] - audio['start_ms']
    for field in ('fade_in_ms', 'fade_out_ms'):
        audio[field] = min(audio[field], length)
    return audio


def _follow_video(audio, old, children):
    """Move with the video and split at shared timeline positions.

    At an outer trim, apply the same edge delta within the audio's bounds.
    A blade outside the audio leaves it on the side that contains it.
    """
    for index, child in enumerate(children):
        left = child['master_in_ms'] - old['master_in_ms']
        right = old['master_out_ms'] - child['master_out_ms']
        old_start, old_end = audio['start_ms'], audio['end_ms']
        start, end = old_start, old_end
        minimum = min(MIN_CLIP_MS, old_end - old_start)
        child_start = old['timeline_in_ms'] + left
        child_end = old['timeline_out_ms'] - right
        if index:
            start = max(start, child_start)
        else:
            start = min(start + left, end - minimum)
        if index < len(children) - 1:
            end = min(end, child_end)
        else:
            end = max(end - right, start + minimum)
        if end - start < minimum:
            continue
        delta = child['timeline_in_ms'] - child_start
        # Ripple movement cannot place the audio before the start of the project.
        delta = max(-start, delta)
        group = audio['link_group_id'] if len(children) == 1 else f'link:{video_key(child)}'
        child['link_group_id'] = group
        yield _limit_fades({
            **audio,
            'id': audio['id'] if not index else f'{audio["id"]}:part:{child["master_in_ms"]}',
            'start_ms': start + delta,
            'end_ms': end + delta,
            'source_in_ms': audio['source_in_ms'] + start - old_start,
            'link_group_id': group,
        })


def compose_source_audio(timeline, previous=None, *, audio_override=None, video_links=None):
    """Carry authored audio forward through the existing video composition."""
    previous = previous or {}
    assets = {asset['id']: asset for asset in timeline.get('assets', [])}
    clips = timeline.get('clips', [])
    for clip in clips:
        if 'master_in_ms' in clip and 'master_out_ms' in clip:
            clip['editor_key'] = video_key(clip)
    old_by_asset = defaultdict(list)
    for old in previous.get('clips', []):
        if 'editor_key' in old:
            old_by_asset[old['asset_id']].append(old)
    old_clips = {old['editor_key']: old for items in old_by_asset.values() for old in items}
    old_starts = {}
    for asset_id, items in old_by_asset.items():
        items.sort(key=lambda clip: clip['master_in_ms'])
        old_starts[asset_id] = [clip['master_in_ms'] for clip in items]
    children_by_key = defaultdict(list)
    previous_audio = previous.get('source_audio_clips', [])
    old_links = video_links if video_links is not None else {
        old['editor_key']: old.get('link_group_id')
        for items in old_by_asset.values() for old in items
    }
    audio = deepcopy(previous_audio if audio_override is None else audio_override)
    linked = {item['link_group_id']: item for item in audio if item.get('link_group_id')}
    result = [item for item in audio if not item.get('link_group_id')]
    for clip in clips:
        if 'editor_key' not in clip:
            continue
        # A source may have had unknown stream metadata when its previous
        # revision was created. Only inherit edits for previously managed assets.
        asset_id = clip['asset_id']
        position = bisect_right(old_starts.get(asset_id, ()), clip['master_in_ms']) - 1
        old = old_by_asset[asset_id][position] if position >= 0 else None
        if old and old.get('source_audio_managed') and clip['master_in_ms'] < old['master_out_ms']:
            clip['source_audio_managed'] = True
            children_by_key[old['editor_key']].append(clip)
        elif assets.get(clip['asset_id'], {}).get('has_audio') is not None:
            clip['source_audio_managed'] = True
            if assets[clip['asset_id']]['has_audio']:
                group = f'link:{clip["editor_key"]}'
                clip['link_group_id'] = group
                result.append(original_audio(clip, group))
    for key, children in children_by_key.items():
        group = old_links.get(key)
        if group in linked:
            result.extend(_follow_video(linked[group], old_clips[key], children))
    timeline['source_audio_clips'] = sorted(result, key=lambda item: (item['start_ms'], item['id']))
    video_duration = max((clip['timeline_out_ms'] for clip in clips), default=0)
    narration_duration = max((clip['end_ms'] for clip in timeline.get('narration_clips', [])), default=0) if not clips else 0
    visual_duration = max((item['end_ms'] for item in timeline.get('brolls', []) if item.get('enabled', True)), default=0) if not clips else 0
    timeline['sequence']['duration_ms'] = max(video_duration, narration_duration, visual_duration, *(item['end_ms'] for item in result))
    timeline['source_audio_requires_mix'] = needs_source_audio_mix(timeline)
    return timeline


def needs_source_audio_mix(timeline):
    """The assembled audio can be reused only for an identical composition."""
    clips = timeline.get('clips', [])
    paths_with_audio = {asset['id'] for asset in timeline.get('assets', []) if asset.get('has_audio')}
    expected = sorted(
        (clip['asset_id'], clip['timeline_in_ms'], clip['timeline_out_ms'], clip['source_in_ms'])
        for clip in clips
        if clip.get('source_audio_managed') and clip['asset_id'] in paths_with_audio
    )
    actual = sorted(
        (clip['asset_id'], clip['start_ms'], clip['end_ms'], clip['source_in_ms'])
        for clip in timeline.get('source_audio_clips', [])
    )
    return expected != actual or any(
        clip.get('enabled') is False or clip['muted'] or clip['volume'] != 1 or clip['fade_in_ms'] or clip['fade_out_ms']
        or is_processed(clip.get('audio_effects'))
        for clip in timeline.get('source_audio_clips', [])
    )


def validate_video_reorder(timeline, ordered_clips):
    """Reject a ripple that would place linked pre-roll before the project."""
    linked = {clip['link_group_id']: clip['start_ms'] for clip in timeline.get('source_audio_clips', [])
              if clip.get('link_group_id')}
    start = 0
    for video in ordered_clips:
        audio_start = linked.get(video.get('link_group_id'))
        if audio_start is not None and audio_start + start - video['timeline_in_ms'] < 0:
            raise ValueError('O movimento colocaria o início do áudio vinculado antes da timeline.')
        start += video['timeline_out_ms'] - video['timeline_in_ms']


def edit_source_audio(timeline, payload, *, operation_id=None):
    """Validate audio edits and return the updated clips and video pairings."""
    audio = deepcopy(timeline.get('source_audio_clips', []))
    videos = {clip.get('editor_key'): clip for clip in timeline['clips']}
    links = {key: clip.get('link_group_id') for key, clip in videos.items()}
    action = payload.get('action')
    item = next((clip for clip in audio if clip['id'] == payload.get('audio_id')), None)
    if not item:
        raise ValueError('Selecione um clipe de áudio original desta revisão.')
    group = item.get('link_group_id')
    if action == 'link':
        if clip_speed(item) != 1:
            raise ValueError('Restaure a velocidade para 1× antes de vincular ao vídeo.')
        key = payload.get('video_key')
        if key not in videos or not videos[key].get('source_audio_managed') or group or links[key]:
            raise ValueError('Selecione um vídeo e um clipe de áudio sem vínculo.')
        links[key] = item['link_group_id'] = f'link:{(operation_id or uuid4()).hex}'
    elif action == 'unlink':
        if not group or group not in links.values():
            raise ValueError('O áudio selecionado não está vinculado.')
        key = next(key for key in links if links[key] == group)
        links[key] = item['link_group_id'] = None
    elif action == 'properties':
        if 'volume' in payload:
            volume = float(payload['volume'])
            if not 0 <= volume <= 1:
                raise ValueError('O volume deve estar entre 0 e 100%.')
            item['volume'] = volume
        if 'muted' in payload:
            if not isinstance(payload['muted'], bool):
                raise ValueError('Estado de áudio inválido.')
            item['muted'] = payload['muted']
        for field in ('fade_in_ms', 'fade_out_ms'):
            if field in payload:
                item[field] = max(0, int(payload[field]))
        _limit_fades(item)
    else:
        if group and action != 'split':
            raise ValueError('O ajuste de tempo de um áudio vinculado é feito com seu vídeo.')
        start, end = item['start_ms'], item['end_ms']
        if action == 'delete':
            audio.remove(item)
        elif action == 'move':
            new_start = int(payload['start_ms'])
            if not 0 <= new_start <= max(0, timeline['sequence']['duration_ms'] - (end - start)):
                raise ValueError('Escolha uma posição dentro da timeline.')
            item.update(start_ms=new_start, end_ms=new_start + end - start)
        elif action == 'trim':
            left, right = int(payload['start_ms']), int(payload['end_ms'])
            if not start <= left < right <= end or right - left < MIN_CLIP_MS:
                raise ValueError('Mantenha ao menos um quadro de áudio dentro do clipe.')
            item.update(start_ms=left, end_ms=right, source_in_ms=item['source_in_ms'] + round((left - start) * clip_speed(item)))
            _limit_fades(item)
        elif action == 'split':
            point = int(payload['at_ms'])
            if not start + MIN_CLIP_MS <= point <= end - MIN_CLIP_MS:
                raise ValueError('Mantenha ao menos um quadro de áudio em cada lado.')
            paired_video = next((clip for key, clip in videos.items() if group and links[key] == group), None)
            keep_right = paired_video and point <= paired_video['timeline_in_ms']
            audio.append(_limit_fades({
                **item, 'id': f'original:{(operation_id or uuid4()).hex}', 'start_ms': point,
                'link_group_id': group if keep_right else None,
                'source_in_ms': item['source_in_ms'] + round((point - start) * clip_speed(item)), 'fade_in_ms': 0,
            }))
            item.update(end_ms=point, fade_out_ms=0, link_group_id=None if keep_right else group)
            _limit_fades(item)
        else:
            raise ValueError('Ação de áudio inválida.')
    return audio, links
