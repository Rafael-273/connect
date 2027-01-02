import io
import json
import shutil
import uuid
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.cache import caches
from django.core.files import File
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image
from redis.exceptions import ConnectionError as RedisConnectionError

from .external_media.broll import BrollRenderService
from .external_media.canonical import SourceManifestBuilder
from .external_media.ffmpeg_runner import FFmpegRunner
from .external_media.preview import TimelineRevisionService
from .external_media.services import ExternalMediaProjectPipeline
from .external_media.stock.cache import StockCache
from .external_media.stock.imports import download, public_address, run_import
from .external_media.stock.providers import Coverr, Pexels, Pixabay, StockError, stock_cache
from .external_media.stock.search import Search, _ticket, search_media
from .models.external_media import StockBlockedTerm, StockImport, StockMedia
from .test_editor_persistence import EditorFixture


def stock_hit(provider, index, kind='video'):
    if provider == 'pixabay':
        base = {'id': index, 'pageURL': f'https://pixabay.com/{kind}/{index}/',
                'tags': f'Montanhas {index}', 'user': 'Autor'}
        if kind == 'image':
            return {**base, 'imageWidth': 1920, 'imageHeight': 1080,
                    'previewURL': 'https://cdn.pixabay.com/photo/fixture.jpg',
                    'largeImageURL': 'https://cdn.pixabay.com/photo/fixture-large.jpg'}
        return {**base, 'duration': 8, 'videos': {'medium': {
            'url': 'https://cdn.pixabay.com/video/fixture.mp4', 'width': 1920, 'height': 1080, 'size': 26000,
            'thumbnail': 'https://cdn.pixabay.com/video/fixture.jpg',
        }}}
    if provider == 'coverr':
        return {'id': f'c{index}', 'slug': f'clouds-{index}', 'title': f'Clouds {index}',
                'tags': ['clouds'], 'description': 'Mountain scenery', 'max_width': 1920,
                'max_height': 1080, 'duration': 8, 'poster': 'https://storage.coverr.co/p/fixture',
                'urls': {'mp4_preview': 'https://storage.coverr.co/videos/fixture/preview',
                         'mp4_download': 'https://storage.coverr.co/videos/fixture/download'}}
    return {'id': index, 'url': f'https://www.pexels.com/video/sky-{index}/', 'width': 1920, 'height': 1080,
            'duration': 8, 'image': 'https://images.pexels.com/videos/fixture.jpeg',
            'video_files': [{'link': 'https://videos.pexels.com/video-files/fixture.mp4', 'file_type': 'video/mp4',
                             'width': 1920, 'height': 1080}]}


def search_fixture(adapter, query, kind, filters, page):
    # Repeat the boundary ID on page two to exercise canonical deduplication.
    first = 1 if page == 1 else 20
    items = [stock_hit(adapter.code, index, kind) for index in range(first, first + 20)]
    return adapter.normalize_list(items, kind), page < 2


