from unittest.mock import patch

from django.test import TestCase

from website.external_media.audio_catalog.providers import Freesound, Jamendo, Openverse


class AudioProviderTests(TestCase):
    def test_jamendo_preserves_download_permission(self):
        data = {'headers': {'status': 'success'}, 'results': [
            {'id': '1', 'name': 'Song', 'audiodownload_allowed': False, 'audiodownload': ''},
            {'id': '2', 'name': 'Song', 'audiodownload_allowed': True, 'audiodownload': 'https://example.com/file'}]}
        with patch.object(Jamendo, 'request', return_value=data):
            items, _ = Jamendo('test').search('song', 'music', 1)
        self.assertFalse(items[0].download_allowed)
        self.assertTrue(items[1].download_allowed)

    def test_freesound_does_not_treat_preview_as_original(self):
        data = {'results': [{'id': 9, 'name': 'Effect', 'previews': {'preview-hq-mp3': 'https://example.com/preview'}}]}
        with patch.object(Freesound, 'request', return_value=data):
            items, _ = Freesound('test').search('impact', 'sfx', 1)
        self.assertEqual(items[0].preview, 'https://example.com/preview')
        self.assertEqual(items[0].original_url, '')
        self.assertIsNone(items[0].download_allowed)

    def test_openverse_preserves_license_and_duration(self):
        data = {'results': [{'id': 'abc', 'title': 'Track', 'duration': 1200,
                             'license': 'by', 'license_url': 'https://creativecommons.org/licenses/by/4.0/',
                             'source': 'freesound', 'url': 'https://example.com/audio'}]}
        with patch.object(Openverse, 'request', return_value=data):
            items, _ = Openverse().search('audio', '', 1)
        self.assertEqual(items[0].duration, 1.2)
        self.assertEqual(items[0].indexed_source, 'freesound')
        self.assertEqual(items[0].license, 'by')

    def test_search_interleaves_and_paginates_without_duplicates(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from django.core.cache import caches
        from website.external_media.audio_catalog.providers import AudioResult
        from website.external_media.audio_catalog.search import search
        caches['stock_media'].clear()
        base = AudioResult('test', '', 'Track', 'Artist', 1, '', '', '', '', '', 'music', None)
        providers = {}
        for code in ('jamendo', 'openverse', 'freesound'):
            adapter = Mock(kinds=('music', 'sfx'))
            adapter.search.side_effect = lambda query, kind, page, page_size, code=code: (
                [replace(base, provider=code, identifier=f'{code}-{page}-{i}') for i in range(15)], page < 2)
            providers[code] = adapter
        with patch('website.external_media.audio_catalog.search.configured', return_value=providers), \
             patch('website.external_media.audio_catalog.imports.supports_import', return_value=True):
            first = search('piano', '', '', member_id=1)
            second = search('piano', '', '', member_id=1, cursor=first['next_cursor'])
        self.assertEqual(len(first['items']), 15)
        self.assertEqual([item['provider'] for item in first['items'][:6]], ['jamendo', 'openverse', 'freesound'] * 2)
        self.assertFalse({item['id'] if 'id' in item else item['identifier'] for item in first['items']} &
                         {item['id'] if 'id' in item else item['identifier'] for item in second['items']})

    def test_search_skips_preview_only_results_and_keeps_noncommercial_imports(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from django.core.cache import caches
        from website.external_media.audio_catalog.providers import AudioResult
        from website.external_media.audio_catalog.search import search

        caches['stock_media'].clear()
        original = AudioResult(
            'openverse', 'usable', 'Faixa', '', 1, '', '', 'by-nc',
            'https://creativecommons.org/licenses/by-nc/4.0/', '', 'music', None,
            indexed_source='wikimedia', original_url='https://upload.wikimedia.org/audio.ogg',
        )
        restricted = replace(original, identifier='no-derivatives', license='by-nc-nd',
                             license_url='https://creativecommons.org/licenses/by-nc-nd/3.0/')
        preview_only = replace(original, identifier='preview-only', original_url='')
        provider = Mock(kinds=('music',), search=Mock(side_effect=[
            ([restricted, preview_only], True), ([original], False),
        ]))
        with patch('website.external_media.audio_catalog.search.configured', return_value={'openverse': provider}):
            result = search('piano', 'openverse', 'music', member_id=1)

        self.assertEqual([item['identifier'] for item in result['items']], ['usable'])
        self.assertTrue(result['items'][0]['can_import'])
        self.assertIsNone(result['next_cursor'])
        self.assertEqual(provider.search.call_count, 2)

    def test_search_and_pagination_work_when_redis_is_unavailable(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from redis.exceptions import ConnectionError
        from website.external_media.audio_catalog.providers import AudioResult
        from website.external_media.audio_catalog.search import search

        item = AudioResult('jamendo', '', 'Faixa', '', 1, '', '', '', '', '', 'music', None)
        provider = Mock(kinds=('music',))
        provider.search.side_effect = lambda query, kind, page, page_size: (
            [replace(item, identifier=str(page * 100 + index)) for index in range(15)], page < 2,
        )
        broken = Mock()
        for operation in ('get', 'set', 'add', 'delete'):
            getattr(broken, operation).side_effect = ConnectionError('Redis unavailable')
        with patch('website.external_media.audio_catalog.search.configured', return_value={'jamendo': provider}), \
             patch('website.external_media.audio_catalog.imports.supports_import', return_value=True), \
             patch('website.external_media.audio_catalog.cache.caches') as cache_backends:
            from django.core.cache import caches
            cache_backends.__getitem__.side_effect = lambda key: broken if key == 'stock_media' else caches['default']
            with self.assertLogs('website.external_media.audio_catalog.cache', level='WARNING'):
                first = search('redis-fallback-test', '', 'music', member_id=1)
                second = search('redis-fallback-test', '', 'music', member_id=1, cursor=first['next_cursor'])
        self.assertEqual(len(first['items']), 15)
        self.assertEqual(len(second['items']), 15)
        self.assertNotEqual(first['items'][0]['identifier'], second['items'][0]['identifier'])

    def test_import_reports_missing_original_provider_on_worker(self):
        from unittest.mock import Mock
        from website.external_media.audio_catalog.imports import import_audio
        from website.external_media.audio_catalog.providers import AudioResult
        from website.external_media.stock.providers import StockError

        item = AudioResult('openverse', 'source-id', 'Som', '', 1,
                           'https://freesound.org/people/test/sounds/123/', '', '', '', '',
                           'sfx', None)
        adapter = Mock()
        adapter.details.return_value = item
        job = Mock(provider='openverse', external_id='source-id')
        with patch('website.external_media.audio_catalog.imports.configured', return_value={'openverse': adapter}):
            with self.assertRaisesRegex(StockError, 'Freesound.*Render Workflow'):
                import_audio(job)

    def test_failed_provider_does_not_block_other_provider(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from django.core.cache import caches
        from website.external_media.audio_catalog.providers import AudioResult, ProviderError
        from website.external_media.audio_catalog.search import search
        caches['stock_media'].clear()
        item = AudioResult('openverse', '1', 'Faixa', '', 1, '', '', 'by', 'https://creativecommons.org/licenses/by/4.0/',
                           '', 'music', None, indexed_source='wikimedia', original_url='https://upload.wikimedia.org/audio.ogg')
        broken = Mock(kinds=('music',), search=Mock(side_effect=ProviderError('unavailable')))
        healthy = Mock(kinds=('music',), search=Mock(return_value=([item], False)))
        with patch('website.external_media.audio_catalog.search.configured', return_value={'jamendo': broken, 'openverse': healthy}):
            result = search('piano', '', 'music', member_id=1)
        self.assertEqual(len(result['items']), 1)
        self.assertEqual(result['unavailable'], ['jamendo'])


from io import BytesIO
import wave
from uuid import uuid4

from django.core import signing
from django.test import TestCase, override_settings
from django.urls import reverse

from website.external_media.audio_catalog.providers import AudioResult
from website.external_media.stock.imports import run_import
from website.models.external_media import StockImport
from website.test_editor_persistence import EditorFixture


class AudioCatalogImportTests(EditorFixture, TestCase):
    @override_settings(JAMENDO_CLIENT_ID='test', EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0)
    def test_import_keeps_short_duration_at_playhead_and_reuses_file(self):
        asset = AudioResult('jamendo', '42', 'Efeito curto', 'Artista', .15,
            'https://www.jamendo.com/track/42', '', 'by', 'https://creativecommons.org/licenses/by/4.0/',
            'Artista', 'sfx', True, original_url='https://prod-1.storage.jamendo.com/audio')
        response_url = reverse('external_media_audio_catalog_imports', args=[self.project.public_id])
        ticket = signing.dumps(['jamendo', '42', self.member.pk], salt='audio-catalog-v1')
        buffer = BytesIO()
        with wave.open(buffer, 'wb') as output:
            output.setparams((1, 2, 8000, 0, 'NONE', ''))
            output.writeframes(b'\x00\x00' * 1200)

        def fixture_download(url, hosts, kind, output, limit, **kwargs):
            return output.write_bytes(buffer.getvalue())

        with patch('website.views.audio_catalog.dispatch') as dispatch, \
             patch.object(Jamendo, 'details', return_value=asset), \
             patch('website.external_media.audio_catalog.imports.download', side_effect=fixture_download) as download:
            for position in (1000, 1500):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(response_url, {
                        'asset': ticket, 'request_id': str(uuid4()),
                        'position_ms': position, 'license_confirmed': True,
                    }, content_type='application/json')
                self.assertEqual(response.status_code, 202, response.content)
                job_id = response.json()['import']['id']
                dispatch.assert_called_with(job_id, 1)
                run_import(job_id)
                job = StockImport.objects.get(pk=job_id)
                self.assertEqual(job.status, StockImport.State.READY, job.error)
                self.assertEqual(job.media.duration_ms, 150)
                revision = self.client.get(response_url).json()
                clip = next(item for item in revision['timeline']['music_tracks'] if item['clip_id'] == str(job.request_id))
                self.assertEqual((clip['start_ms'], clip['end_ms']), (position, position + 150))
            self.assertEqual(download.call_count, 1)
