from __future__ import annotations

import logging
import math
import re
import shutil
import unicodedata
import wave
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from django.conf import settings

from website.ai import TranscriptionSegment

from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .speech_activity import SpeechActivity


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SpeechCut:
    start_ms: int
    end_ms: int
    kind: str
    label: str = ''

    @property
    def duration_ms(self):
        return self.end_ms - self.start_ms

    def as_dict(self):
        return {
            'start_ms': self.start_ms,
            'end_ms': self.end_ms,
            'kind': self.kind,
            'label': self.label,
        }


@dataclass(frozen=True)
class SpeechEditPlan:
    cuts: tuple[SpeechCut, ...]
    duration_ms: int
    crossfade_ms: int = 40

    @property
    def silence_count(self):
        return sum(cut.kind == 'silence' for cut in self.cuts)

    @property
    def filler_count(self):
        return sum(cut.kind == 'filler' for cut in self.cuts)

    @property
    def saved_ms(self):
        return sum(cut.duration_ms for cut in self.cuts)

    def as_preview(self):
        return {
            'silence_count': self.silence_count,
            'filler_count': self.filler_count,
            'saved_ms': self.saved_ms,
            'saved_seconds': round(self.saved_ms / 1000, 1),
            'cut_count': len(self.cuts),
        }

    def as_dict(self):
        return {
            'duration_ms': self.duration_ms,
            'crossfade_ms': self.crossfade_ms,
            'cuts': [cut.as_dict() for cut in self.cuts],
        }

    @classmethod
    def normalized(cls, cuts, duration_ms, crossfade_ms=40):
        return cls(
            tuple(normalize_speech_cuts(cuts, duration_ms)),
            max(1, int(duration_ms)),
            max(0, int(crossfade_ms)),
        )

    def without_ranges(self, ranges):
        protected = tuple(
            (
                max(0, int(item.get('start_ms') or 0)),
                max(0, int(item.get('end_ms') or 0)),
            )
            for item in (ranges or [])
            if int(item.get('end_ms') or 0) > int(item.get('start_ms') or 0)
        )
        if not protected:
            return self
        cuts = []
        for cut in self.cuts:
            segments = [(cut.start_ms, cut.end_ms)]
            for protected_start, protected_end in protected:
                remaining = []
                for start_ms, end_ms in segments:
                    if protected_end <= start_ms or protected_start >= end_ms:
                        remaining.append((start_ms, end_ms))
                        continue
                    if protected_start > start_ms:
                        remaining.append((start_ms, protected_start))
                    if protected_end < end_ms:
                        remaining.append((protected_end, end_ms))
                segments = remaining
            cuts.extend(
                SpeechCut(start_ms, end_ms, cut.kind, cut.label)
                for start_ms, end_ms in segments
                if end_ms - start_ms >= 80
            )
        return SpeechEditPlan(tuple(cuts), self.duration_ms, self.crossfade_ms)

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        cuts = tuple(
            SpeechCut(
                int(item.get('start_ms', 0)),
                int(item.get('end_ms', 0)),
                str(item.get('kind', 'silence')),
                str(item.get('label', '')),
            )
            for item in data.get('cuts', [])
        )
        return cls.normalized(
            cuts,
            int(data.get('duration_ms') or 1),
            int(data.get('crossfade_ms') or 40),
        )

    def remap_words(self, words):
        result = []
        for word in words:
            if any(
                cut.kind in ('filler', 'background_voice')
                and word.start_ms < cut.end_ms and word.end_ms > cut.start_ms
                for cut in self.cuts
            ):
                continue
            start_ms = self.remap_time(word.start_ms)
            end_ms = max(start_ms + 1, self.remap_time(word.end_ms))
            result.append(TranscriptionSegment(start_ms, end_ms, word.text, word.granularity))
        return result

    def remap_time(self, ms):
        """Shifts a timestamp from the original (pre-edit) timeline to the edited one."""
        value = max(0, int(ms))
        removed = 0
        for cut in self.cuts:
            if cut.start_ms >= value:
                break
            removed += min(value, cut.end_ms) - cut.start_ms
        return value - removed

    def source_time(self, ms):
        """Maps a post-edit timestamp back onto the original source timeline."""
        edited_ms = max(0, int(ms))
        original_cursor = 0
        edited_cursor = 0
        for cut in self.cuts:
            kept_duration = max(0, cut.start_ms - original_cursor)
            if edited_ms <= edited_cursor + kept_duration:
                return original_cursor + edited_ms - edited_cursor
            edited_cursor += kept_duration
            original_cursor = cut.end_ms
        return original_cursor + edited_ms - edited_cursor


