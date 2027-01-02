import tempfile
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from django.conf import settings
from django.test import SimpleTestCase

from website.ai import TranscriptionSegment
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.preview import PreviewCompositionService
from website.external_media.speech_edit import SpeechCut, SpeechEditAnalyzer, SpeechEditPlan, SpeechEditService


def word(start, end, text='Palavra'):
    return TranscriptionSegment(start, end, text, 'word')


class SpeechSilenceTests(SimpleTestCase):
    rate = 16000

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'audio.wav'

    def analyze(self, duration, words, regions=(), *, configuration=None, ranges=None, noise=0, stereo=False):
        rng = np.random.default_rng(21)
        audio = rng.normal(0, noise, duration * 16)
        for start, end, amplitude, flavor in regions:
            target = audio[start * 16:end * 16]
            time = np.arange(len(target)) / self.rate
            if flavor == 'breath':
                target += rng.normal(0, amplitude, len(target)) * np.sin(np.pi * np.arange(len(target)) / len(target))
            else:
                target += amplitude * np.sin(2 * np.pi * 200 * time)
        samples = np.rint(audio).astype('<i2')
        if stereo:
            samples = np.column_stack([samples, -samples])
        with wave.open(str(self.path), 'wb') as stream:
            stream.setnchannels(2 if stereo else 1)
            stream.setsampwidth(2)
            stream.setframerate(self.rate)
            stream.writeframes(samples.tobytes())
        return SpeechEditAnalyzer().analyze(
            words, self.path, duration, remove_fillers=False, configuration=configuration, block_ranges=ranges,
        )

    def test_default_margins_use_both_edges_of_the_whole_video(self):
        result = self.analyze(
            52000, [word(3500, 4000), word(47500, 48000)],
            [(3500, 4000, 4000, 'tone'), (47500, 48000, 4000, 'tone')],
            configuration={'trim_internal_silence': False},
        )
        self.assertEqual(result.cuts, (SpeechCut(0, 2730, 'silence'), SpeechCut(48750, 52000, 'silence')))

    def test_immediate_speech_and_short_tail_keep_the_content_available(self):
        result = self.analyze(2000, [word(0, 1600)], [(0, 1600, 3000, 'tone')])
        self.assertEqual(result.cuts, ())

    def test_soft_speech_in_opposing_channels_and_disagreeing_timestamps(self):
        result = self.analyze(
            6000, [word(2200, 3700)], [(1800, 2200, 27, 'tone'), (2200, 3700, 3000, 'tone'),
                                     (3700, 4200, 27, 'tone')], stereo=True,
        )
        self.assertEqual(result.cuts, (SpeechCut(0, 1050, 'silence'), SpeechCut(4950, 6000, 'silence')))

    def test_vad_can_protect_activity_below_the_energy_threshold(self):
        with patch('webrtcvad.Vad') as vad:
            vad.return_value.is_speech.side_effect = lambda frame, _rate: np.max(np.abs(np.frombuffer(frame, dtype='<i2'))) == 4
            result = self.analyze(
                6000, [word(2000, 3000)], [(900, 1200, 4, 'tone'), (2000, 3000, 3000, 'tone')],
            )
        self.assertEqual(result.cuts, (SpeechCut(0, 150, 'silence'), SpeechCut(3750, 6000, 'silence')))

    def test_natural_breath_and_reverberating_tail_keep_their_own_margin(self):
        result = self.analyze(
            6000, [word(1900, 3100)], [(1230, 1590, 100, 'breath'), (1900, 3100, 4000, 'tone'),
                                     (3100, 3600, 44, 'tone')], noise=2,
        )
        lead, tail = result.cuts
        self.assertLessEqual(lead.end_ms, 1230 + 30 - 750)
        self.assertGreaterEqual(tail.start_ms, 3600 + 750)

    def test_continuous_background_or_audience_reaction_is_not_trimmed_as_silence(self):
        regions = [(0, 1900, 90, 'tone'), (1900, 3000, 3600, 'tone'),
                   (4100, 5000, 120, 'breath')]
        result = self.analyze(5000, [word(1900, 3000)], regions, noise=8)
        self.assertEqual(result.cuts, ())

    def test_no_speech_or_uncorroborated_words_preserve_the_original(self):
        self.assertEqual(self.analyze(3000, [], [(100, 2300, 3000, 'tone')]).cuts, ())
        self.assertEqual(self.analyze(5000, [word(1800, 2600)]).cuts, ())

    def test_missing_vad_preserves_the_original(self):
        with patch.dict('sys.modules', {'webrtcvad': None}), self.assertLogs('website.external_media.speech_edit'):
            result = self.analyze(4000, [word(1200, 2000)], [(1200, 2000, 4000, 'tone')])
        self.assertEqual(result.cuts, ())

    def test_independent_controls_and_explicit_dramatic_pause(self):
        words = [word(1800, 2490, 'Irmãos…'), word(4500, 5100)]
        regions = [(1800, 2490, 3000, 'tone'), (4500, 5100, 3200, 'tone')]
        result = self.analyze(7000, words, regions, configuration={
            'trim_take_tail_silence': False, 'silence_lead_margin_ms': 1000,
        })
        self.assertEqual(result.cuts, (SpeechCut(0, 800, 'silence'),))
        internal_off = self.analyze(7000, [word(1800, 2490), words[1]], regions, configuration={
            'trim_internal_silence': False, 'trim_take_lead_silence': False, 'silence_tail_margin_ms': 500,
        })
        self.assertEqual(internal_off.cuts, (SpeechCut(5600, 7000, 'silence'),))

    def test_protected_ranges_and_multiple_cuts_map_to_the_same_timeline(self):
        ranges = [{'start_ms': 0, 'end_ms': 7200}, {'start_ms': 7200, 'end_ms': 10000, 'skip_extra_processing': True}]
        words = [word(1500, 2190), word(4320, 5010), word(8100, 8400)]
        result = self.analyze(
            10000, words, [(1500, 2190, 4000, 'tone'), (4320, 5010, 4000, 'tone'), (8100, 8400, 4000, 'tone')],
            ranges=ranges,
        )
        self.assertEqual(len(result.cuts), 3)
        self.assertTrue(all(cut.end_ms <= 7200 for cut in result.cuts))
        intervals = [(cut.start_ms, cut.end_ms) for cut in result.cuts]
        remapped = result.remap_words(words)
        for original, edited in zip(words, remapped):
            self.assertEqual(edited.start_ms, PreviewCompositionService._source_to_timeline(original.start_ms, intervals))
            self.assertEqual(edited.end_ms, PreviewCompositionService._source_to_timeline(original.end_ms, intervals))
            self.assertEqual(edited.end_ms - edited.start_ms, original.end_ms - original.start_ms)
        kept = SpeechEditService._keep_intervals(result)
        self.assertEqual(sum(right - left for left, right in kept), result.remap_time(10000))

    def test_timestamp_inside_a_removal_maps_to_its_edit_boundary(self):
        result = SpeechEditPlan((SpeechCut(0, 100, 'silence'), SpeechCut(300, 500, 'silence')), 1200)
        self.assertEqual([result.remap_time(ms) for ms in (50, 100, 300, 400, 500, 600)], [0, 0, 200, 200, 200, 300])

    def test_ffmpeg_keeps_spoken_audio_after_both_edge_cuts(self):
        runner = FFmpegRunner()
        filters = runner.run([settings.FFMPEG_BINARY, '-hide_banner', '-filters'])
        if ' flite ' not in filters:
            self.skipTest('O FFmpeg local não inclui a voz de teste flite.')
        source = self.path.with_name('source.mp4')
        edited = self.path.with_name('edited.mp4')
        runner.run([
            settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i', 'color=black:size=160x90:rate=30:duration=6',
            '-f', 'lavfi', '-i', 'flite=text=Keep this little voice:voice=slt,adelay=1800,apad,atrim=duration=6',
            '-c:v', 'libx264', '-c:a', 'aac', str(source),
        ])
        service = SpeechEditService(runner)

        def levels(path):
            service.extract_analysis_audio(path, self.path, channels=2)
            with wave.open(str(self.path), 'rb') as stream:
                pcm = np.frombuffer(stream.readframes(stream.getnframes()), dtype='<i2').astype(np.float32)
                frames = pcm[:len(pcm) // 320 * 320].reshape(-1, 320)
                return np.flatnonzero(np.sqrt(np.mean(frames ** 2, axis=1)) > 30), len(frames)

        spoken, _ = levels(source)
        words = [word(int(spoken[0]) * 10 + 50, int(spoken[-1]) * 10 - 50)]
        plan = SpeechEditAnalyzer().analyze(words, self.path, 6000, remove_fillers=False)
        self.assertEqual(len(plan.cuts), 2)
        service.apply(source, edited, plan)
        retained, size = levels(edited)

        self.assertGreaterEqual(len(retained), len(spoken) - 3)
        self.assertIn(int(retained[0]) * 10, range(720, 961))
        self.assertIn((size - 1 - int(retained[-1])) * 10, range(720, 961))