class StockSearchTests(TestCase):
    def setUp(self):
        stock_cache().clear()

    @override_settings(PIXABAY_API_KEY='pixabay-test', COVERR_API_KEY='coverr-test', PEXELS_API_KEY='')
    def test_balanced_two_providers_cached_pages_and_no_repeats(self):
        search = Search.parse({'q': 'Natureza'})
        with patch.multiple(Pixabay, search=search_fixture), patch.multiple(Coverr, search=search_fixture):
            first = search_media(search, member_id=1)
            second = search_media(search, member_id=1, cursor=first['next_cursor'])
            third = search_media(search, member_id=1, cursor=second['next_cursor'])
        self.assertEqual(Counter(item['provider'] for item in first['items']), {'pixabay': 8, 'coverr': 7})
        self.assertEqual([item['provider'] for item in first['items'][:6]], ['pixabay', 'coverr'] * 3)
        all_items = first['items'] + second['items'] + third['items']
        self.assertEqual(len({(item['provider'], item['id']) for item in all_items}), len(all_items))
        with self.assertRaises(StockError):
            search_media(search, member_id=2, cursor=first['next_cursor'])

    @override_settings(PIXABAY_API_KEY='pixabay-test', COVERR_API_KEY='coverr-test', PEXELS_API_KEY='pexels-test')
    def test_three_providers_specific_filters_and_provider_failure(self):
        with patch.multiple(Pixabay, search=search_fixture), patch.multiple(Coverr, search=search_fixture), patch.multiple(Pexels, search=search_fixture):
            result = search_media(Search.parse({'q': 'céu'}), member_id=1)
            single = search_media(Search.parse({'q': 'céu', 'provider': 'coverr', 'orientation': 'horizontal',
                                                'min_seconds': '5', 'resolution': '1080'}), member_id=1)
        self.assertEqual(Counter(item['provider'] for item in result['items']), dict.fromkeys(['pixabay', 'coverr', 'pexels'], 5))
        self.assertEqual(Counter(item['provider'] for item in single['items']), {'coverr': 15})

        rate = Mock(status_code=429, headers={'Retry-After': '60'})
        with patch.multiple(Pixabay, search=search_fixture), patch.multiple(Pexels, search=search_fixture), \
             patch('website.external_media.stock.providers.requests.get', return_value=rate) as get:
            result = search_media(Search.parse({'q': 'serra'}), member_id=1)
            repeated = search_media(Search.parse({'q': 'cachoeira'}), member_id=1)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(len(result['items']), 15)
        self.assertEqual(len(repeated['items']), 15)
        self.assertEqual(result['unavailable'], ['Coverr'])

    @override_settings(PIXABAY_API_KEY='pixabay-test', COVERR_API_KEY='', PEXELS_API_KEY='')
    def test_safesearch_24_hours_and_new_terms_apply_to_cached_results(self):
        hits = [stock_hit('pixabay', index) for index in range(1, 4)]
        hits[0]['tags'] = 'PÔRNOGRAFIA'
        hits[1]['tags'] = 'sextante, tartarugas'
        hits[2]['tags'] = 'nascer do sol'
        response = Mock(status_code=200)
        response.json.return_value = {'hits': hits, 'totalHits': 3}
        request = Search.parse({'q': 'sexta à noite'})
        with patch('website.external_media.stock.providers.requests.get', return_value=response) as get:
            with self.assertRaisesRegex(StockError, 'bloqueados'):
                search_media(Search.parse({'q': 'p.0.r.n'}), member_id=1)
            self.assertFalse(get.called)
            with patch.object(type(stock_cache()), 'set', autospec=True, side_effect=type(stock_cache()).set) as cache_set:
                first = search_media(request, member_id=1)
                self.assertTrue(any(call.args[-1] == 86400 for call in cache_set.call_args_list))
            self.assertEqual(get.call_args.kwargs['params']['safesearch'], 'true')
            StockBlockedTerm.objects.create(term='nascer do sol')
            second = search_media(request, member_id=1)
            self.assertEqual(get.call_count, 1)
        self.assertEqual([item['id'] for item in first['items']], ['2', '3'])
        self.assertEqual([item['id'] for item in second['items']], ['2'])

    def test_coverr_reports_selected_import_to_official_tracking_endpoint(self):
        adapter = Coverr('coverr-test')
        item = adapter.normalize(stock_hit('coverr', 8), 'video')
        with patch('website.external_media.stock.providers.requests.patch', return_value=Mock(status_code=204)) as patch_request:
            adapter.track_import(item)
        self.assertEqual(patch_request.call_args.args[0], 'https://api.coverr.co/videos/c8/stats/downloads')
        self.assertEqual(patch_request.call_args.kwargs['headers'], {'x-api-key': 'coverr-test'})

    @override_settings(PIXABAY_API_KEY='', COVERR_API_KEY='invalid-coverr', PEXELS_API_KEY='')
    def test_missing_and_invalid_keys_are_not_listed(self):
        with patch('website.external_media.stock.providers.requests.get', return_value=Mock(status_code=403)) as get:
            result = search_media(Search.parse({}), member_id=1)
            search_media(Search.parse({'q': 'paisagem'}), member_id=1)
        self.assertEqual(result['providers'], [])
        self.assertEqual(result['items'], [])
        self.assertEqual(get.call_count, 1)


