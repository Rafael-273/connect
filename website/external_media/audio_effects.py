"""Revisioned clip settings and the FFmpeg side of the editor's audio chain."""

import re
from math import floor
import subprocess
from functools import lru_cache

from django.conf import settings

from .exceptions import ExternalMediaError


def field(label, default, minimum, maximum, step, unit=''):
    return dict(label=label, default=default, min=minimum, max=maximum, step=step, unit=unit)


EFFECTS = {
    'pitch': {'name': 'Tonalidade', 'fields': {'semitones': field('Semitons', 0, -12, 12, .5)}},
    'speed': {'name': 'Velocidade', 'fields': {'rate': field('Velocidade', 1, .5, 2, .01, '×')}},
    'eq': {'name': 'Equalização', 'fields': {
        key: field(label, 0, -12, 12, .5, ' dB')
        for key, label in [('bass', 'Graves'), ('mid', 'Médios'), ('treble', 'Agudos')]
    }},
    'compressor': {'name': 'Compressão', 'fields': {
        'intensity': field('Intensidade', 50, 0, 100, 1, '%'),
        'threshold': field('Limiar', -22, -50, 0, 1, ' dB'),
        'ratio': field('Proporção', 4, 1, 12, .1, ':1'),
        'attack': field('Ataque', 15, 1, 100, 1, ' ms'),
        'release': field('Recuperação', 180, 20, 600, 1, ' ms'),
        'makeup': field('Ganho', 0, 0, 8, .5, ' dB'),
    }},
    'reverb': {'name': 'Reverberação', 'fields': {
        'intensity': field('Intensidade', 70, 0, 100, 1, '%'),
        'size': field('Duração', 220, 60, 650, 1, ' ms'),
        'mix': field('Mistura', 5, 0, 50, 1, '%'),
    }},
    'limiter': {'name': 'Limitador', 'fields': {'ceiling': field('Teto', -1, -12, 0, .1, ' dBFS')}},
}

TAPS = ((.17, .30), (.29, .23), (.46, .18), (.61, .13), (.79, .10), (1, .06))
EQ = (('bass', 'lowshelf', 160), ('mid', 'peaking', 1100), ('treble', 'highshelf', 4200))


def enabled(**values):
    return {'enabled': True, **values}


PRESETS = {
    'cinematic': {'name': 'Voz cinematográfica', 'effects': {
        'pitch': enabled(semitones=-3), 'speed': enabled(rate=.90), 'eq': enabled(bass=3),
        'compressor': enabled(intensity=55, makeup=1), 'reverb': enabled(mix=5), 'limiter': enabled(),
    }},
    'epic': {'name': 'Voz épica', 'effects': {
        'pitch': enabled(semitones=-4), 'speed': enabled(rate=.85), 'eq': enabled(bass=4),
        'compressor': enabled(intensity=58, makeup=1), 'reverb': enabled(mix=8, size=300), 'limiter': enabled(),
    }},
    'studio': {'name': 'Voz de estúdio', 'effects': {
        'eq': enabled(bass=-1, mid=2, treble=1), 'compressor': enabled(intensity=30),
    }},
    'soft': {'name': 'Voz suave', 'effects': {
        'pitch': enabled(semitones=-1), 'speed': enabled(rate=.95), 'eq': enabled(bass=1, treble=-2),
        'compressor': enabled(intensity=25),
    }},
    'none': {'name': 'Sem efeitos', 'effects': {}},
}

EDITOR_SCHEMA = {'effects': EFFECTS, 'presets': PRESETS, 'taps': TAPS, 'eq': EQ}


def normalize(raw):
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    for key, definition in EFFECTS.items():
        state = raw.get(key)
        if not isinstance(state, dict):
            continue
        effect = {'enabled': state.get('enabled') is True}
        for name, spec in definition['fields'].items():
            value = state.get(name)
            if type(value) not in (int, float) or not spec['min'] <= value <= spec['max']:
                value = spec['default']
            effect[name] = round(round(value / spec['step']) * spec['step'], 4)
        result[key] = effect
    return result


def speed(effects):
    state = (effects or {}).get('speed') or {}
    return state.get('rate', 1) if state.get('enabled') else 1


def clip_speed(clip):
    return speed(clip.get('audio_effects'))


