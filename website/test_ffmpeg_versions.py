from unittest.mock import patch
from django.test import SimpleTestCase, override_settings
from website.external_media.ffmpeg_versions import _first_line, local_ffmpeg_versions


class BinaryVersionTests(SimpleTestCase):
    def tearDown(self):
        _first_line.cache_clear()

    @override_settings(FFMPEG_BINARY='binary-a', FFPROBE_BINARY='binary-b')
    def test_reports_each_local_binary_and_handles_unavailable(self):
        with patch('website.external_media.ffmpeg_versions.subprocess.run') as runner:
            runner.side_effect = [type('Result', (), {'stdout': 'ffmpeg version 5.1.9\nother'})(), FileNotFoundError()]
            self.assertEqual(local_ffmpeg_versions(), {'ffmpeg': 'ffmpeg version 5.1.9', 'ffprobe': 'indisponível'})
