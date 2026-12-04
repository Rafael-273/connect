from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.media_input import RemoteMediaSource
from website.external_media.render_cache import RenderCheckpointCache


class CheckpointBatchIdentityTests(SimpleTestCase):
    def test_repeated_source_hashed_once_per_batch_but_rechecked_next_batch(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.mp4'
            path.write_bytes(b'first')
            cache = RenderCheckpointCache(FFmpegRunner())
            with patch('website.external_media.render_cache.digest_file', wraps=__import__(
                    'website.external_media.render_cache', fromlist=['digest_file']).digest_file) as digest:
                first = cache.identities_for_batch([path] * 8)
                self.assertEqual(digest.call_count, 1)
                self.assertTrue(all(identity == first[0] for identity in first))
                path.write_bytes(b'other')
                second = cache.identities_for_batch([path] * 8)
                self.assertEqual(digest.call_count, 2)
                self.assertNotEqual(first[0], second[0])

    def test_local_replacement_during_batch_is_reidentified(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.mp4'
            path.write_bytes(b'first')
            cache = RenderCheckpointCache(FFmpegRunner())
            original = cache.identity
            def identify(source):
                result = original(source)
                if result['sha256'] and path.read_bytes() == b'first':
                    path.write_bytes(b'replaced-content')
                return result
            with patch.object(cache, 'identity', side_effect=identify) as identity:
                values = cache.identities_for_batch([path, path])
            self.assertNotEqual(values[0], values[1])
            self.assertEqual(identity.call_count, 2)

    def test_remote_metadata_and_checkpoint_keys_cannot_be_conflated(self):
        cache = RenderCheckpointCache(FFmpegRunner())
        first = RemoteMediaSource('https://example.invalid/video', storage_name='a.mp4')
        second = RemoteMediaSource('https://example.invalid/video', storage_name='b.mp4')
        with patch.object(cache, 'identity', side_effect=[{'etag':'a'}, {'etag':'changed'}, {'etag':'b'}]) as identity:
            self.assertEqual(cache.identities_for_batch([first, first, second]),
                             [{'etag':'a'}, {'etag':'changed'}, {'etag':'b'}])
            self.assertEqual(identity.call_count, 3)
