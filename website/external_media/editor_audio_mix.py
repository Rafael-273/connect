"""Revisioned mixer controls and reusable source-clock speech ranges."""

import hashlib
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

from django.conf import settings
from django.core.cache import cache

from .audio_effects import clip_speed
from .audio_mixing import DuckingSettings, ducking_options, group_speech_blocks
from .ffmpeg_runner import FFmpegRunner
from .speech_edit import AudioActivity

BUSES = ('original', 'narration', 'music')
SPEECH_SOURCES = {'original', 'narration', 'both'}


def normalize_mixer(mix):
    if 'buses' in mix:
        buses = mix['buses']
        if not isinstance(buses, dict):
            raise ValueError('Controles de mixagem inválidos.')
        mix['buses'] = {}
        for name in BUSES:
            if name not in buses:
                continue
            bus = buses[name]
            if not isinstance(bus, dict):
                raise ValueError('Controle de volume inválido.')
            volume = float(bus.get('volume', 1))
            if not math.isfinite(volume):
                raise ValueError('Volume inválido.')
            mix['buses'][name] = {'muted': bus.get('muted') is True}
            if 'volume' in bus:
                mix['buses'][name]['volume'] = max(0, min(1, volume))
    if 'speech_source' in mix:
        if mix['speech_source'] not in SPEECH_SOURCES:
            raise ValueError('Fonte de fala inválida.')
        ducking = ducking_options(mix)
        for knob, limit in (('base_duck_db', 24), ('attack_ms', 5000), ('hold_ms', 5000),
                            ('release_ms', 10000), ('speech_gap_hold_ms', 5000)):
            if knob in ducking:
                value = float(ducking[knob])
                if not math.isfinite(value):
                    raise ValueError('Redução em fala inválida.')
                ducking[knob] = max(0, min(limit, value))
        ducking['enabled'] = ducking.get('enabled') is True
        mix['ducking'] = ducking
    if 'speech_analysis' in mix:
        sources = mix['speech_analysis']
        if not isinstance(sources, dict) or len(sources) > 256:
            raise ValueError('Análise de fala inválida.')
        count = 0
        for key, ranges in sources.items():
            if len(key) > 200 or not key.startswith(('original:', 'narration:')) or not isinstance(ranges, list):
                raise ValueError('Análise de fala inválida.')
            count += len(ranges)
            if count > 12000 or any(not isinstance(pair, list) or len(pair) != 2
                                    or any(type(value) is not int for value in pair)
                                    or not 0 <= pair[0] < pair[1] for pair in ranges):
                raise ValueError('Análise de fala inválida.')


def bus_gain(mix, name, default=1):
    bus = (mix.get('buses') or {}).get(name, {})
    return 0 if bus.get('muted') else float(bus.get('volume', default))


def audible_clips(timeline, kind):
    duration = timeline['sequence']['duration_ms']
    if kind == 'narration':
        for clip in timeline.get('narration_clips', []):
            if not clip.get('muted') and clip.get('volume', 1) > 0 and clip['start_ms'] < duration:
                yield str(clip['narration_id']), clip, clip['start_ms'], min(duration, clip['end_ms'])
        return
    assets = {item['id']: item for item in timeline.get('assets', [])}
    for clip in timeline.get('source_audio_clips', []):
        if clip.get('enabled', True) and not clip.get('muted') and clip.get('volume', 1) > 0:
            yield str(clip['asset_id']), clip, clip['start_ms'], min(duration, clip['end_ms'])
    for clip in timeline.get('clips', []):
        if not clip.get('source_audio_managed') and assets.get(clip['asset_id'], {}).get('has_audio') is not False:
            yield str(clip['asset_id']), clip, clip['timeline_in_ms'], min(duration, clip['timeline_out_ms'])


def selected_kinds(source):
    return ('original', 'narration') if source == 'both' else (source,)


