from pathlib import Path
import hashlib
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.preview import ProjectProxyService
from website.external_media.services import VideoAssemblyService
from website.external_media.source_proxies import SharedSourceProxyService
from website.external_media.tasks import create_project_preview
from website.models.external_media import ProjectBlockMedia, SharedSourceProxy
from website.test_editor_persistence import EditorFixture


class SharedProxyIntegrationTests(EditorFixture, TestCase):
    def test_compatible_legacy_proxy_is_reused_without_an_encode(self):
        from django.core.files.base import ContentFile
        item = self.project.block_media.first()
        profile = ProjectProxyService._profile(self.project)
        identity = SharedSourceProxyService.identity(item.file)
        recipe = {**SharedSourceProxyService.recipe(profile), 'version': 1}
        key = hashlib.sha256(json.dumps(
            [identity, recipe], sort_keys=True, separators=(',', ':'),
        ).encode()).hexdigest()
        legacy = SharedSourceProxy.objects.create(
            key=key, source_identity=identity, recipe=recipe, status='READY',
            source_duration_ms=1000, duration_ms=1000,
        )
        legacy.file.save('legacy.mp4', ContentFile(b'cached'), save=True)
        with patch.object(VideoAssemblyService, '_audio_timeline_filters',
                          return_value=['asetpts=PTS-STARTPTS+(0.000000)/TB']), \
                patch.object(VideoAssemblyService, 'create_proxy', side_effect=AssertionError('unexpected encode')):
            resolved = SharedSourceProxyService.resolve(item.file, profile, self.project.public_id)
        self.assertEqual(resolved.pk, legacy.pk)

    def test_upload_proxy_is_reused_by_editor_and_rebuilt_on_source_change(self):
        item = self.project.block_media.first()
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'source.mp4'
            FFmpegRunner().run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i',
                                'testsrc2=size=160x90:rate=30:duration=2', '-f', 'lavfi', '-i',
                                'sine=frequency=440:duration=2', '-c:v', 'libx264', '-c:a', 'aac',
                                '-shortest', str(source)])
            item.file.save('shared-test.mp4', SimpleUploadedFile('shared-test.mp4', source.read_bytes()))
            self.project.render_job = None
            self.project.save(update_fields=['render_job'])
            create_project_preview.run(item.pk)
            item.refresh_from_db()
            self.assertTrue(item.preview_file.name.startswith(SharedSourceProxyService.PREFIX))
            with patch.object(VideoAssemblyService, 'create_proxy', side_effect=AssertionError('unexpected encode')), \
                 patch('website.external_media.thumbnails.TimelineThumbnailService.request'):
                ProjectProxyService.prepare(self.project)
            proxy = self.project.source_proxies.get(source_id=f'project-media-{item.pk}')
            self.assertEqual(item.preview_file.name, proxy.proxy_file.name)
            self.assertEqual(SharedSourceProxy.objects.count(), 1)
            source.write_bytes(source.read_bytes() + b'new-version')
            item.file.save('changed.mp4', SimpleUploadedFile('changed.mp4', source.read_bytes()))
            create_project_preview.run(item.pk)
            item.refresh_from_db()
            self.assertNotEqual(item.preview_file.name, proxy.proxy_file.name)
            self.assertEqual(SharedSourceProxy.objects.count(), 2)

    def test_direct_editor_upload_resolves_the_shared_source(self):
        item = self.project.block_media.first()
        item.block = None
        item.save(update_fields=['block'])
        from website.external_media.canonical import SourceManifestBuilder
        self.project.render_job = None
        self.project.configuration = {'source_manifest': SourceManifestBuilder.build(self.project)}
        self.project.save(update_fields=['render_job', 'configuration'])
        shared = Mock(key='direct-key', duration_ms=10000)
        shared.file.name = 'external_media/shared-proxies/direct/source.mp4'
        with patch.object(SharedSourceProxyService, 'resolve', return_value=shared) as resolve, \
             patch('website.external_media.thumbnails.TimelineThumbnailService.request'):
            ProjectProxyService.prepare(self.project)
        resolve.assert_called_once()
        item.refresh_from_db()
        self.assertEqual(item.preview_file.name, shared.file.name)
        self.assertEqual(self.project.source_proxies.get(source_id=f'project-media-{item.pk}').proxy_file.name,
                         shared.file.name)

    def test_deleting_one_project_preserves_shared_file(self):
        from django.core.files.base import ContentFile
        from django.urls import reverse
        from website.models.external_media import ExternalMediaProject, ProjectSourceProxy
        profile = ProjectProxyService._profile(self.project)
        shared = SharedSourceProxy.objects.create(key='a'*64, source_identity={}, recipe={}, status='READY')
        shared.file.save('shared.mp4', ContentFile(b'cached'), save=True)
        item = self.project.block_media.first()
        item.preview_file.name = shared.file.name
        item.save(update_fields=['preview_file'])
        ProjectSourceProxy.objects.create(project=self.project, source_id='first', profile=profile,
                                          source_storage_name=item.file.name, proxy_file=shared.file.name)
        other = ExternalMediaProject.objects.create(name='Outro', template_version=self.project.template_version,
                                                     created_by=self.member)
        ProjectSourceProxy.objects.create(project=other, source_id='second', profile=profile,
                                          source_storage_name='other', proxy_file=shared.file.name)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_delete', args=[self.project.public_id]))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(shared.file.storage.exists(shared.file.name))
        self.assertEqual(other.source_proxies.get().proxy_file.name, shared.file.name)

    def test_timeline_edits_do_not_generate_source_proxies(self):
        from website.external_media.preview import TimelineRevisionService
        with patch.object(SharedSourceProxyService, 'resolve') as resolve, \
             patch('website.external_media.tasks.create_project_preview.delay') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                for index in range(1, 101):
                    TimelineRevisionService.create_video_split(self.project, self.member, index * 80)
        resolve.assert_not_called()
        enqueue.assert_not_called()

    def test_recipe_change_invalidates_key(self):
        item = self.project.block_media.first()
        profile = ProjectProxyService._profile(self.project)
        old = SharedSourceProxyService.recipe(profile)
        profile.video_crf += 1
        self.assertNotEqual(old, SharedSourceProxyService.recipe(profile))


