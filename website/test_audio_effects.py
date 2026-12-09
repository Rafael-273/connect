import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from website.external_media import audio_effects
from website.external_media.audio_mixing import AudioMixingService


@skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg is required for audio effect tests')
class AudioEffectRenderTests(SimpleTestCase):
    def test_independent_pitch_and_tempo_and_fallback(self):
        import numpy as np

        binary = settings.FFMPEG_BINARY
        cases = [(1, -3), (.75, 0), (.85, -4), (2, 12), (.5, -12)]
        with TemporaryDirectory() as root:
            source = Path(root) / 'tone.wav'
            output = Path(root) / 'processed.wav'
            subprocess.run([
                binary, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=4', str(source),
            ], capture_output=True, check=True, timeout=15)
            filters = audio_effects.available_filters(binary)
            for available in (filters, filters - {'rubberband'}):
                with patch.object(audio_effects, 'available_filters', return_value=available):
                    for speed, pitch in cases:
                        with self.subTest(rubberband='rubberband' in available, speed=speed, pitch=pitch):
                            duration = round(2000 / speed)
                            AudioMixingService().build_playlist(
                                [source], output, clip_positions_ms=[(250, 250 + duration)],
                                clip_source_in_ms=[750], sequence_duration_ms=duration + 500,
                                clip_effects=[audio_effects.normalize({
                                    'speed': {'enabled': True, 'rate': speed},
                                    'pitch': {'enabled': True, 'semitones': pitch},
                                })],
                            )
                            result = subprocess.run([
                                binary, '-v', 'error', '-i', str(output), '-ac', '1', '-f', 'f32le', 'pipe:1',
                            ], capture_output=True, check=True, timeout=15)
                            signal = np.frombuffer(result.stdout, dtype='<f4')
                            self.assertEqual(len(signal), (duration + 500) * 48)
                            self.assertLess(np.max(abs(signal[:250 * 48])), 1e-6)
                            self.assertLess(np.max(abs(signal[-250 * 48:])), 1e-6)
                            inside = signal[21000:45000]
                            spectrum = abs(np.fft.rfft(inside * np.hanning(len(inside))))
                            peak = np.fft.rfftfreq(len(inside), 1 / 48000)[spectrum.argmax()]
                            self.assertAlmostEqual(peak, 440 * 2 ** (pitch / 12), delta=4)

    def test_limiter_does_not_amplify_and_reverb_does_not_extend_clip(self):
        import numpy as np

        binary = settings.FFMPEG_BINARY
        preset = audio_effects.normalize({
            'eq': {'enabled': True, 'bass': 12}, 'reverb': {'enabled': True, 'mix': 35},
            'limiter': {'enabled': True, 'ceiling': -4},
        })
        with TemporaryDirectory() as root:
            source = Path(root) / 'loud.wav'
            output = Path(root) / 'processed.wav'
            subprocess.run([
                binary, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'aevalsrc=.8*sin(2*PI*90*t):s=48000:d=2',
                '-c:a', 'pcm_f32le', str(source),
            ], check=True, capture_output=True, timeout=15)
            AudioMixingService().build_playlist(
                [source], output, clip_positions_ms=[(0, 1000)], sequence_duration_ms=2000,
                clip_effects=[preset],
            )
            result = subprocess.run([
                binary, '-v', 'error', '-i', str(output), '-f', 'f32le', 'pipe:1',
            ], check=True, capture_output=True, timeout=15)
            signal = np.frombuffer(result.stdout, dtype='<f4').reshape(-1, 2)
            self.assertLessEqual(np.max(abs(signal)), audio_effects.db_gain(-4) + 1e-5)
            self.assertLess(np.max(abs(signal[48000:])), 1e-6)
