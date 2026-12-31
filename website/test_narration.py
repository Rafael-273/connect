import base64
import json
import math
import os
import struct
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import Mock, patch

import httpx
from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from website.external_media.elevenlabs import ElevenLabs, ElevenLabsError, Speech
from website.external_media.narration import _analyze, generate, narration_policy
from website.external_media.preview import TimelineRevisionService
from website.external_media.services import ExternalMediaProjectPipeline
from website.models.external_media import ExternalMediaProject, ProjectNarration, ProjectSourceProxy, ProxyProfile
from website import test_editor_browser
from website.test_editor_persistence import EditorFixture


VOICE = {
    'id': 'test-voice', 'name': 'Voz brasileira', 'description': 'Voz de teste',
    'gender': 'female', 'languages': ['pt'], 'accents': ['brazilian'],
    'characteristics': ['narration'], 'preview_url': 'https://samples.example.com/test.mp3',
}
MODEL = {
    'id': 'test_model', 'name': 'Modelo de teste', 'fields': {'speed': [.7, 1.2, 1]},
    'max_characters': 1000, 'languages': ['pt'], 'credit_factor': .5, 'expressive': False,
}


def mp3_tone(frequency=660, duration=3):
    return subprocess.run([
        settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi',
        '-i', f'sine=frequency={frequency}:duration={duration}',
        '-c:a', 'libmp3lame', '-f', 'mp3', 'pipe:1',
    ], check=True, capture_output=True, timeout=15).stdout


def fake_provider(audio):
    provider = Mock()
    provider.models.return_value = [MODEL]
    provider.voices.return_value = {'voices': [VOICE], 'next_page': None}
    provider.voice.return_value = VOICE
    provider.voices_by_id.return_value = [VOICE]
    provider.synthesize.return_value = Speech(audio, 'request-1', 9)
    return provider


@override_settings(ELEVENLABS_API_KEY='mock-key')
class ElevenLabsTests(SimpleTestCase):
    def test_timing_response_and_request_accounting(self):
        alignment = {
            'characters': ['O', 'i'], 'character_start_times_seconds': [0, .1],
            'character_end_times_seconds': [.1, .2],
        }

        def respond(request):
            self.assertEqual(request.headers['xi-api-key'], 'mock-key')
            self.assertEqual(request.url.path, '/v1/text-to-speech/test-voice/with-timestamps')
            self.assertEqual(request.url.params['output_format'], 'mp3_44100_128')
            self.assertEqual(json.loads(request.content)['text'], 'Oi')
            return httpx.Response(200, json={
                'audio_base64': base64.b64encode(b'mp3').decode(), 'alignment': alignment,
            }, headers={'character-cost': '2', 'request-id': 'request-1'})

        client = httpx.AsyncClient
        with patch('website.external_media.elevenlabs.httpx.AsyncClient',
                   side_effect=lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)):
            speech = ElevenLabs().synthesize('test-voice', {'model_id': 'eleven_flash_v2_5', 'text': 'Oi'})
        self.assertEqual(speech, Speech(b'mp3', 'request-1', 2, {'alignment': alignment}))

    def test_catalog_is_cached_and_preserves_account_voice_metadata(self):
        payload = {'voices': [{
            'voice_id': VOICE['id'], 'name': VOICE['name'], 'labels': {'language': 'pt', 'accent': 'brazilian'},
            'verified_languages': [{'language': 'pt', 'accent': 'brazilian', 'preview_url': 'https://samples.example.com/pt.mp3'}], 'preview_url': VOICE['preview_url'],
        }], 'has_more': True, 'next_page_token': 'next-token'}
        with patch('website.external_media.elevenlabs.httpx.get', return_value=httpx.Response(200, json=payload)) as get:
            api = ElevenLabs()
            result = api.voices(language='pt', search='vozes-qa')
            self.assertEqual(api.voices(language='pt', search='vozes-qa'), result)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result['next_page'], 'next-token')
        self.assertEqual(result['voices'][0]['accents'], ['brazilian'])
        self.assertEqual(result['voices'][0]['preview_url'], VOICE['preview_url'])
        self.assertEqual(result['voices'][0]['portuguese_preview_url'], 'https://samples.example.com/pt.mp3')

    def test_rate_limit_and_timeout_are_never_retried(self):
        client = httpx.AsyncClient
        for failure, charged, code in ((429, False, 429), ('timeout', True, 504)):
            with self.subTest(failure=failure):
                requests = []

                def respond(request):
                    requests.append(request)
                    if failure == 'timeout':
                        raise httpx.ReadTimeout('timeout')
                    return httpx.Response(failure)

                with patch('website.external_media.elevenlabs.httpx.AsyncClient',
                           side_effect=lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs)):
                    with self.assertRaises(ElevenLabsError) as caught:
                        ElevenLabs().synthesize('test-voice', {'model_id': 'test_model', 'text': 'Oi'})
                self.assertEqual(len(requests), 1)
                self.assertEqual(caught.exception.status, code)
                self.assertEqual(caught.exception.may_have_charged, charged)


