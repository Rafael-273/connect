import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from website.external_media.exceptions import ExternalMediaError
from website.external_media.video_enhancement import OPTION, enhance_video, requested_intensity
from website.test_editor_persistence import EditorFixture


class VideoEnhancementOptionsTests(EditorFixture, TestCase):
    @override_settings(EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED=True)
    def test_approval_records_intensity_and_retry_clears_it(self):
        approve = reverse('external_media_project_preview_approve', args=[self.project.public_id])
        retry = reverse('external_media_project_render', args=[self.project.public_id])
        with patch('website.views.external_media.ExternalMediaProjectRenderView._enqueue') as enqueue:
            result = self.client.post(approve, {OPTION: 30}, content_type='application/json')
            self.assertEqual(result.status_code, 200, result.content)
            self.project.refresh_from_db()
            self.assertEqual(self.project.configuration[OPTION], 30)
            self.assertEqual(self.project.status, self.project.Status.PENDING)
            self.project.status = self.project.Status.ERROR
            self.project.save(update_fields=['status'])
            self.assertEqual(self.client.post(retry).status_code, 302)
            self.project.refresh_from_db()
            self.assertNotIn(OPTION, self.project.configuration)
        self.assertEqual(enqueue.call_count, 2)

    @override_settings(EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED=False)
    def test_approval_rejects_intensity_when_feature_is_off(self):
        approve = reverse('external_media_project_preview_approve', args=[self.project.public_id])
        with patch('website.views.external_media.ExternalMediaProjectRenderView._enqueue') as enqueue:
            result = self.client.post(approve, {OPTION: 30}, content_type='application/json')
        self.assertEqual(result.status_code, 400)
        enqueue.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, self.project.Status.AWAITING_REVIEW)


class MultipartFake:
    def __init__(self):
        self.data = {}
        self.completed = False
        self.aborted = False

    def create_multipart_upload(self, **_):
        return {'UploadId': 'video-upload'}

    def upload_part(self, PartNumber, Body, **_):
        self.data[PartNumber] = Body
        return {'ETag': str(PartNumber)}

    def complete_multipart_upload(self, **_):
        self.completed = True

    def abort_multipart_upload(self, **_):
        self.aborted = True


@override_settings(EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED=True)
class VideoEnhancementStreamingTests(SimpleTestCase):
    def test_intensity_is_an_integer_percentage(self):
        self.assertEqual(requested_intensity({}), 0)
        self.assertEqual(requested_intensity({OPTION: 100}), 100)
        for invalid in (True, '30', None, -1, 101, 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                requested_intensity({OPTION: invalid})

    @skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    @override_settings(FFMPEG_BINARY='ffmpeg', FFPROBE_BINARY='ffprobe', EXTERNAL_MEDIA_FFMPEG_TIMEOUT=15)
    def test_fragmented_upload_preserves_video_clock_and_audio_packets_and_aborts_on_failure(self):
        def read(args):
            return subprocess.check_output(args, text=True)

        def streams(path):
            return json.loads(read([
                'ffprobe', '-v', 'error', '-count_frames',
                '-show_entries', 'stream=codec_type,start_time,duration,nb_read_frames,color_space',
                '-of', 'json', path,
            ]))['streams']

        def first_audio_time(path):
            frames = read([
                'ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_frames',
                '-show_entries', 'frame=pts_time', '-of', 'csv=p=0', path,
            ])
            # FFmpeg 5 exposes the AAC priming frame at negative PTS in fragmented MP4.
            return next(float(pts) for pts in frames.splitlines() if pts and float(pts) >= 0)

        def audio_hash(path):
            packets = subprocess.check_output([
                'ffmpeg', '-v', 'error', '-i', path, '-map', '0:a:0', '-c:a', 'copy', '-f', 'adts', 'pipe:1',
            ])
            return hashlib.sha256(packets).digest()

        with TemporaryDirectory() as directory:
            source = Path(directory) / 'source.mp4'
            destination = Path(directory) / 'encoded.mp4'
            model = Path(directory) / 'model.pb'
            model.touch()
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=30:d=1',
                '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1',
                '-c:v', 'libx264', '-colorspace', 'bt709', '-c:a', 'aac', source,
            ], check=True)

            def apply(frame):
                frame[100] = (frame[100] + 3) % 256
                return frame

            for fail in (False, True):
                with self.subTest(fail=fail):
                    client = MultipartFake()
                    storage = SimpleNamespace(
                        bucket_name='private', location='test',
                        connection=SimpleNamespace(meta=SimpleNamespace(client=client)),
                    )
                    with (
                        override_settings(EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_MODEL=str(model)),
                        patch('website.external_media.video_enhancement.enhancement_slot'),
                        patch('website.external_media.video_enhancement.record'),
                        patch('website.external_media.video_enhancement.LumaEnhancer') as enhancer,
                    ):
                        enhancer.return_value.apply.side_effect = (
                            RuntimeError('inference failed') if fail else apply
                        )
                        args = (SimpleNamespace(run=read), source, destination, 30, 1000, lambda *_: None)
                        if fail:
                            with self.assertRaises(ExternalMediaError):
                                enhance_video(*args, storage=storage, name='video.mp4')
                        else:
                            enhance_video(*args, storage=storage, name='video.mp4',
                                          protected_ranges=[(500, 1000)])
                            self.assertEqual(enhancer.return_value.apply.call_count, 15)

                    self.assertEqual(client.aborted, fail)
                    self.assertEqual(client.completed, not fail)
                    self.assertFalse(destination.exists())
                    if not fail:
                        result = destination.with_name('multipart-result.mp4')
                        result.write_bytes(b''.join(client.data.values()))
                        self.assertEqual(streams(source)[0], streams(result)[0])
                        self.assertEqual(first_audio_time(source), first_audio_time(result))
                        self.assertEqual(audio_hash(source), audio_hash(result))