from django.test import SimpleTestCase


class ProxyGeometryTests(SimpleTestCase):
    def test_horizontal_vertical_anamorphic_and_rotated_sources(self):
        import json
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FFmpegRunner()
            service = VideoAssemblyService(runner=runner)
            version = runner.run([settings.FFMPEG_BINARY, '-version']).splitlines()[0]
            major = int(version.split('version ', 1)[1].split('.', 1)[0])
            for width, height, sar, rotation, expected in [
                (320, 180, '1/1', 0, (320, 180)),
                (180, 320, '1/1', 0, (180, 320)),
                (320, 180, '2/1', 0, (640, 180)),
                (320, 180, '1/1', 90, (180, 320)),
                (320, 180, '1/1', 180, (320, 180)),
                (320, 180, '1/1', 270, (180, 320)),
                (320, 180, '2/1', 90, (180, 640)),
            ]:
                with self.subTest(width=width, height=height, sar=sar, rotation=rotation):
                    base, source, output = root/'base.mp4', root/'source.mp4', root/'proxy.mp4'
                    runner.run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i',
                                f'testsrc2=size={width}x{height}:rate=30:duration=1',
                                '-vf', f'setsar={sar}', '-c:v', 'libx264', str(base)])
                    if rotation:
                        options = (['-display_rotation', str(rotation), '-i', str(base), '-c', 'copy']
                                   if major >= 7 else ['-i', str(base), '-c', 'copy', '-metadata:s:v:0', f'rotate={rotation}'])
                        runner.run([settings.FFMPEG_BINARY, '-y', *options, str(source)])
                    else:
                        source = base
                    service.create_proxy(source, output)
                    probe = json.loads(runner.run([settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'v:0',
                                                   '-show_streams', '-of', 'json', str(output)]))['streams'][0]
                    self.assertEqual((probe['width'], probe['height']), expected)
                    self.assertEqual(probe.get('sample_aspect_ratio'), '1:1')
                    self.assertFalse(any(item.get('rotation') for item in probe.get('side_data_list', [])))

    def test_vfr_proxy_keeps_duration_and_audio_clock(self):
        import numpy as np
        import subprocess
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, proxy = root/'vfr.mp4', root/'vfr-proxy.mp4'
            runner = FFmpegRunner()
            runner.run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i',
                        'testsrc2=size=160x90:rate=60:duration=3', '-f', 'lavfi', '-i',
                        'aevalsrc=0.3*sin(2*PI*(220*t+53*t*t)):s=48000:d=3',
                        '-vf', "select='not(mod(n,3))+not(mod(n,7))'", '-fps_mode', 'vfr',
                        '-c:v', 'libx264', '-c:a', 'aac', '-shortest', str(source)])
            service = VideoAssemblyService(runner=runner)
            service.create_proxy(source, proxy)
            self.assertLessEqual(abs(service._duration_ms(source) - service._duration_ms(proxy)), 100)
            def audio(path):
                return np.frombuffer(subprocess.check_output([
                    settings.FFMPEG_BINARY, '-v', 'error', '-i', str(path), '-vn',
                    '-ac', '1', '-ar', '48000', '-f', 'f32le', '-']), dtype='<f4')
            original, result = audio(source), audio(proxy)
            for seconds in (.3, 1.2, 2.2):
                position = int(seconds * 48000)
                self.assertGreater(np.corrcoef(original[position:position+4000], result[position:position+4000])[0, 1], .9)
            def frame(path, position):
                raw = subprocess.check_output([settings.FFMPEG_BINARY, '-v', 'error', '-ss', str(position),
                                               '-i', str(path), '-frames:v', '1', '-f', 'rawvideo',
                                               '-pix_fmt', 'gray', '-'])
                return np.frombuffer(raw, dtype='uint8').astype('int16')
            for seconds in (.5, 1.4, 2.1):
                self.assertLess(np.abs(frame(source, seconds) - frame(proxy, seconds)).mean(), 15)