@dataclass(frozen=True)
class SpeechProfile:
    minimum_silence_ms: int
    short_keep_ratio: float
    medium_keep_ms: int
    long_keep_ms: int
    dramatic_bonus_ms: int
    filler_neighbor_gap_ms: int
    crossfade_ms: int
    silence_edge_guard_ms: int


PROFILES = {
    'conservative': SpeechProfile(700, 0.75, 450, 550, 350, 260, 50, 260),
    'balanced': SpeechProfile(250, 0.60, 250, 300, 180, 180, 40, 220),
    'dynamic': SpeechProfile(250, 0.35, 180, 220, 80, 130, 30, 180),
}

DEFAULT_FILLERS = (
    'eh', 'é', 'hum', 'hmm', 'ahn', 'ah', 'hã', 'tipo', 'né', 'então', 'assim',
)

FILLER_ALIASES = {
    'ee': 'eh',
    'eee': 'eh',
    'eeee': 'eh',
    'eeh': 'eh',
    'eeeh': 'eh',
    'ham': 'hum',
    'hamm': 'hum',
    'hmmm': 'hum',
    'uhm': 'hum',
    'uhmm': 'hum',
    'umm': 'hum',
}


def normalize_speech_cuts(cuts, duration_ms):
    """Clamp, sort and merge cuts so timeline offsets are never counted twice."""
    result = []
    precedence = {'silence': 1, 'filler': 2, 'background_voice': 3}
    for cut in sorted(cuts, key=lambda item: (item.start_ms, item.end_ms)):
        current = SpeechCut(
            max(0, int(cut.start_ms)),
            min(int(duration_ms), int(cut.end_ms)),
            cut.kind,
            cut.label,
        )
        if current.duration_ms < 80:
            continue
        if result and current.start_ms <= result[-1].end_ms:
            previous = result[-1]
            kind = max(
                (previous.kind, current.kind),
                key=lambda value: precedence.get(value, 0),
            )
            result[-1] = SpeechCut(
                previous.start_ms,
                max(previous.end_ms, current.end_ms),
                kind,
                previous.label or current.label,
            )
        else:
            result.append(current)
    return result