class NarrationIntegrationTests(EditorFixture, TestCase):
    def narration_url(self, action, *args):
        return reverse('external_media_narration_' + action, args=[self.project.public_id, *args])

    def request(self, endpoint, data):
        return self.client.post(self.narration_url(endpoint), data, content_type='application/json')

    def generation_payload(self, **kwargs):
        return {
            'request_key': str(uuid.uuid4()), 'script': 'Olá! Uma primeira narração.',
            'voice_id': VOICE['id'], 'model_id': MODEL['id'], 'settings': {'speed': 1},
        } | kwargs

    def saved_version(self, voice_name='Voz brasileira'):
        return self.project.narrations.create(
            created_by=self.member, voice_id=VOICE['id'], voice_name=voice_name, model_id=MODEL['id'],
            script='Roteiro salvo.', characters=13, request_key=uuid.uuid4(),
            status=ProjectNarration.Status.READY, audio_file='qa.mp3', duration_ms=3000,
        )

    @override_settings(
        USE_S3=True,
        STORAGES={'external_media': {
            'BACKEND': 'storages.backends.s3.S3Storage',
            'OPTIONS': {'bucket_name': 'private-test', 'access_key': 'test', 'secret_key': 'test',
                        'region_name': 'us-east-1', 'signature_version': 's3v4'},
        }},
    )
    def test_s3_upload_uses_installed_storage_configuration(self):
        from website.external_media.narration import _store

        narration = self.saved_version()
        with patch('botocore.client.BaseClient._make_api_call', return_value={}) as request:
            name = _store(narration, b'original-mp3')
        operation, parameters = request.call_args.args
        self.assertEqual(operation, 'PutObject')
        self.assertEqual(parameters['Bucket'], 'private-test')
        self.assertEqual(parameters['Key'], name)
        self.assertEqual(parameters['Body'], b'original-mp3')
        self.assertEqual(parameters['ContentType'], 'audio/mpeg')

    @override_settings(ELEVENLABS_API_KEY='mock-key', FFMPEG_BINARY='/missing/ffmpeg')
    def test_missing_ffmpeg_fails_before_contacting_provider(self):
        with patch('website.external_media.narration.ElevenLabs') as provider:
            response = self.request('generate', self.generation_payload())
        self.assertEqual(response.status_code, 503)
        provider.assert_not_called()
        self.assertFalse(self.project.narrations.exists())

    @override_settings(ELEVENLABS_API_KEY='mock-key', USE_S3=True)
    def test_generate_and_replay_saves_the_original_mp3_to_private_s3_once(self):
        audio = mp3_tone()
        provider = fake_provider(audio)
        s3 = Mock(location='private_media', bucket_name='qa-private')
        payload = self.generation_payload()
        with patch('website.external_media.narration.ElevenLabs', return_value=provider), \
                patch('website.external_media.narration.storages.create_storage', return_value=s3):
            first = self.request('generate', payload)
            second = self.request('generate', payload)
            changed_key = self.request('generate', payload | {'request_key': str(uuid.uuid4())})
            changed_text = self.request('generate', payload | {'script': 'Outro roteiro.'})
            version2 = self.request('generate', self.generation_payload(
                group_id=first.json()['version']['group_id'], base_version=first.json()['version']['id'],
            ))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(changed_key.status_code, 409)
        self.assertEqual(changed_text.status_code, 409)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(version2.json()['version']['version'], 2)
        self.assertEqual(provider.synthesize.call_count, 2)
        rows = list(self.project.narrations.order_by('version'))
        self.assertEqual(len(rows), 2)
        result = first.json()['version']
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['actual_credits'], 9)
        self.assertEqual(len(result['waveform']), 180)
        self.assertAlmostEqual(result['duration_ms'], 3000, delta=80)
        self.assertEqual(rows[0].provider_request_id, 'request-1')
        call = s3.connection.meta.client.put_object.call_args_list[0].kwargs
        self.assertEqual(call['Bucket'], 'qa-private')
        self.assertEqual(call['Key'], 'private_media/' + rows[0].audio_file.name)
        self.assertEqual(call['Body'], audio)
        self.assertEqual(call['ContentType'], 'audio/mpeg')
        self.project.refresh_from_db()
        self.assertNotIn('narration_clips', self.project.current_timeline_revision.timeline)
        library = self.client.get(self.narration_url('library'), {'group': rows[0].group_id}).json()
        self.assertEqual([item['version'] for item in library['versions']], [2, 1])

    @override_settings(ELEVENLABS_API_KEY='mock-key', USE_S3=True)
    def test_limits_and_ambiguous_failures_keep_credit_reserved(self):
        provider = fake_provider(b'fake')
        provider.synthesize.side_effect = ElevenLabsError('Tempo esgotado.', 504, may_have_charged=True)
        payload = self.generation_payload()
        with patch('website.external_media.narration.ElevenLabs', return_value=provider), \
                patch('website.external_media.narration._store') as store:
            first = self.request('generate', payload).json()['version']
            self.assertEqual(first['status'], 'failed')
            self.assertEqual(first['error'], 'Tempo esgotado.')
            policy = narration_policy()
            policy.daily_project_credits = 1
            policy.save()
            limited = self.request('generate', self.generation_payload(script='Outro roteiro extenso.'))
            replay = self.request('generate', payload).json()['version']
            self.assertEqual(first, replay)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(provider.synthesize.call_count, 1)
        store.assert_not_called()
        self.assertGreater(self.project.narrations.get().reserved_credits, 0)

    @override_settings(ELEVENLABS_API_KEY='mock-key', USE_S3=True)
    def test_in_flight_request_is_visible_and_rejects_parallel_generation(self):
        provider = fake_provider(b'fake')
        payload = self.generation_payload()

        def while_processing(*_):
            status = self.client.get(self.narration_url('library'), {'request_key': payload['request_key']})
            self.assertEqual(status.json()['version']['status'], 'processing')
            self.assertEqual(self.request('generate', payload).status_code, 202)
            parallel = self.request('generate', self.generation_payload(script='Segundo roteiro simultâneo.'))
            self.assertEqual(parallel.status_code, 429)
            raise ElevenLabsError('Limite do plano.', 429)

        provider.synthesize.side_effect = while_processing
        with patch('website.external_media.narration.ElevenLabs', return_value=provider):
            failed = self.request('generate', payload).json()['version']
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(provider.synthesize.call_count, 1)
        self.assertEqual(self.project.narrations.get().reserved_credits, 0)

    def test_script_edits_use_text_service(self):
        with patch('website.views.narration.get_ai_service') as service:
            service.return_value.generate_text.return_value = 'Roteiro corrigido.'
            response = self.request('script', {
                'action': 'grammar', 'script': 'Meu roteirro.', 'tone': 'Natural', 'seconds': 30,
            })
        self.assertEqual(response.json(), {'script': 'Roteiro corrigido.'})
        self.assertIn('Meu roteirro', service.return_value.generate_text.call_args.args[0])

    def test_script_failure_distinguishes_missing_configuration_and_provider_quota(self):
        from openai import RateLimitError

        from website.ai.exceptions import AIConfigurationError, AIServiceError

        request = httpx.Request('POST', 'https://api.openai.com/v1/responses')
        cause = RateLimitError(
            'private provider detail', response=httpx.Response(429, request=request),
            body={'code': 'insufficient_quota'},
        )
        quota_failure = AIServiceError('Não foi possível gerar a resposta de IA.')
        quota_failure.__cause__ = cause
        for failure, code in [
            (AIConfigurationError('missing key'), 'configuration'),
            (quota_failure, 'insufficient_quota'),
        ]:
            with self.subTest(code=code), patch('website.views.narration.get_ai_service') as service:
                service.return_value.generate_text.side_effect = failure
                with self.assertLogs('website.views.narration', level='WARNING') as logs:
                    response = self.request('script', {
                        'action': 'generate', 'context': 'Roteiro confidencial', 'seconds': 30,
                    })
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['code'], code)
                self.assertIn(code, logs.output[0])
                self.assertNotIn('Roteiro confidencial', logs.output[0])
                self.assertNotIn('private provider detail', logs.output[0])

    def test_narration_sets_the_duration_of_a_timeline_without_video(self):
        self.project = ExternalMediaProject.objects.create(
            name='Edição com narração', free_preset=self.preset, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        voice = self.saved_version()
        response = self.request('timeline', {
            'action': 'add', 'narration_id': str(voice.public_id), 'start_ms': 0,
        })
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        timeline = result['timeline']
        self.assertFalse(timeline['clips'])
        self.assertEqual(timeline['sequence']['duration_ms'], voice.duration_ms)
        self.assertEqual(timeline['narration_clips'][0]['end_ms'], voice.duration_ms)

        edited = self.request('timeline', {
            'action': 'update', 'clip_id': result['narration_clip_id'], 'start_ms': 500, 'end_ms': 3500,
        })
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual(edited.json()['timeline']['sequence']['duration_ms'], 3500)

        deleted = self.request('timeline', {'action': 'delete', 'clip_id': result['narration_clip_id']})
        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertEqual(deleted.json()['timeline']['sequence']['duration_ms'], 0)
        self.assertTrue(self.project.narrations.filter(pk=voice.pk).exists())

    def test_timeline_edits_replacement_undo_and_reopen_preserve_other_clips(self):
        first, second = self.saved_version(), self.saved_version('Nova voz')
        add = self.request('timeline', {'action': 'add', 'narration_id': str(first.public_id), 'start_ms': 1000}).json()
        clip_id = add['narration_clip_id']
        self.assertEqual(add['timeline']['narration_clips'][0]['start_ms'], 1000)
        self.assertEqual(add['timeline']['narration_clips'][0]['url'], self.narration_url('audio', first.public_id))
        update = self.request('timeline', {
            'action': 'update', 'clip_id': clip_id, 'start_ms': 2000, 'end_ms': 3800, 'source_in_ms': 200,
            'volume': .4, 'fade_in_ms': 250, 'fade_out_ms': 350, 'muted': True,
        })
        self.assertEqual(update.status_code, 200)
        duplicate = self.request('timeline', {'action': 'duplicate', 'clip_id': clip_id}).json()['narration_clip_id']
        split = self.request('timeline', {'action': 'split', 'clip_id': duplicate, 'at_ms': 3000}).json()
        self.assertEqual(split['timeline']['narration_clips'][-1]['source_in_ms'], 1200)
        replace = self.request('timeline', {
            'action': 'replace', 'clip_id': clip_id, 'narration_id': str(second.public_id),
        }).json()['timeline']['narration_clips']
        self.assertEqual([item['narration_id'] for item in replace], [str(second.public_id), str(first.public_id), str(first.public_id)])
        self.assertEqual((replace[0]['start_ms'], replace[0]['volume'], replace[0]['fade_out_ms'], replace[0]['muted']), (2000, .4, 350, True))
        for action, expected in [('undo', first), ('redo', second)]:
            path = reverse('external_media_project_preview_' + action, args=[self.project.public_id])
            result = self.client.post(path, '{}', content_type='application/json')
            self.assertEqual(result.json()['timeline']['narration_clips'][0]['narration_id'], str(expected.public_id))
        self.assertEqual(self.request('timeline', {'action': 'delete', 'clip_id': clip_id}).status_code, 200)
        editor = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertEqual(len(editor.context['timeline']['narration_clips']), 2)
        self.assertEqual(self.project.narrations.count(), 2)

    def test_project_permission_and_audio_range(self):
        version = self.saved_version()
        version.waveform = [.1, .8, .2]
        version.save(update_fields=['waveform'])
        version.audio_file.save('fixture.mp3', ContentFile(b'0123456789'))
        other = ExternalMediaProject.objects.create(
            name='Outro projeto', template_version=self.project.template_version, created_by=self.member,
        )
        wrong_url = reverse('external_media_narration_audio', args=[other.public_id, version.public_id])
        self.assertEqual(self.client.get(wrong_url).status_code, 404)
        self.assertEqual(self.client.get(wrong_url, {'waveform': '1'}).status_code, 404)
        waveform = self.client.get(self.narration_url('audio', version.public_id), {'waveform': '1'})
        self.assertEqual(waveform.json(), {'schema': 'connect.waveform.v1', 'peaks': [.1, .8, .2], 'durationMs': 3000})
        response = self.client.get(self.narration_url('audio', version.public_id), HTTP_RANGE='bytes=2-5')
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b''.join(response.streaming_content), b'2345')
        self.member.ministry_memberships.update(is_active=False)
        self.assertEqual(self.client.get(self.narration_url('library')).status_code, 302)

    def test_ffmpeg_renders_approved_positions_offsets_gain_fades_and_mute(self):
        source = mp3_tone()
        voice = self.saved_version()
        voice.duration_ms, voice.waveform = _analyze(source)
        voice.audio_file.save('fixture.mp3', ContentFile(source))
        clip_id = self.request('timeline', {
            'action': 'add', 'narration_id': str(voice.public_id), 'start_ms': 1000,
        }).json()['narration_clip_id']
        self.request('timeline', {
            'action': 'update', 'clip_id': clip_id, 'end_ms': 3000, 'source_in_ms': 500,
            'volume': .5, 'fade_in_ms': 400, 'fade_out_ms': 400,
        })
        duplicate = self.request('timeline', {'action': 'duplicate', 'clip_id': clip_id}).json()['narration_clip_id']
        self.request('timeline', {
            'action': 'update', 'clip_id': duplicate, 'start_ms': 3300, 'end_ms': 3900, 'muted': True,
        })
        self.project.refresh_from_db()
        approved = TimelineRevisionService.approve(self.project, self.member)
        self.project.refresh_from_db()
        self.assertEqual(self.project.approved_timeline_revision_id, approved.pk)
        timeline = approved.timeline
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / 'base.mp4'
            subprocess.run([
                settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:r=25:d=4',
                '-f', 'lavfi', '-i', 'sine=frequency=330:duration=4', '-c:v', 'libx264',
                '-c:a', 'aac', '-shortest', str(video),
            ], check=True, timeout=15)
            output = ExternalMediaProjectPipeline()._mix_narrations(self.project, timeline, video, root)
            raw = subprocess.run([
                settings.FFMPEG_BINARY, '-v', 'error', '-i', str(output), '-vn', '-ac', '1', '-ar', '8000',
                '-f', 's16le', 'pipe:1',
            ], check=True, capture_output=True, timeout=15).stdout
        samples = [value for (value,) in struct.iter_unpack('<h', raw)]

        def amplitude(start, frequency):
            segment = samples[round(start * 8000):round((start + .1) * 8000)]
            angles = (2 * math.pi * index * frequency / 8000 for index in range(len(segment)))
            return abs(sum(sample * complex(math.cos(angle), math.sin(angle))
                           for sample, angle in zip(segment, angles))) / len(segment)

        peak = amplitude(1.6, 660)
        self.assertGreater(peak, 300)
        self.assertLess(amplitude(.5, 660), peak * .04)
        self.assertLess(amplitude(1.04, 660), peak * .4)
        self.assertLess(amplitude(2.85, 660), peak * .4)
        self.assertLess(amplitude(3.5, 660), peak * .04)
        self.assertGreater(amplitude(3.5, 330), 900)
        self.assertAlmostEqual(len(samples) / 8000, 4, delta=.05)


