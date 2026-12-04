import shutil
import subprocess
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase
from PIL import Image

from website.external_media.broll import BrollRenderService


class BrollFramingFreedomTests(SimpleTestCase):
    def render_frame(self, item):
        ffmpeg = shutil.which(settings.FFMPEG_BINARY)
        if not ffmpeg:
            self.skipTest('FFmpeg unavailable')
        asset = SimpleNamespace(media_type='VIDEO')
        graph = BrollRenderService._broll_filter('[0:v]', '[v]', item, asset, 0, 1000, 200, 100)
        pixels = subprocess.check_output([
            ffmpeg, '-v', 'error', '-filter_complex_threads', '1',
            '-f', 'lavfi', '-i', 'color=red:s=200x100:r=1:d=1,drawbox=x=100:y=0:w=100:h=100:color=blue:t=fill',
            '-filter_complex', graph, '-map', '[v]', '-frames:v', '1',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '1', 'pipe:1',
        ], timeout=30)
        return Image.frombytes('RGB', (200, 100), pixels)

    def test_fullscreen_zoom_exposes_new_source_pixels_and_preserves_old_projects(self):
        item = {'start_ms': 0, 'end_ms': 1000, 'display_mode': 'FULLSCREEN', 'transitions': {},
                'transform': {'x': 0, 'y': .5, 'scale': 2, 'framing_version': 2}}
        left = self.render_frame(item).getpixel((100, 50))
        item['transform']['x'] = 1
        right = self.render_frame(item).getpixel((100, 50))
        self.assertGreater(left[0], 200)
        self.assertGreater(right[2], 200)
        del item['transform']['framing_version']
        old_right = self.render_frame(item).getpixel((50, 50))
        item['transform']['x'] = 0
        old_left = self.render_frame(item).getpixel((50, 50))
        self.assertEqual(old_left, old_right)

    def test_overlay_can_be_wider_than_canvas(self):
        item = {'start_ms': 0, 'end_ms': 1000, 'display_mode': 'OVERLAY',
                'transform': {'x': -.25, 'y': .5, 'scale': 1.5}, 'transitions': {}}
        graph = BrollRenderService._broll_filter('[0:v]', '[v]', item, SimpleNamespace(media_type='VIDEO'), 0, 1000, 200, 100)
        self.assertIn('scale=300:-2', graph)
        self.assertIn('-0.25', BrollRenderService._overlay_filter('[base]', '[v]', '[out]', item, 0, 1000))