class AudioActivity:
    """Small VAD/energy analyzer based on 30 ms PCM frames."""

    def __init__(self, wav_path: Path, frame_ms=30):
        with wave.open(str(wav_path), 'rb') as stream:
            self.rate = stream.getframerate()
            channels = stream.getnchannels()
            width = stream.getsampwidth()
            raw = stream.readframes(stream.getnframes())
        if width != 2:
            raise ExternalMediaError('A análise de voz requer áudio PCM de 16 bits.')
        samples = np.frombuffer(raw, dtype='<i2').astype(np.float32)
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        frame_size = max(1, round(self.rate * frame_ms / 1000))
        usable = math.ceil(len(samples) / frame_size) * frame_size
        samples = np.pad(samples, (0, usable - len(samples)))
        frames = samples.reshape(-1, frame_size)
        rms = np.sqrt(np.mean(np.square(frames), axis=1) + 1.0)
        self.db = 20 * np.log10(rms / 32768.0)
        self.frame_ms = frame_ms
        noise_floor = float(np.percentile(self.db, 20)) if self.db.size else -60.0
        # Adaptive threshold: robust to a quiet room and to constant background noise.
        self.voice_threshold_db = min(-30.0, max(-48.0, noise_floor + 10.0))
        self.breath_threshold_db = self.voice_threshold_db - 7.0

    def _slice(self, start_ms, end_ms):
        start = max(0, int(start_ms // self.frame_ms))
        end = min(len(self.db), max(start + 1, int(math.ceil(end_ms / self.frame_ms))))
        return self.db[start:end]

    def silence_ratio(self, start_ms, end_ms):
        values = self._slice(start_ms, end_ms)
        return float(np.mean(values < self.voice_threshold_db)) if values.size else 0.0

    def contains_breath(self, start_ms, end_ms):
        values = self._slice(start_ms, end_ms)
        if not values.size:
            return False
        breath_frames = (values >= self.breath_threshold_db) & (values < self.voice_threshold_db)
        return float(np.mean(breath_frames)) >= 0.12

    def average_db(self, start_ms, end_ms):
        """Robust loudness estimate for a known speech interval."""
        values = self._slice(start_ms, end_ms)
        return float(np.median(values)) if values.size else -96.0

    def voiced_regions(self, start_ms, end_ms, minimum_ms=150):
        """Return voice-like islands inside a gap left by word timestamps."""
        start_frame = max(0, int(start_ms // self.frame_ms))
        end_frame = min(len(self.db), int(math.ceil(end_ms / self.frame_ms)))
        if end_frame <= start_frame:
            return []
        active = self.db[start_frame:end_frame] >= self.voice_threshold_db
        regions = []
        region_start = None
        for offset, is_active in enumerate(active):
            if is_active and region_start is None:
                region_start = offset
            if region_start is not None and (not is_active or offset == len(active) - 1):
                region_end = offset + 1 if is_active and offset == len(active) - 1 else offset
                absolute_start = (start_frame + region_start) * self.frame_ms
                absolute_end = min(end_ms, (start_frame + region_end) * self.frame_ms)
                if absolute_end - absolute_start >= minimum_ms:
                    regions.append((absolute_start, absolute_end))
                region_start = None
        return regions


class SpeechEditAnalyzer:
    def analyze(
        self, words, wav_path: Path, duration_ms: int, *, remove_silence=True,
        remove_fillers=True, configuration=None, block_ranges=None,
    ) -> SpeechEditPlan:
        configuration = configuration or {}
        profile = PROFILES.get(configuration.get('profile', 'balanced'), PROFILES['balanced'])
        # An explicit empty list means that this template opted out of all
        # vocabulary items. Only older configurations without this key use the
        # legacy defaults.
        filler_words = (
            configuration['filler_words']
            if 'filler_words' in configuration
            else DEFAULT_FILLERS
        )
        fillers = {
            self._canonical_filler(value)
            for value in filler_words
            if self._canonical_filler(value)
        }
        ordered = sorted(words, key=lambda item: item.start_ms)
        cuts = []
        if remove_silence and ordered:
            try:
                evidence = SpeechActivity(wav_path)
            except (ImportError, ExternalMediaError, OSError, EOFError, wave.Error, ValueError):
                logger.warning('Análise acústica indisponível para o corte de silêncio.', exc_info=True)
            else:
                cuts.extend(self._silence_plan(ordered, evidence, duration_ms, profile, configuration, block_ranges))
        if remove_fillers and ordered and all(word.granularity == 'word' for word in ordered):
            activity = AudioActivity(wav_path)
            cuts.extend(self._filler_cuts(ordered, activity, profile, fillers))
            # Keep the existing, separate opt-in for untranscribed fillers.
            if configuration.get('remove_untranscribed_fillers', False):
                cuts.extend(self._untranscribed_filler_cuts(ordered, activity))
        cuts = self._merge_safe_cuts(cuts, duration_ms)
        return SpeechEditPlan(tuple(cuts), duration_ms, profile.crossfade_ms)

    @staticmethod
    def _edge_margin(configuration, key):
        try:
            return max(500, min(1000, int(configuration.get(key, 750))))
        except (TypeError, ValueError):
            return 750

    def _silence_plan(self, words, activity, duration_ms, profile, configuration, block_ranges):
        leading = configuration.get('trim_take_lead_silence', True)
        trailing = configuration.get('trim_take_tail_silence', True)
        internal = configuration.get('trim_internal_silence', True)
        lead_margin = self._edge_margin(configuration, 'silence_lead_margin_ms')
        tail_margin = self._edge_margin(configuration, 'silence_tail_margin_ms')
        ranges = block_ranges or [{'start_ms': 0, 'end_ms': duration_ms}]
        starts = [word.start_ms for word in words]
        cuts = []
        for item in ranges:
            if item.get('skip_extra_processing'):
                continue
            start = max(0, int(item.get('start_ms') or 0))
            end = min(duration_ms, int(item.get('end_ms') or 0))
            if end <= start:
                continue
            left, right = bisect_left(starts, start), bisect_left(starts, end)
            # A word straddling the edit boundary still belongs to the acoustic protection.
            if left and words[left - 1].end_ms > start:
                left -= 1
            take = words[left:right]
            if not take:
                continue
            if internal:
                cuts.extend(self._silence_cuts(take, activity, profile))
            if not (leading or trailing):
                continue
            sound = activity.activity_limits(start, end)
            if not sound:
                continue
            first = take[0]
            last = max(take, key=lambda word: word.end_ms)
            if leading and activity.supports_word(first):
                cut_end = min(first.start_ms, sound[0]) - lead_margin
                if cut_end - start >= 120 and activity.is_quiet(start, cut_end):
                    cuts.append(SpeechCut(start, cut_end, 'silence'))
            if trailing and activity.supports_word(last):
                cut_start = max(last.end_ms, sound[1]) + tail_margin
                if end - cut_start >= 120 and activity.is_quiet(cut_start, end):
                    cuts.append(SpeechCut(cut_start, end, 'silence'))
        return cuts

    def _silence_cuts(self, words, activity, profile):
        cuts = []
        for previous, following in zip(words, words[1:]):
            gap = following.start_ms - previous.end_ms
            # Explicit ellipses can mark intentional hesitation or a dramatic pause.
            if gap < profile.minimum_silence_ms or previous.text.rstrip().endswith(('...', '…')):
                continue
            if gap < 700:
                keep = round(gap * profile.short_keep_ratio)
            elif gap <= 1500:
                keep = profile.medium_keep_ms
            else:
                keep = profile.long_keep_ms
            edge_guard = max(320, profile.silence_edge_guard_ms)
            keep = max(keep, edge_guard * 2)
            if self._ends_sentence(previous.text):
                keep += profile.dramatic_bonus_ms
            if gap - keep < 120:
                continue
            cut_start = previous.end_ms + keep // 2
            cut_end = following.start_ms - (keep - keep // 2)
            if (activity.is_quiet(cut_start, cut_end)
                    and activity.supports_word(previous) and activity.supports_word(following)):
                cuts.append(SpeechCut(cut_start, cut_end, 'silence'))
        return cuts

    def _filler_cuts(self, words, activity, profile, fillers):
        cuts = []
        # The old limit required a full profile-sized pause on *both* sides of
        # the filler (180 ms in the default profile). Whisper word boundaries
        # are commonly tighter than that, even for an isolated "hum...". Keep
        # the word safety window, but accept a smaller verified-quiet gap.
        word_safety_ms = 100
        verified_gap_ms = 110
        for index, word in enumerate(words):
            if self._canonical_filler(word.text) not in fillers or word.end_ms - word.start_ms > 1600:
                continue
            previous = words[index - 1] if index else None
            following = words[index + 1] if index + 1 < len(words) else None
            before = word.start_ms - previous.end_ms if previous else profile.filler_neighbor_gap_ms
            after = following.start_ms - word.end_ms if following else profile.filler_neighbor_gap_ms
            # Never cut a filler glued to another word. This remains the key
            # safeguard against truncating syllables when timestamps drift.
            if before < verified_gap_ms or after < verified_gap_ms:
                continue
            # A spoken filler must be surrounded by verified low activity. A
            # 110 ms gap lets natural isolated fillers be removed while the
            # 100 ms protected region around neighboring words stays intact.
            before_start = max(0, word.start_ms - min(90, before))
            after_end = word.end_ms + min(90, after)
            if activity.silence_ratio(before_start, word.start_ms) < 0.45:
                continue
            if activity.silence_ratio(word.end_ms, after_end) < 0.45:
                continue
            margin = min(80, (before - word_safety_ms) // 2, (after - word_safety_ms) // 2)
            start = word.start_ms - margin
            end = word.end_ms + margin
            if previous and start < previous.end_ms + word_safety_ms:
                continue
            if following and end > following.start_ms - word_safety_ms:
                continue
            cuts.append(SpeechCut(start, end, 'filler', word.text.strip()))
        return cuts

    @staticmethod
    def _untranscribed_filler_cuts(words, activity):
        """Find isolated voiced hesitation sounds omitted from Whisper's word list."""
        cuts = []
        for previous, following in zip(words, words[1:]):
            gap_start, gap_end = previous.end_ms, following.start_ms
            gap_ms = gap_end - gap_start
            if gap_ms < 320 or gap_ms > 1400:
                continue
            regions = activity.voiced_regions(gap_start, gap_end, minimum_ms=180)
            if len(regions) != 1:
                continue
            start_ms, end_ms = regions[0]
            if end_ms - start_ms > 1000:
                continue
            if start_ms - gap_start < 80 or gap_end - end_ms < 80:
                continue
            cuts.append(SpeechCut(
                max(gap_start + 80, start_ms - 30),
                min(gap_end - 80, end_ms + 30),
                'filler',
                'hesitação',
            ))
        return cuts

    @staticmethod
    def _merge_safe_cuts(cuts, duration_ms):
        return normalize_speech_cuts(cuts, duration_ms)

    @staticmethod
    def _normalize(value):
        value = unicodedata.normalize('NFKD', str(value).lower())
        value = ''.join(char for char in value if not unicodedata.combining(char))
        return re.sub(r'[^a-z0-9]+', '', value)

    @classmethod
    def _canonical_filler(cls, value):
        normalized = cls._normalize(value)
        return FILLER_ALIASES.get(normalized, normalized)

    @staticmethod
    def _ends_sentence(value):
        return bool(re.search(r'[.!?;:]\s*$', value or ''))


class SpeechEditService:
    def __init__(self, runner):
        self.runner = runner

    def extract_analysis_audio(self, video_path: Path, wav_path: Path, *, channels=1):
        # Preserve the assembled master clock when a stereo speech stream starts late or has gaps.
        timing_filter = ['-af', 'aresample=async=1:first_pts=0'] if channels == 2 else []
        self.runner.run([
            settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(video_path), '-vn', '-ac', str(channels),
            *timing_filter, '-ar', '16000', '-c:a', 'pcm_s16le', str(wav_path),
        ])

    def duration_ms(self, video_path: Path):
        output = self.runner.run([
            settings.FFPROBE_BINARY, '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', FFmpegRunner.input_arg(video_path),
        ])
        return max(1, round(float(output.strip()) * 1000))

    def apply(self, source_path: Path, output_path: Path, plan: SpeechEditPlan):
        if not plan.cuts:
            shutil.copyfile(source_path, output_path)
            return
        keeps = self._keep_intervals(plan)
        if not keeps:
            raise ExternalMediaError('Os cortes de fala removeriam todo o vídeo; edição cancelada.')
        filters = []
        concat_inputs = []
        for index, interval in enumerate(keeps):
            start_ms, end_ms = interval
            start, end = start_ms / 1000, end_ms / 1000
            filters.extend([
                f'[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS,settb=AVTB[v{index}]',
                f'[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{index}]',
            ])
            concat_inputs.append(f'[v{index}][a{index}]')
        filters.append(
            ''.join(concat_inputs) + f'concat=n={len(keeps)}:v=1:a=1[v][a]'
        )
        self.runner.run([
            settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(source_path), '-filter_complex', ';'.join(filters),
            '-map', '[v]', '-map', '[a]', '-c:v', 'libx264',
            '-preset', settings.EXTERNAL_MEDIA_INTERMEDIATE_PRESET,
            '-crf', str(settings.EXTERNAL_MEDIA_INTERMEDIATE_CRF), '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(output_path),
        ])

    @staticmethod
    def _keep_intervals(plan):
        intervals = []
        cursor = 0
        for cut in plan.cuts:
            if cut.start_ms > cursor:
                intervals.append((cursor, cut.start_ms))
            cursor = max(cursor, cut.end_ms)
        if cursor < plan.duration_ms:
            intervals.append((cursor, plan.duration_ms))
        # The interactive editor works at frame precision and can legitimately
        # leave a one-frame clip between two nearby cuts. Dropping intervals
        # shorter than 80 ms here made delivery remove frames that were still
        # visible (and often audible as the start/end of a word) in preview.
        # FFmpeg's trim/fps pipeline will quantize the positive interval to the
        # available frames, so retain every interval approved by the editor.
        return [item for item in intervals if item[1] > item[0]]