@override_settings(ELEVENLABS_API_KEY='mock-key', USE_S3=True)
class NarrationConcurrencyTests(EditorFixture, TransactionTestCase):
    def test_parallel_same_key_reserves_exactly_one_provider_call(self):
        if connection.vendor != 'postgresql':
            self.skipTest('This check needs PostgreSQL row locks.')
        narration_policy()
        provider = fake_provider(mp3_tone(duration=.5))
        catalog = Barrier(2)
        reserved = Event()
        release = Event()
        payload = {
            'request_key': str(uuid.uuid4()), 'script': 'Solicitação concorrente.',
            'voice_id': VOICE['id'], 'model_id': MODEL['id'],
        }

        def models():
            catalog.wait(timeout=5)
            return [MODEL]

        def synthesize(*_):
            reserved.set()
            if not release.wait(5):
                raise AssertionError('The duplicate did not return while synthesis was in flight.')
            return Speech(b'mp3', 'request-id', 8)

        def request():
            close_old_connections()
            try:
                item = generate(self.project, self.member, payload)
                if item.status == ProjectNarration.Status.PROCESSING:
                    release.set()
                return item.status, item.public_id
            finally:
                close_old_connections()

        provider.models.side_effect = models
        provider.synthesize.side_effect = synthesize
        with patch('website.external_media.narration.ElevenLabs', return_value=provider), \
                patch('website.external_media.narration._analyze', return_value=(500, [.5])), \
                patch('website.external_media.narration._store', return_value='test.mp3'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(request) for _ in range(2)]
                self.assertTrue(reserved.wait(5))
                results = [future.result(timeout=8) for future in futures]
        self.assertEqual({status for status, _ in results}, {'processing', 'ready'})
        self.assertEqual(len({reference for _, reference in results}), 1)
        self.assertEqual(self.project.narrations.count(), 1)
        self.assertEqual(provider.synthesize.call_count, 1)


