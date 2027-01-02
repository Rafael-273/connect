import shutil
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless

from django.conf import settings
from django.test import SimpleTestCase
from PIL import Image

from .external_media.blend_modes import BLEND_MODES, blend_patch, composite_layer
from .external_media.alpha_video import encode_alpha_preview, video_alpha
from .external_media.broll import BrollRenderService
from .external_media.ffmpeg_runner import FFmpegRunner


class BlendModesTests(SimpleTestCase):
    def test_validates_editing_payload(self):
        self.assertEqual(blend_patch({'blend_mode': 'screen', 'opacity': 0}), {'blend_mode': 'screen', 'opacity': 0.0})
        for patch in ({'blend_mode': 'invalid'}, {'opacity': 1.1}, {'opacity': float('nan')}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                blend_patch(patch)

    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg indisponível')
    def test_ffmpeg_matches_reference_rgb_pixels_with_alpha_and_position(self):
        colors = {
            'normal': (180, 60, 30), 'screen': (199, 136, 153), 'multiply': (46, 24, 16),
            'overlay': (92, 48, 57), 'soft-light': (85, 71, 86), 'hard-light': (143, 48, 33),
            'plus-lighter': (245, 160, 170), 'lighten': (180, 100, 140), 'darken': (65, 60, 30),
            'difference': (115, 40, 110), 'color-dodge': (221, 131, 159), 'color-burn': (0, 0, 0),
        }
        base = (65, 100, 140)
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            background, foreground = directory / 'background.png', directory / 'foreground.png'
            Image.new('RGB', (32, 32), base).save(background)
            sprite = Image.new('RGBA', (16, 16), (0, 0, 0, 255))
            sprite.paste((180, 60, 30, 128), (0, 0, 8, 16))
            sprite.save(foreground)
            for name in BLEND_MODES:
                with self.subTest(mode=name):
                    chain = composite_layer('[0:v]', '[1:v]', '[out]', {'blend_mode': name, 'opacity': .5},
                                            "x=8:y=8:format=auto" if name == 'normal' else 'x=8:y=8')
                    frame = subprocess.check_output([
                        settings.FFMPEG_BINARY, '-v', 'error', '-filter_complex_threads', '1',
                        '-i', str(background), '-i', str(foreground), '-filter_complex', ';'.join(chain),
                        '-map', '[out]', '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-',
                    ])
                    image = Image.frombytes('RGB', (32, 32), frame)
                    self.assertEqual(image.getpixel((2, 2)), base)
                    expected = tuple(round(original + (mixed - original) * .25) for original, mixed in zip(base, colors[name]))
                    self.assertTrue(all(abs(a - b) <= 3 for a, b in zip(image.getpixel((10, 10)), expected)),
                                    (image.getpixel((10, 10)), expected))
                    if name in {'screen', 'plus-lighter'}:
                        self.assertEqual(image.getpixel((20, 10)), base)

    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg indisponível')
    def test_video_alpha_proxy_and_stacked_broll_render(self):
        runner = FFmpegRunner()
        binary = settings.FFMPEG_BINARY
        with TemporaryDirectory() as directory:
            root = Path(directory)
            master, particles, source, proxy = [root / name for name in ('master.mp4', 'light.png', 'alpha.mov', 'alpha.webm')]
            sprite = Image.new('RGBA', (160, 96), (0, 0, 0, 0))
            sprite.paste((128, 0, 0, 255), (0, 0, 80, 96))
            sprite.save(particles)
            runner.run([binary, '-y', '-loop', '1', '-i', str(particles), '-t', '1', '-c:v', 'qtrle', str(source)])
            self.assertEqual(video_alpha(runner, source), (True, None))
            encode_alpha_preview(runner, source, proxy, 160)
            self.assertEqual(video_alpha(runner, proxy), (True, 'libvpx-vp9'))
            raw = subprocess.check_output([binary, '-v', 'error', '-c:v', 'libvpx-vp9', '-i', str(proxy),
                                           '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'])
            self.assertEqual(Image.frombytes('RGBA', (160, 96), raw).getpixel((120, 48))[3], 0)
            Image.new('RGB', (160, 96), (90, 90, 90)).save(particles)
            runner.run([binary, '-y', '-loop', '1', '-i', str(particles), '-t', '1', '-pix_fmt', 'yuv420p', str(master)])
            Image.new('RGB', (160, 96), (20, 20, 20)).save(particles)
            layers = [
                ({'start_ms': 0, 'end_ms': 1000, 'blend_mode': 'plus-lighter'}, particles, 'IMAGE'),
                ({'start_ms': 0, 'end_ms': 1000, 'blend_mode': 'screen', 'opacity': .5}, proxy, 'VIDEO'),
            ]
            active = [(item, SimpleNamespace(public_id=index, file=SimpleNamespace(path=str(path)),
                       original_filename=path.name, media_type=kind), index) for index, (item, path, kind) in enumerate(layers)]
            output = root / 'output.mp4'
            BrollRenderService(runner)._render_chunk('test', master, output, active, 0, 1000, 160, 96)
            raw = subprocess.check_output([binary, '-v', 'error', '-i', str(output), '-frames:v', '1',
                                           '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
            image = Image.frombytes('RGB', (160, 96), raw)
            self.assertTrue(all(abs(channel - 110) <= 6 for channel in image.getpixel((120, 48))))
            self.assertTrue(139 <= image.getpixel((40, 48))[0] <= 152, image.getpixel((40, 48)))