class StockDownloadTests(SimpleTestCase):
    def test_rejects_private_dns_and_untrusted_redirect_before_request(self):
        with patch('socket.getaddrinfo', return_value=[(0, 0, 0, '', ('169.254.169.254', 443))]):
            with self.assertRaises(StockError):
                public_address('cdn.pixabay.com')
        with TemporaryDirectory() as directory, \
             patch('website.external_media.stock.imports.public_address', return_value='93.184.216.34'), \
             patch('website.external_media.stock.imports.PinnedHTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = 'https://127.0.0.1/latest'
            with self.assertRaisesRegex(StockError, 'Redirecionamento'):
                download('https://cdn.pixabay.com/file.jpg', {'cdn.pixabay.com'}, 'image', Path(directory) / 'image', 10)
            connection.assert_called_once()

    def test_audio_download_accepts_repeated_identical_content_type(self):
        with TemporaryDirectory() as directory, \
             patch('website.external_media.stock.imports.public_address', return_value='93.184.216.34'), \
             patch('website.external_media.stock.imports.PinnedHTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.side_effect = lambda key: 'application/octet-stream, application/octet-stream' if key == 'Content-Type' else None
            response.read1.side_effect = [b'RIFFaudio', b'']
            output = Path(directory) / 'audio'
            self.assertEqual(download('https://cdn.freesound.org/file', {'cdn.freesound.org'}, 'audio', output, 100), 9)
            self.assertEqual(output.read_bytes(), b'RIFFaudio')
            response.getheader.side_effect = lambda key: 'audio/wav, text/html' if key == 'Content-Type' else None
            with self.assertRaisesRegex(StockError, 'incompatível'):
                download('https://cdn.freesound.org/file', {'cdn.freesound.org'}, 'audio', output, 100)

    def test_generic_audio_download_requires_a_recognized_signature(self):
        with TemporaryDirectory() as directory, \
             patch('website.external_media.stock.imports.public_address', return_value='93.184.216.34'), \
             patch('website.external_media.stock.imports.PinnedHTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.side_effect = lambda key: 'application/force-download' if key == 'Content-Type' else None
            response.read.return_value = b'RIFF' + b'\x00' * 12
            response.read1.side_effect = [b'audio', b'']
            output = Path(directory) / 'audio'
            self.assertEqual(download('https://cdn.pixabay.com/file', {'cdn.pixabay.com'}, 'audio', output, 100), 21)
            self.assertTrue(output.read_bytes().startswith(b'RIFF'))
            response.read.return_value = b'<html>not audio'
            with self.assertRaisesRegex(StockError, 'reconhecido'):
                download('https://cdn.pixabay.com/file', {'cdn.pixabay.com'}, 'audio', output, 100)

    def test_streaming_size_guard_does_not_require_content_length(self):
        with TemporaryDirectory() as directory, \
             patch('website.external_media.stock.imports.public_address', return_value='93.184.216.34'), \
             patch('website.external_media.stock.imports.PinnedHTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.side_effect = lambda key: 'image/jpeg' if key == 'Content-Type' else None
            response.read1.side_effect = [b'a' * 9, b'b' * 9]
            with self.assertRaisesRegex(StockError, 'limite'):
                download('https://cdn.pixabay.com/file.jpg', {'cdn.pixabay.com'}, 'image', Path(directory) / 'image', 10)


@override_settings(PIXABAY_API_KEY='pixabay-test', COVERR_API_KEY='', PEXELS_API_KEY='', EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0)
class StockEditorTests(EditorFixture, TestCase):
    def setUp(self):
        super().setUp()
        stock_cache().clear()
        self.endpoint = reverse('external_media_stock_import', args=[self.project.public_id])

    @override_settings(PIXABAY_API_KEY='pixabay-test', COVERR_API_KEY='', PEXELS_API_KEY='')
    def test_search_pagination_and_preview_when_redis_refuses_the_connection(self):
        endpoint = reverse('external_media_stock_search', args=[self.project.public_id])
        preview_url = reverse('external_media_stock_preview', args=[self.project.public_id])
        response = Mock(status_code=200, json=Mock(return_value={
            'hits': [stock_hit('pixabay', index) for index in range(1, 21)], 'totalHits': 20,
        }))
        caches['stock_media_fallback'].clear()
        fallback_cache = StockCache()
        with patch('website.external_media.stock.cache._cache', fallback_cache), \
             patch.object(type(caches['stock_media']), 'get', side_effect=RedisConnectionError) as redis_get, \
             patch('website.external_media.stock.providers.requests.get', return_value=response) as provider_get, \
             self.assertLogs('website.external_media.stock.cache', level='WARNING'):
            first = self.client.get(endpoint, {'q': 'montanhas'})
            self.assertEqual(first.status_code, 200, first.content)
            data = first.json()
            self.assertEqual(len(data['items']), 15)
            self.assertEqual([provider['code'] for provider in data['providers']], ['pixabay'])
            second = self.client.get(endpoint, {'q': 'montanhas', 'cursor': data['next_cursor']})
            self.assertEqual(second.status_code, 200, second.content)
            self.assertEqual(len(second.json()['items']), 5)
            preview = self.client.get(preview_url, {'asset': data['items'][0]['token']})
            self.assertEqual(preview.status_code, 200, preview.content)
            self.assertTrue(preview.json()['preview'])
            provider_get.assert_called_once()
        redis_get.assert_called_once()

    def enqueue(self, item, target, request_id=None):
        payload = {'asset': _ticket(item), 'target': target, 'request_id': str(request_id or uuid.uuid4()), 'position_ms': 1500}
        with patch('website.views.stock_media.dispatch') as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.endpoint, json.dumps(payload), content_type='application/json')
            self.assertEqual(response.status_code, 202, response.content)
        return response.json()['import'], dispatch.call_count

    def test_import_reports_missing_worker_configuration_and_can_retry(self):
        item = Pixabay('pixabay-test').normalize(stock_hit('pixabay', 7), 'video')
        queued, _ = self.enqueue(item, 'layer')
        with (
            override_settings(PIXABAY_API_KEY=''),
            patch('website.external_media.stock.imports.download') as transfer,
            self.assertLogs('website.external_media.stock.imports', level='WARNING') as logs,
        ):
            run_import(queued['id'])
        transfer.assert_not_called()
        self.assertIn('provider=pixabay reason=provider_not_configured', logs.output[0])
        job = StockImport.objects.get(pk=queued['id'])
        self.assertEqual((job.status, job.stage), (StockImport.State.ERROR, 'validating'))
        self.assertIn('Pixabay está indisponível no serviço de importação', job.error)

        with patch('website.views.stock_media.dispatch') as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.endpoint, json.dumps({
                'action': 'retry', 'request_id': queued['request_id'],
            }), content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        dispatch.assert_called_once_with(job.pk, 2)
        with (
            patch.object(Pixabay, 'details', return_value=item),
            patch('website.external_media.stock.imports.download', side_effect=StockError('Transferência de teste')) as transfer,
        ):
            run_import(job.pk, attempt=2)
        transfer.assert_called_once()
        job.refresh_from_db()
        self.assertEqual((job.attempt, job.stage, job.error), (2, 'download', 'Transferência de teste'))

    def test_import_distinguishes_cached_and_live_credential_rejection(self):
        item = Pixabay('pixabay-test').normalize(stock_hit('pixabay', 7), 'video')
        first, _ = self.enqueue(item, 'layer')
        second, _ = self.enqueue(item, 'layer')
        with (
            patch('website.external_media.stock.providers.requests.get', return_value=Mock(status_code=403)) as get,
            self.assertLogs('website.external_media.stock.imports', level='WARNING') as logs,
        ):
            run_import(first['id'])
            run_import(second['id'])
        get.assert_called_once()
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all('reason=provider_credentials_rejected' in line for line in logs.output))
        self.assertNotIn('pixabay-test', ' '.join(logs.output))
        jobs = StockImport.objects.filter(pk__in=[first['id'], second['id']])
        self.assertTrue(all(job.status == StockImport.State.ERROR and 'Pixabay recusou a credencial' in job.error
                            for job in jobs))

    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg indisponível')
    def test_import_main_video_layer_and_shared_storage_with_real_proxies(self):
        adapter = Pixabay('pixabay-test')
        video = adapter.normalize(stock_hit('pixabay', 7), 'video')
        image = adapter.normalize(stock_hit('pixabay', 9, 'image'), 'image')
        identifier = uuid.uuid4()
        queued, count = self.enqueue(video, 'main', identifier)
        same, duplicate = self.enqueue(video, 'main', identifier)
        self.assertEqual((queued['id'], count, duplicate), (same['id'], 1, 0))
        layer, _ = self.enqueue(video, 'layer')
        still_layer, _ = self.enqueue(image, 'layer')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output, mixed = root / 'source.mp4', root / 'output.mp4', root / 'mixed.mp4'
            runner = FFmpegRunner()
            original = root / 'project-source.mp4'
            runner.run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i', 'color=c=red:s=320x180:r=30:d=10',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=10', '-c:v', 'libx264',
                        '-c:a', 'aac', '-shortest', str(original)])
            self.preset.width, self.preset.height = 320, 180
            self.preset.save(update_fields=['width', 'height'])
            template = self.project.template_version
            template.subtitles_enabled = False
            template.save(update_fields=['subtitles_enabled'])
            original_media = self.project.block_media.get()
            with original.open('rb') as handle:
                original_media.file.save('original.mp4', File(handle))
            with original.open('rb') as handle:
                self.project.render_job.original_video.save('project-review.mp4', File(handle))
            revision = self.project.current_timeline_revision
            revision.source_manifest = SourceManifestBuilder.build(self.project)
            revision.save(update_fields=['source_manifest'])
            runner.run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:d=2',
                        '-f', 'lavfi', '-i', 'sine=frequency=880:sample_rate=48000:duration=2',
                        '-c:v', 'libx264', '-c:a', 'aac', '-pix_fmt', 'yuv420p', str(source)])
            fixture = io.BytesIO()
            Image.new('RGB', (640, 360), '#66CC22').save(fixture, 'JPEG')

            def transfer(url, hosts, kind, file, limit):
                content = source.read_bytes() if kind == 'video' else fixture.getvalue()
                file.write_bytes(content)
                return len(content)

            with patch.object(Pixabay, 'details', side_effect=lambda ident, kind: video if kind == 'video' else image), \
                 patch('website.external_media.stock.imports.download', side_effect=transfer) as receive:
                for entry in (queued, layer, still_layer):
                    run_import(entry['id'])
                run_import(queued['id'])
                self.assertEqual(receive.call_count, 2)

            jobs = list(StockImport.objects.filter(project=self.project).order_by('pk'))
            self.assertEqual([(job.status, job.error) for job in jobs], [('ready', '')] * 3)
            self.assertEqual(StockMedia.objects.count(), 2)
            main, video_layer, picture = jobs
            self.assertEqual(main.video.file.name, video_layer.layer.file.name)
            self.assertTrue(main.video.preview_file)
            self.assertTrue(video_layer.layer.preview_file)
            self.assertEqual(picture.media.metadata['author'], 'Autor')
            self.assertEqual(picture.media.width, 640)

            self.project.refresh_from_db()
            timeline = self.project.current_timeline_revision.timeline
            self.assertEqual(len(timeline['clips']), 2)
            self.assertEqual([item['start_ms'] for item in timeline['brolls']], [1500, 1500])
            status = self.client.get(self.endpoint, {'version': 0}).json()
            self.assertEqual(status['editorial_version'], self.project.editorial_version)
            self.assertEqual(status['timeline']['brolls'], timeline['brolls'])

            revision = TimelineRevisionService.mutate_broll(
                self.project, self.member, f'broll-{video_layer.layer.public_id}',
                {'display_mode': 'OVERLAY', 'audio_gain': .5, 'transitions': {
                    'in': {'duration_ms': 200, 'effects': [{'type': 'blur_fade', 'blur': 0}]}},
                 'transform_keyframes': [{'time_ms': 0, 'scale': .28, 'x': .2},
                                        {'time_ms': 400, 'scale': .55, 'x': .6, 'opacity': .7}]},
            )
            layers = revision.timeline['brolls']
            self.assertIn('in', layers[0]['transitions'])
            self.assertEqual(layers[0]['transform_keyframes'][-1]['scale'], .55)
            service = BrollRenderService()
            service.apply(self.project, source, output, layers, 320, 180, duration_ms=2000)
            self.assertGreater(output.stat().st_size, 1000)
            self.assertEqual(service.mix_audio(self.project, output, mixed, layers, 2000), mixed)
            self.assertTrue(service._contains_audio(mixed))
            original_audio = runner.run([
                settings.FFMPEG_BINARY, '-v', 'error', '-i', str(output), '-map', '0:a', '-f', 'md5', '-',
            ])
            mixed_audio = runner.run([
                settings.FFMPEG_BINARY, '-v', 'error', '-i', str(mixed), '-map', '0:a', '-f', 'md5', '-',
            ])
            self.assertNotEqual(original_audio, mixed_audio)
            layers[0]['display_mode'] = 'FULLSCREEN'
            layers[0]['transform_keyframes'][-1]['scale'] = 1.5
            service.apply(self.project, source, root / 'fullscreen.mp4', layers, 320, 180, duration_ms=2000)
            self.project.refresh_from_db()
            approved = TimelineRevisionService.approve(self.project, self.member)
            self.project.refresh_from_db()
            self.project.configuration = {
                **self.project.configuration, 'proxy_pipeline': True, 'analysis_source_duration_ms': 10000,
                'analysis_source_block_ranges': [{'block_key': 'video', 'start_ms': 0, 'end_ms': 10000}],
            }
            self.project.save(update_fields=['configuration'])
            ExternalMediaProjectPipeline().render(self.project.pk)
            self.project.refresh_from_db()
            self.assertEqual(self.project.status, self.project.Status.FINISHED, self.project.error_message)
            self.assertEqual(self.project.render_job.rendered_from_timeline_revision, approved.revision)
            self.assertTrue(self.project.configuration['quality_report']['ok'])

    def test_invalid_ticket_and_terms_changed_before_import(self):
        response = self.client.post(self.endpoint, json.dumps({'asset': 'unsigned', 'target': 'main',
                                     'request_id': str(uuid.uuid4())}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        item = Pixabay('pixabay-test').normalize(stock_hit('pixabay', 17), 'video')
        entry, _ = self.enqueue(item, 'main')
        StockBlockedTerm.objects.create(term='montanhas')
        with patch.object(Pixabay, 'details', return_value=item), patch('website.external_media.stock.imports.download') as receive:
            run_import(entry['id'])
        receive.assert_not_called()
        self.assertEqual(StockImport.objects.get(pk=entry['id']).status, StockImport.State.ERROR)
        with patch('website.views.stock_media.dispatch') as dispatch, self.captureOnCommitCallbacks(execute=True):
            retry = self.client.post(self.endpoint, json.dumps({'action': 'retry', 'request_id': entry['request_id']}),
                                     content_type='application/json')
            self.assertEqual(retry.status_code, 202)
        dispatch.assert_called_once_with(entry['id'], 2)
        run_import(entry['id'], 1)
        self.assertEqual(StockImport.objects.get(pk=entry['id']).status, StockImport.State.QUEUED)