from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import Mock
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings


class SharedProxyConcurrencyTests(EditorFixture, TransactionTestCase):
    @skipUnless(connection.vendor == 'postgresql', 'requires PostgreSQL row locking')
    def test_simultaneous_requests_generate_once(self):
        import time
        item = self.project.block_media.first()
        profile = ProjectProxyService._profile(self.project)
        item_id, profile_id = item.pk, profile.pk
        barrier = Barrier(2)
        assembly = Mock()
        assembly._has_audio.return_value = False
        assembly._duration_ms.return_value = 1000
        def encode(source, destination, profile=None):
            time.sleep(.3)
            Path(destination).write_bytes(b'proxy')
        assembly.create_proxy.side_effect = encode
        def request():
            close_old_connections()
            try:
                media = ProjectBlockMedia.objects.get(pk=item_id)
                current_profile = type(profile).objects.get(pk=profile_id)
                barrier.wait(timeout=10)
                return SharedSourceProxyService.resolve(media.file, current_profile, media.pk).file.name
            finally:
                close_old_connections()
        with patch('website.external_media.source_proxies.VideoAssemblyService', return_value=assembly), \
             patch('website.external_media.source_proxies.MediaQualityService'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: request(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(assembly.create_proxy.call_count, 1)
        self.assertEqual(SharedSourceProxy.objects.count(), 1)

    def test_legacy_preview_is_replaced_on_demand(self):
        # This test only exercises the PostgreSQL-backed class's fixture and
        # is independent of its concurrency test.
        item = self.project.block_media.first()
        profile = ProjectProxyService._profile(self.project)
        item.preview_file.name = 'old-geometry.mp4'
        item.preview_status = item.PreviewStatus.READY
        item.save(update_fields=['preview_file', 'preview_status'])
        shared = Mock(key='verified-key', duration_ms=10000)
        shared.file.name = 'external_media/shared-proxies/example/source.mp4'
        self.project.render_job = None
        self.project.save(update_fields=['render_job'])
        with patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=shared), \
             patch('website.external_media.thumbnails.TimelineThumbnailService.request'):
            ProjectProxyService.prepare(self.project)
        item.refresh_from_db()
        self.assertEqual(item.preview_file.name, shared.file.name)
        self.assertEqual(self.project.source_proxies.get(profile=profile).proxy_file.name, shared.file.name)


class SharedProxyStorageTests(SimpleTestCase):
    def test_s3_identity_uses_etag_version_bucket_and_key(self):
        from types import SimpleNamespace
        from django.test import override_settings
        client = Mock()
        client.head_object.return_value = {'ETag': 'etag-one', 'VersionId': 'version-one', 'ContentLength': 123}
        storage = SimpleNamespace(location='private', bucket_name='bucket-a',
                                  connection=SimpleNamespace(meta=SimpleNamespace(client=client)))
        field = SimpleNamespace(storage=storage, name='source/video.mp4')
        with override_settings(USE_S3=True):
            first = SharedSourceProxyService.identity(field)
            client.head_object.return_value['VersionId'] = 'version-two'
            second = SharedSourceProxyService.identity(field)
        self.assertNotEqual(first, second)
        self.assertEqual(first['key'], 'private/source/video.mp4')
        client.head_object.assert_called_with(Bucket='bucket-a', Key='private/source/video.mp4')

    def test_unversioned_s3_reads_conditional_snapshot(self):
        import io
        from types import SimpleNamespace
        from django.test import override_settings
        client = Mock()
        client.get_object.return_value = {'Body': io.BytesIO(b'content')}
        field = SimpleNamespace(storage=SimpleNamespace(connection=SimpleNamespace(meta=SimpleNamespace(client=client))))
        identity = {'bucket': 'bucket', 'key': 'key', 'etag': 'etag', 'size': 7, 'version': None}
        with TemporaryDirectory() as directory:
            workspace = SimpleNamespace(path=Path(directory), file=lambda *args: Path(directory) / 'snapshot')
            with override_settings(USE_S3=True), patch('website.external_media.source_proxies.DiskCapacityGuard.require_capacity'):
                result = SharedSourceProxyService._input(field, Mock(), identity, workspace)
            self.assertEqual(result.read_bytes(), b'content')
        client.get_object.assert_called_once_with(Bucket='bucket', Key='key', IfMatch='etag')

    @override_settings(USE_S3=True)
    def test_unversioned_s3_streams_conditionally_when_snapshot_does_not_fit(self):
        from types import SimpleNamespace

        from website.external_media.ffmpeg_runner import FFmpegRunner
        from website.external_media.media_input import S3MediaInput
        from website.external_media.workspace import InsufficientWorkspaceCapacity

        client = Mock()
        client.generate_presigned_url.return_value = 'https://bucket.s3.amazonaws.com/source.mov'
        field = SimpleNamespace(
            name='source.mov', size=12 * 1024 ** 3,
            storage=SimpleNamespace(bucket_name='bucket', connection=SimpleNamespace(meta=SimpleNamespace(client=client))),
        )
        identity = {'bucket': 'bucket', 'key': 'source.mov', 'etag': '"original"', 'size': field.size}
        with patch('website.external_media.source_proxies.DiskCapacityGuard.require_capacity',
                   side_effect=InsufficientWorkspaceCapacity):
            source = SharedSourceProxyService._input(field, S3MediaInput(field), identity, Mock())

        client.get_object.assert_not_called()
        self.assertEqual(
            client.generate_presigned_url.call_args.kwargs['Params'],
            {'Bucket': 'bucket', 'Key': 'source.mov', 'IfMatch': '"original"'},
        )
        header = ['-headers', 'If-Match: "original"\r\n']
        for command, expected in [
            (['ffmpeg', '-i', source, 'proxy.mp4'], ['ffmpeg', *header, '-i', source, 'proxy.mp4']),
            (['ffprobe', '-show_streams', source], ['ffprobe', '-show_streams', *header, source]),
        ]:
            self.assertEqual(FFmpegRunner._conditional_input_args(command), expected)


class SharedProxyLeaseTests(EditorFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.item = self.project.block_media.first()
        self.profile = ProjectProxyService._profile(self.project)
        self.assembly = Mock()
        self.assembly._has_audio.return_value = False
        self.assembly._duration_ms.return_value = 1000

    def resolve(self):
        with patch('website.external_media.source_proxies.VideoAssemblyService', return_value=self.assembly), \
             patch('website.external_media.source_proxies.MediaQualityService'):
            return SharedSourceProxyService.resolve(self.item.file, self.profile, self.item.pk)

    def test_ffmpeg_runs_outside_atomic_and_failed_work_can_retry(self):
        def fail(source, destination, profile=None):
            self.assertFalse(connection.in_atomic_block)
            raise RuntimeError('interrupted')
        self.assembly.create_proxy.side_effect = fail
        with self.assertRaises(RuntimeError):
            self.resolve()
        self.assertEqual(SharedSourceProxy.objects.get().status, 'FAILED')
        self.assembly.create_proxy.side_effect = lambda source, destination, profile=None: Path(destination).write_bytes(b'proxy')
        self.assertEqual(self.resolve().status, 'READY')

    def test_obsolete_worker_cannot_publish(self):
        def replace(source, destination, profile=None):
            Path(destination).write_bytes(b'old-worker')
            SharedSourceProxy.objects.update(lease_token='replacement')
        self.assembly.create_proxy.side_effect = replace
        with self.assertRaisesMessage(Exception, 'reserva do proxy'):
            self.resolve()
        record = SharedSourceProxy.objects.get()
        self.assertEqual(record.lease_token, 'replacement')
        self.assertFalse(record.file)

    def test_upload_interruption_marks_failed_then_can_retry(self):
        self.assembly.create_proxy.side_effect = lambda source, destination, profile=None: Path(destination).write_bytes(b'proxy')
        from django.core.files.storage import storages
        storage = storages['external_media']
        with patch.object(storage, 'save', side_effect=OSError('upload interrupted')):
            with self.assertRaises(OSError):
                self.resolve()
        self.assertEqual(SharedSourceProxy.objects.get().status, 'FAILED')
        self.assertEqual(self.resolve().status, 'READY')

    def test_lost_heartbeat_refuses_publication(self):
        from contextlib import contextmanager
        from threading import Event
        @contextmanager
        def lost(pk, token):
            event = Event()
            event.set()
            yield event
        self.assembly.create_proxy.side_effect = lambda source, destination, profile=None: Path(destination).write_bytes(b'proxy')
        with patch.object(SharedSourceProxyService, '_heartbeat', side_effect=lost):
            with self.assertRaisesMessage(Exception, 'reserva do proxy'):
                self.resolve()
        self.assertFalse(SharedSourceProxy.objects.get().file)

    def test_missing_proxy_regenerates_on_demand(self):
        self.assembly.create_proxy.side_effect = lambda source, destination, profile=None: Path(destination).write_bytes(b'proxy')
        first = self.resolve()
        first.file.storage.delete(first.file.name)
        second = self.resolve()
        self.assertTrue(second.file.storage.exists(second.file.name))
        self.assertEqual(self.assembly.create_proxy.call_count, 2)

    def test_expired_reservation_can_be_recovered(self):
        from datetime import timedelta
        from django.utils import timezone
        def fail(source, destination, profile=None):
            raise RuntimeError('interrupted')
        self.assembly.create_proxy.side_effect = fail
        with self.assertRaises(RuntimeError):
            self.resolve()
        SharedSourceProxy.objects.update(status='PROCESSING', lease_token='expired',
                                         lease_expires_at=timezone.now()-timedelta(seconds=1))
        self.assembly.create_proxy.side_effect = lambda source, destination, profile=None: Path(destination).write_bytes(b'new')
        self.assertEqual(self.resolve().status, 'READY')

    def test_versioned_s3_url_is_pinned(self):
        from types import SimpleNamespace
        from django.test import override_settings
        from website.external_media.media_input import S3MediaInput
        client = Mock()
        client.generate_presigned_url.return_value = 'https://example.invalid/private'
        storage = SimpleNamespace(location='private', bucket_name='bucket-a',
                                  connection=SimpleNamespace(meta=SimpleNamespace(client=client)))
        field = SimpleNamespace(storage=storage, name='source.mp4', size=10)
        with override_settings(EXTERNAL_MEDIA_S3_URL_EXPIRATION_SECONDS=300):
            S3MediaInput(field).get_ffmpeg_input(version_id='version-123')
        self.assertEqual(client.generate_presigned_url.call_args.kwargs['Params']['VersionId'], 'version-123')


class SharedProxyInventoryTests(EditorFixture, TestCase):
    def test_inventory_preserves_referenced_files_and_processing(self):
        from datetime import timedelta
        from django.utils import timezone
        from website.external_media.proxy_retention import inventory
        old = timezone.now() - timedelta(days=40)
        item = self.project.block_media.first()
        shared = SharedSourceProxy.objects.create(key='b'*64, status='READY', file='external_media/shared-proxies/b/file.mp4')
        active = SharedSourceProxy.objects.create(key='c'*64, status='PROCESSING', file='external_media/shared-proxies/c/file.mp4')
        missing = SharedSourceProxy.objects.create(key='d'*64, status='READY', file='external_media/shared-proxies/d/file.mp4')
        SharedSourceProxy.objects.filter(pk__in=[shared.pk, active.pk, missing.pk]).update(updated_at=old)
        item.preview_file.name = shared.file.name
        item.save(update_fields=['preview_file'])
        result = inventory(30)
        self.assertEqual(result['candidates'], 1)
        self.assertEqual(result['missing'], 1)
        self.assertEqual(SharedSourceProxy.objects.filter(pk__in=[shared.pk, active.pk, missing.pk]).count(), 3)

    def test_inventory_reports_size_without_deleting(self):
        from datetime import timedelta
        from django.core.files.base import ContentFile
        from django.utils import timezone
        from website.external_media.proxy_retention import inventory
        orphan = SharedSourceProxy.objects.create(key='e'*64, status='READY')
        orphan.file.save('preview.mp4', ContentFile(b'1234567'), save=True)
        SharedSourceProxy.objects.filter(pk=orphan.pk).update(updated_at=timezone.now()-timedelta(days=40))
        result = inventory(30)
        self.assertEqual(result['candidates'], 1)
        self.assertEqual(result['bytes'], 7)
        self.assertTrue(orphan.file.storage.exists(orphan.file.name))