def is_processed(effects):
    return any(effect.get('enabled') for effect in (effects or {}).values())


def set_clip_effects(clip, effects):
    """Keep the same source range anchored at the same timeline start."""
    old_speed = clip_speed(clip)
    new_speed = speed(effects)
    if clip.get('link_group_id') and new_speed != 1:
        raise ValueError('Desvincule o áudio do vídeo para alterar a velocidade.')
    if old_speed != new_speed:
        length = clip['end_ms'] - clip['start_ms']
        clip['end_ms'] = clip['start_ms'] + max(1, floor(length * old_speed / new_speed + .5))
    if effects:
        clip['audio_effects'] = effects
    else:
        clip.pop('audio_effects', None)


def db_gain(db):
    return 10 ** (db / 20)


@lru_cache(maxsize=4)
def available_filters(binary):
    result = subprocess.run([binary, '-hide_banner', '-filters'], capture_output=True, text=True,
                            check=True, timeout=10)
    return frozenset(re.findall(r'^\s*[TSC.]{3}\s+(\w+)\s+', result.stdout, re.MULTILINE))


def timing_filters(rate, semitones):
    if not semitones:
        return [f'atempo={rate:g}'] if rate != 1 else []
    ratio = 2 ** (semitones / 12)
    if 'rubberband' in available_filters(settings.FFMPEG_BINARY):
        return [f'rubberband=tempo={rate:g}:pitch={ratio:.9f}:formant=preserved:pitchq=quality:channels=together']
    # Rate-shift first to change pitch, then restore the independently chosen
    # duration with atempo. Factor large values to keep WSOLA in its useful range.
    tempo = rate / (round(48000 * ratio) / 48000)
    filters = [f'asetrate={round(48000 * ratio)}', 'aresample=48000']
    while tempo < .5:
        filters.append('atempo=0.5')
        tempo *= 2
    while tempo > 2:
        filters.append('atempo=2')
        tempo /= 2
    return [*filters, f'atempo={tempo:.9f}']


def limiter_filter(ceiling=-1):
    return f'alimiter=limit={db_gain(ceiling):.8f}:attack=2:release=60:level=0:latency=1'


def signal_filters(effects):
    """Source timing → EQ → compression → reflections → limiter → editorial gain."""
    effects = normalize(effects)
    active = {key: state for key, state in effects.items() if state['enabled']}
    filters = timing_filters(speed(effects), active.get('pitch', {}).get('semitones', 0))
    if eq := active.get('eq'):
        for (key, _, frequency), name in zip(EQ, ('bass', 'equalizer', 'treble')):
            if eq[key]:
                width = 't=q:w=0.7071' if key == 'mid' else 't=s:w=1'
                filters.append(f'{name}=f={frequency}:{width}:g={eq[key]:g}')
    if (compressor := active.get('compressor')) and compressor['intensity']:
        ratio = 1 + (compressor['ratio'] - 1) * compressor['intensity'] / 100
        if ratio > 1:
            filters.append(
                f"acompressor=threshold={db_gain(compressor['threshold']):.8f}:ratio={ratio:g}:"
                f"attack={compressor['attack']:g}:release={compressor['release']:g}:knee=1:"
                f"makeup={db_gain(compressor['makeup']):.8f}:detection=peak:link=maximum"
            )
    if (reverb := active.get('reverb')) and reverb['mix'] and reverb['intensity']:
        mix = reverb['mix'] / 100
        delays = '|'.join(str(round(reverb['size'] * time)) for time, _ in TAPS)
        wet = reverb['intensity'] / 100 * mix
        decays = '|'.join(f'{wet * weight:.7f}' for _, weight in TAPS)
        # aecho clips internally even on floating-point streams. Leave
        # headroom for EQ/compressor boost and restore level before limiting.
        filters.extend(['volume=0.0625', f'aecho={1 - mix:g}:1:{delays}:{decays}', 'volume=16'])
    if limiter := active.get('limiter'):
        filters.append(limiter_filter(limiter['ceiling']))
    if filters:
        required = {f.split('=')[0] for f in filters}
        missing = required - available_filters(settings.FFMPEG_BINARY)
        if missing:
            raise ExternalMediaError('Filtros de áudio indisponíveis no FFmpeg: ' + ', '.join(sorted(missing)))
    return filters
