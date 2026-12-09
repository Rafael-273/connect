import json
import io
import subprocess
import wave
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from website.external_media.youtube_import import download_audio, extract, run
from website.models.external_media import YouTubeAudioImport
from website.test_editor_persistence import EditorFixture
from website.views.youtube_audio import dispatch


class YouTubeExtractorTests(SimpleTestCase):
    def test_failed_extractor_logs_diagnostic_without_urls(self):
        failure = subprocess.CalledProcessError(1, ['yt-dlp'], stderr=(
            b'ERROR: Sign in to confirm you are not a bot. '
            b'https://example.com/path?token=secret\n'
        ))
        with patch('website.external_media.youtube_import.importlib.util.find_spec', return_value=True), \
             patch('website.external_media.youtube_import.shutil.which', return_value='/usr/bin/node'), \
             patch('website.external_media.youtube_import.subprocess.run', side_effect=failure), \
             self.assertLogs('website.external_media.youtube_import', level='ERROR') as logs:
            with self.assertRaises(subprocess.CalledProcessError):
                extract('abcDEF123_-')
        self.assertIn('Sign in to confirm', logs.output[0])
        self.assertNotIn('secret', logs.output[0])
        self.assertNotIn('https://', logs.output[0])


class YouTubeImportTests(EditorFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse('external_media_youtube_audio', args=[self.project.public_id])

    def post_json(self, data):
        return self.client.post(self.url, json.dumps(data), content_type='application/json')

    @override_settings(RENDER_WORKFLOW_ENABLED=False)
    def test_consult_confirm_and_dispatch(self):
        with patch('website.external_media.tasks.youtube_audio.delay') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.post_json({'url': 'https://youtu.be/abcDEF123_-'})
            self.assertEqual(response.status_code, 202)
            job = YouTubeAudioImport.objects.get()
            enqueue.assert_called_once_with(job.pk, 'info')
            self.assertEqual(self.post_json({'action': 'confirm', 'id': job.pk, 'authorized': False}).status_code, 400)
            job.status = 'awaiting_confirmation'
            job.save()
            with self.captureOnCommitCallbacks(execute=True):
                response = self.post_json({'action': 'confirm', 'id': job.pk, 'authorized': True})
            self.assertEqual(response.status_code, 202)
            enqueue.assert_called_with(job.pk, 'import')
            self.assertEqual(self.client.get(self.url).json()['imports'][0]['status'], 'queued_import')

    def test_worker_info_and_failure(self):
        job = YouTubeAudioImport.objects.create(project=self.project, member=self.member, video_id='abcDEF123_-', status='queued_info')
        with patch('website.external_media.youtube_import.extract', return_value=({'title': 'Teste'}, {})):
            run(job.pk, 'info')
        job.refresh_from_db()
        self.assertEqual(job.status, 'awaiting_confirmation')
        self.assertEqual(job.metadata['title'], 'Teste')
        job.status = 'queued_import'
        job.save()
        with patch('website.external_media.youtube_import.extract', side_effect=ValueError('private')):
            run(job.pk, 'import')
        job.refresh_from_db()
        self.assertEqual(job.status, 'error')
        self.assertNotIn('private', job.error)

    def test_worker_reports_youtube_verification(self):
        job = YouTubeAudioImport.objects.create(project=self.project, member=self.member, video_id='abcDEF123_-', status='queued_info')
        failure = subprocess.CalledProcessError(1, ['yt-dlp'], stderr=b'ERROR: Sign in to confirm you are not a bot')
        with patch('website.external_media.youtube_import.extract', side_effect=failure):
            run(job.pk, 'info')
        job.refresh_from_db()
        self.assertEqual(job.status, 'error')
        self.assertIn('verificação de acesso', job.error)

    def test_download_rejects_untrusted_hosts(self):
        for url in ('http://r.googlevideo.com/a', 'https://googlevideo.com.evil.test/a', 'https://127.0.0.1/a'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                download_audio(url, '/tmp/unused-youtube-audio')

    @override_settings(RENDER_WORKFLOW_ENABLED=True)
    def test_render_dispatch_uses_existing_workflow(self):
        with patch('website.external_media.render_workflow.enqueue_video_work') as enqueue:
            dispatch(42, 'info')
            dispatch(42, 'import')
        self.assertEqual([call.args for call in enqueue.call_args_list], [('youtube-info', 42), ('youtube-import', 42)])

    @override_settings(EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0)
    def test_import_saves_processed_audio_to_music_library(self):
        job = YouTubeAudioImport.objects.create(project=self.project, member=self.member, video_id='abcDEF123_-', status='queued_import')
        metadata = {'id': job.video_id, 'title': 'Áudio de teste', 'channel': 'Canal', 'duration_seconds': 1}
        info = {'formats': [{'vcodec': 'none', 'acodec': 'aac', 'protocol': 'https', 'url': 'https://test.googlevideo.com/audio'}]}
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b'\x00\x00' * 8000)
        def fake_download(url, path):
            path.write_bytes(buffer.getvalue())
            return len(buffer.getvalue())
        with patch('website.external_media.youtube_import.extract', return_value=(metadata, info)), \
             patch('website.external_media.youtube_import.download_audio', side_effect=fake_download):
            run(job.pk, 'import')
        job.refresh_from_db()
        self.assertEqual(job.status, 'ready', job.error)
        self.assertTrue(job.track.audio_file.storage.exists(job.track.audio_file.name))
        self.assertEqual(job.metadata['source'], 'youtube')