# Use the existing opt-in live-browser fixture without inheriting its test cases.
@skipUnless(os.environ.get('FILADELFIA_PLAYWRIGHT_MODULE'), 'Set FILADELFIA_PLAYWRIGHT_MODULE to run Chrome checks')
@override_settings(ELEVENLABS_API_KEY='mock-key', USE_S3=True)
class NarrationBrowserTests(EditorFixture, StaticLiveServerTestCase):
    browser_check = test_editor_browser.EditorBrowserTests.browser_check

    def test_desktop_and_mobile_narration_editor(self):
        audio = mp3_tone(duration=1.6)
        provider = fake_provider(audio)
        source_id = self.project.current_timeline_revision.source_manifest['sources'][0]['id']
        self.project.source_proxies.create(
            source_id=source_id, profile=ProxyProfile.objects.create(code='qa-narration', name='QA narration'),
            proxy_file='qa-video.mp4', status=ProjectSourceProxy.Status.READY, duration_ms=10000,
        )
        data = subprocess.run([
            settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x90:r=30:d=10',
            '-f', 'lavfi', '-i', 'sine=frequency=330:duration=10', '-c:v', 'libx264', '-c:a', 'aac',
            '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1',
        ], check=True, capture_output=True, timeout=15).stdout

        def synthesize(*_):
            time.sleep(2.4)
            return Speech(audio, 'browser-request', 9)

        def save_file(narration, data):
            narration.audio_file.save('speech.mp3', ContentFile(data), save=False)
            return narration.audio_file.name

        provider.synthesize.side_effect = synthesize
        with patch('website.external_media.narration.ElevenLabs', return_value=provider), \
                patch('website.views.narration.ElevenLabs', return_value=provider), \
                patch('website.external_media.narration._store', side_effect=save_file), \
                patch('website.views.narration.get_ai_service') as ai:
            ai.return_value.generate_text.return_value = 'Este é o roteiro revisado com IA.'
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'source.mp4'
                source.write_bytes(data)
                self.browser_check('editor_narration.browser.cjs', {
                    'FILADELFIA_QA_SAMPLE': base64.b64encode(audio).decode(),
                    'FILADELFIA_QA_VIDEO': str(source),
                })
        self.assertEqual(provider.synthesize.call_count, 1)