def speech_blocks(timeline, mix, settings_):
    spans = []
    analysis = mix.get('speech_analysis') or {}
    for kind in selected_kinds(mix['speech_source']):
        if not bus_gain(mix, kind):
            continue
        for source, clip, start, end in audible_clips(timeline, kind):
            offset = int(clip.get('source_in_ms') or 0)
            rate = clip_speed(clip)
            for left, right in analysis.get(f'{kind}:{source}', []):
                spans.append((max(start, start + round((left - offset) / rate)),
                              min(end, start + round((right - offset) / rate))))
    return group_speech_blocks(spans, max(0, settings_.speech_gap_hold_ms))


def speech_envelope(blocks, duration_ms, settings_):
    """A single piecewise-linear volume law for playback and export."""
    rest = max(0, min(1, settings_.between_speech_gain))
    duck = rest * 10 ** (-max(0, min(24, settings_.base_duck_db)) / 20)
    release = max(1, settings_.release_ms)
    spans = group_speech_blocks(
        [(block.start_ms, min(duration_ms, block.end_ms + max(0, settings_.hold_ms))) for block in blocks],
        release,
    )
    points = {0: rest}
    for span in spans:
        points[span.start_ms] = rest
        points[min(span.end_ms, span.start_ms + max(1, settings_.attack_ms))] = duck
        points[span.end_ms] = duck
        release_end = min(duration_ms, span.end_ms + release)
        points[release_end] = duck + (rest - duck) * (release_end - span.end_ms) / release
    points.setdefault(duration_ms, rest)
    return sorted(points.items())


def editor_ducking(timeline, editor_settings):
    mix = timeline.get('audio_mix') or {}
    if mix.get('speech_source') not in SPEECH_SOURCES:
        return None
    ducking = ducking_options(mix)
    settings_ = DuckingSettings.from_config({**editor_settings.audio_mixing_config, **mix, **ducking})
    blocks = speech_blocks(timeline, mix, settings_) if ducking.get('enabled', False) else []
    missing = {f'{kind}:{source}' for kind in selected_kinds(mix['speech_source'])
               for source, *_ in audible_clips(timeline, kind)} - (mix.get('speech_analysis') or {}).keys()
    return {'intervals': [[block.start_ms, block.end_ms] for block in blocks], 'needs_analysis': bool(missing),
            'envelope': speech_envelope(blocks, timeline['sequence']['duration_ms'], settings_) if blocks else []}


def analyze_source(field, storage, *, prefer_local=False):
    token = hashlib.sha256(f'{field.name}:{field.size}'.encode()).hexdigest()
    key = f'editor-speech-v1:{token}'
    result = cache.get(key)
    if result is not None:
        return result
    runner = FFmpegRunner()
    result = []
    with TemporaryDirectory(prefix='editor-speech-') as directory:
        source = (storage.copy_to_local(field, Path(directory) / 'source.mp3', purpose='editor-speech')
                  if prefer_local and settings.USE_S3 else storage.ffmpeg_input(field))
        streams = runner.run([settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'a:0',
                              '-show_entries', 'stream=index', '-of', 'csv=p=0', FFmpegRunner.input_arg(source)], timeout=60)
        if streams.strip():
            output = Path(directory) / 'source.wav'
            runner.run([settings.FFMPEG_BINARY, '-nostdin', '-v', 'error', '-i', FFmpegRunner.input_arg(source),
                        '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-c:a', 'pcm_s16le', str(output)], timeout=120)
            regions = []
            chunk_path = output.with_name('analysis-window.wav')
            with wave.open(str(output), 'rb') as stream:
                frame_stride = 60 * stream.getframerate()
                for offset in range(0, stream.getnframes(), frame_stride):
                    pcm = stream.readframes(frame_stride)
                    with wave.open(str(chunk_path), 'wb') as chunk:
                        chunk.setparams(stream.getparams())
                        chunk.writeframes(pcm)
                    activity = AudioActivity(chunk_path)
                    shift = offset * 1000 // stream.getframerate()
                    end = len(pcm) * 1000 // (stream.getsampwidth() * stream.getframerate())
                    regions.extend((left + shift, right + shift) for left, right in activity.voiced_regions(0, end, minimum_ms=90))
            result = [[block.start_ms, block.end_ms] for block in group_speech_blocks(regions, 180)]
    cache.set(key, result, 7 * 86400)
    return result
