from pathlib import Path
import shutil
import wave
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import skipUnless
from unittest.mock import Mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from website.external_media.caption_audio import CaptionAudioExtractor
from website.external_media.exceptions import ExternalMediaError
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.audio_noise import AudioNoiseAnalysisService
from website.external_media.background_voice import BackgroundVoiceRemovalService
from website.external_media.media_input import (
    LocalMediaInput,
    RemoteMediaSource,
    S3MediaInput,
    media_input_factory,
)
from website.external_media.services import AssemblySource, VideoAssemblyService


class CaptionAudioExtractionTests(SimpleTestCase):
    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'Requires FFmpeg')
    @override_settings(FFPROBE_BINARY='/missing/ffprobe', USE_S3=True)
    def test_remote_seek_failure_falls_back_to_one_local_copy_and_skips_empty_cut(self):
        class Denied(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(403)

            def log_message(self, *_args):
                pass

        with TemporaryDirectory() as directory, ThreadingHTTPServer(('127.0.0.1', 0), Denied) as server:
            server_thread = Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            try:
                workdir = Path(directory)
                original = workdir / 'original.wav'
                with wave.open(str(original), 'wb') as audio:
                    audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    audio.writeframes(b'\0\0' * 8000 + b'\x01\0' * 24000)
                extractor = CaptionAudioExtractor(workdir)
                extractor.storage.ffmpeg_input = Mock(return_value=RemoteMediaSource(
                    f'http://127.0.0.1:{server.server_port}/original.wav',
                ))
                extractor.storage.copy_to_local = Mock(side_effect=lambda _field, destination, **_kw: shutil.copyfile(original, destination))
                field = SimpleNamespace(storage=object(), name='original.wav')
                chunks = extractor.extract(field, workdir, 500, 600)
                self.assertEqual(len(chunks), 1)
                self.assertGreater(chunks[0].path.stat().st_size, 0)
                self.assertEqual(extractor.extract(field, workdir, 0, 400), [])
                self.assertEqual(extractor.extract(field, workdir, 2500, 600), [])
                self.assertEqual(extractor.storage.copy_to_local.call_count, 1)
                extractor.cached_source = None
                extractor.storage.ffmpeg_input.reset_mock()
                self.assertEqual(len(extractor.extract(field, workdir, 500, 600, prefer_local=True)), 1)
                extractor.storage.ffmpeg_input.assert_not_called()
            finally:
                server.shutdown()
                server_thread.join()

    @override_settings(EXTERNAL_MEDIA_AUDIO_CHUNK_SECONDS=1)
    def test_silent_wav_chunk_is_skipped_without_shifting_the_file_clock(self):
        with TemporaryDirectory() as directory:
            workdir = Path(directory)
            source = workdir / 'clip.wav'
            with wave.open(str(source), 'wb') as audio:
                audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                audio.writeframes(b'\0\0' * 16000 + b'\x01\0' * 8000)
            [chunk] = CaptionAudioExtractor._wav_chunks(source, workdir)
            self.assertEqual(chunk.offset_ms, 1000)
            with wave.open(str(chunk.path), 'rb') as audio:
                self.assertEqual(audio.getnframes(), 8000)


class MediaInputTests(SimpleTestCase):
    @staticmethod
    def s3_field(size=15 * 1024 ** 3):
        client = Mock()
        client.generate_presigned_url.return_value = (
            'https://bucket.s3.amazonaws.com/private_media/video.mp4'
            '?X-Amz-Credential=temporary&X-Amz-Signature=secret'
        )
        storage = SimpleNamespace(
            location='private_media',
            bucket_name='bucket',
            connection=SimpleNamespace(meta=SimpleNamespace(client=client)),
        )
        field = SimpleNamespace(
            name='external_media/video.mp4',
            size=size,
            storage=storage,
            open=Mock(),
        )
        return field, client

    @override_settings(USE_S3=True, EXTERNAL_MEDIA_S3_URL_EXPIRATION_SECONDS=86400)
    def test_s3_factory_returns_short_lived_remote_ffmpeg_input(self):
        field, client = self.s3_field()

        media_input = media_input_factory(field)
        source = media_input.get_ffmpeg_input()

        self.assertIsInstance(media_input, S3MediaInput)
        self.assertIsInstance(source, RemoteMediaSource)
        self.assertEqual(source.size_bytes, 15 * 1024 ** 3)
        field.open.assert_not_called()
        client.generate_presigned_url.assert_called_once_with(
            'get_object',
            Params={
                'Bucket': 'bucket',
                'Key': 'private_media/external_media/video.mp4',
            },
            ExpiresIn=86400,
        )

    @override_settings(
        USE_S3=True,
        EXTERNAL_MEDIA_STREAMING_WORKSPACE_ESTIMATE_MB=512,
        EXTERNAL_MEDIA_WORKSPACE_SAFETY_FACTOR=1,
    )
    def test_s3_workspace_estimate_does_not_scale_with_original_size(self):
        small, _ = self.s3_field(size=10 * 1024 ** 2)
        large, _ = self.s3_field(size=15 * 1024 ** 3)

        self.assertEqual(
            media_input_factory(small).workspace_estimate(),
            media_input_factory(large).workspace_estimate(),
        )
        self.assertEqual(media_input_factory(large).workspace_estimate(), 512 * 1024 ** 2)

    @override_settings(USE_S3=True, EXTERNAL_MEDIA_REMOTE_MATERIALIZE_MAX_MB=256)
    def test_large_s3_fallback_is_explicitly_rejected(self):
        field, _ = self.s3_field()

        with TemporaryDirectory() as root, self.assertRaisesRegex(
            ExternalMediaError, 'materialização local',
        ):
            media_input_factory(field).materialize(Path(root) / 'video.mp4')
        field.open.assert_not_called()

    @override_settings(USE_S3=False)
    def test_local_factory_keeps_filesystem_path(self):
        field = SimpleNamespace(name='video.mp4', path='/media/video.mp4', size=10)

        media_input = media_input_factory(field)

        self.assertIsInstance(media_input, LocalMediaInput)
        self.assertEqual(media_input.get_ffmpeg_input(), Path('/media/video.mp4'))

    def test_ffmpeg_diagnostics_redact_presigned_query(self):
        value = (
            "failed https://bucket.s3.amazonaws.com/private/video.mp4"
            "?X-Amz-Credential=key&X-Amz-Signature=secret"
        )

        redacted = FFmpegRunner.redact_sensitive_urls(value)

        self.assertNotIn('secret', redacted)
        self.assertNotIn('Credential=key', redacted)
        self.assertIn('[REDACTED]', redacted)

    def test_ffmpeg_input_keeps_remote_observability_metadata(self):
        remote = RemoteMediaSource(
            'https://bucket/video.mp4?X-Amz-Signature=secret',
            size_bytes=15 * 1024 ** 3,
        )

        self.assertIs(FFmpegRunner.input_arg(remote), remote)
        self.assertEqual(FFmpegRunner.input_arg(Path('/tmp/video.mp4')), '/tmp/video.mp4')

    def test_noise_analysis_uses_workspace_for_remote_input(self):
        remote = RemoteMediaSource('https://bucket/video.mp4?X-Amz-Signature=secret')
        with TemporaryDirectory() as root:
            wav_path = AudioNoiseAnalysisService._analysis_wav_path(remote, root)

        self.assertEqual(wav_path, Path(root) / 'noise-analysis.wav')
        with self.assertRaisesRegex(ExternalMediaError, 'workspace temporário'):
            AudioNoiseAnalysisService._analysis_wav_path(remote)

    def test_background_voice_analysis_uses_workspace_for_remote_input(self):
        remote = RemoteMediaSource('https://bucket/video.mp4?X-Amz-Signature=secret')
        with TemporaryDirectory() as root:
            wav_path = BackgroundVoiceRemovalService._analysis_wav_path(remote, root)

        self.assertEqual(wav_path, Path(root) / 'quiet-voice.wav')
        with self.assertRaisesRegex(ExternalMediaError, 'workspace temporário'):
            BackgroundVoiceRemovalService._analysis_wav_path(remote)

    @override_settings(USE_S3=True, EXTERNAL_MEDIA_ASSEMBLY_WORKERS=2)
    def test_s3_assembly_stages_each_normalized_clip_before_the_next(self):
        runner = Mock()
        storage = Mock()
        normalized_on_disk = []

        def normalize(**job):
            # The previous output must already have left scratch before the next
            # large source starts encoding.
            self.assertFalse(any(path.exists() for path in normalized_on_disk))
            job['destination'].write_bytes(b'normalized')
            normalized_on_disk.append(job['destination'])

        staged_index = 0

        def stage(path, _namespace):
            nonlocal staged_index
            size = path.stat().st_size
            path.unlink()
            name = f'external_media/tmp/part-{staged_index}.mp4'
            staged_index += 1
            return RemoteMediaSource(
                f'https://bucket/part-{staged_index}.mp4?X-Amz-Signature=secret',
                storage_name=name,
                size_bytes=size,
            ), name

        storage.stage_temporary.side_effect = stage
        with TemporaryDirectory() as root:
            workdir = Path(root)
            service = VideoAssemblyService(runner=runner, storage=storage)
            service._effective_duration_ms = Mock(return_value=1000)
            service._normalize = Mock(side_effect=normalize)
            serializer = Mock(return_value={})
            service._serialize_reframe_plan = serializer

            def delete_temporary(name):
                if name.startswith('external_media/tmp/proxy-'):
                    # A proxy is only safe to delete after its reframe plan
                    # captured its dimensions.
                    self.assertTrue(serializer.called)

            storage.delete_temporary.side_effect = delete_temporary
            service.assemble(
                [
                    AssemblySource(
                        RemoteMediaSource('https://bucket/a?X-Amz-Signature=a'),
                        temporary_storage_name='external_media/tmp/proxy-a.mp4',
                    ),
                    AssemblySource(
                        RemoteMediaSource('https://bucket/b?X-Amz-Signature=b'),
                        temporary_storage_name='external_media/tmp/proxy-b.mp4',
                    ),
                ],
                workdir / 'output.mp4',
                SimpleNamespace(width=1920, height=1080),
                workdir,
                auto_reframe_config={'priority': 'face'},
            )

        self.assertEqual(storage.stage_temporary.call_count, 2)
        self.assertEqual(storage.delete_temporary.call_count, 4)
        self.assertEqual(serializer.call_count, 2)

    @override_settings(USE_S3=True, EXTERNAL_MEDIA_ASSEMBLY_WORKERS=1)
    def test_s3_assembly_does_not_stage_output_when_reframe_serialization_fails(self):
        runner = Mock()
        storage = Mock()

        def normalize(**job):
            job['destination'].write_bytes(b'normalized')
            return Mock()

        def stage(path, namespace):
            path.unlink()
            name = f'external_media/tmp/{namespace}.mp4'
            return RemoteMediaSource(
                f'https://bucket/object.mp4?X-Amz-Signature=secret',
                storage_name=name,
            ), name

        storage.stage_temporary.side_effect = stage
        with TemporaryDirectory() as root:
            workdir = Path(root)
            service = VideoAssemblyService(runner=runner, storage=storage)
            service._effective_duration_ms = Mock(return_value=1000)
            service._normalize = Mock(side_effect=normalize)
            service._serialize_reframe_plan = Mock(side_effect=ExternalMediaError('falha'))

            with self.assertRaisesRegex(ExternalMediaError, 'falha'):
                service.assemble(
                    [
                        AssemblySource(RemoteMediaSource('https://bucket/a?X-Amz-Signature=a')),
                        AssemblySource(RemoteMediaSource('https://bucket/b?X-Amz-Signature=b')),
                    ],
                    workdir / 'output.mp4',
                    SimpleNamespace(width=1920, height=1080),
                    workdir,
                    auto_reframe_config={'priority': 'face'},
                )

        self.assertEqual(storage.stage_temporary.call_count, 0)
        self.assertEqual(storage.delete_temporary.call_count, 0)
