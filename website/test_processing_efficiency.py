"""Regression coverage for safe preparation-time video encode elimination."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

from website.external_media.canonical import SourceManifestBuilder
from website.external_media.preview import ProjectProxyService
from website.external_media.services import AssemblySource, ExternalMediaProjectPipeline
from website.test_editor_persistence import EditorFixture


class ReviewMasterFallbackTests(SimpleTestCase):
    def setUp(self):
        self.preset = SimpleNamespace(width=1920, height=1080)
        self.patch = patch('website.external_media.preview.project_editor_settings', return_value=SimpleNamespace(preset=self.preset))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.state = Mock()
        self.state.get_auto_reframe_plans.return_value = []
        self.state.get_edit_decision_set.return_value = {'operations': []}
        self.project = SimpleNamespace(current_timeline_revision_id=None)

    def valid_plan(self):
        return {'analysis_width': 1920, 'analysis_height': 1080, 'plan': {
            'crop_width': 1920, 'crop_height': 1080,
            'keyframes': [{'time_seconds': 0, 'x': 0, 'y': 0}, {'time_seconds': 1, 'x': 0, 'y': 0}]}}

    def test_empty_and_complete_plans_do_not_require_new_master(self):
        self.assertFalse(ProjectProxyService._needs_legacy_review_master(self.project, self.state))
        self.state.get_auto_reframe_plans.return_value = [self.valid_plan()]
        self.assertFalse(ProjectProxyService._needs_legacy_review_master(self.project, self.state))

    def test_incomplete_legacy_plan_keeps_master(self):
        self.state.get_auto_reframe_plans.return_value = [{'plan': {'crop_width': 100, 'crop_height': 100}}]
        self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))

    def test_invalid_geometry_or_unsorted_keyframes_keep_master(self):
        for key, value in [('analysis_width', None), ('analysis_height', 1)]:
            with self.subTest(key=key):
                plan = self.valid_plan(); plan[key] = value
                self.state.get_auto_reframe_plans.return_value = [plan]
                self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))
        plan = self.valid_plan(); plan['plan']['keyframes'].reverse()
        self.state.get_auto_reframe_plans.return_value = [plan]
        self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))

    def test_malformed_legacy_state_uses_fallback(self):
        self.state.get_edit_decision_set.return_value = {'operations': ['unexpected']}
        self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))
        self.state.get_edit_decision_set.return_value = {}
        self.state.get_auto_reframe_plans.return_value = ['unexpected']
        self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))

    def test_existing_revision_is_checked_for_legacy_decisions(self):
        revision = SimpleNamespace(timeline={'sequence': {'width': 1920, 'height': 1080}},
            edit_decision_set={'operations': [{'type': 'reframe', 'plan_reference': {'plan': {}}}]})
        self.project.current_timeline_revision_id = 1
        self.project.current_timeline_revision = revision
        self.assertTrue(ProjectProxyService._needs_legacy_review_master(self.project, self.state))
        revision.edit_decision_set['operations'][0]['plan_reference'] = self.valid_plan()
        self.assertFalse(ProjectProxyService._needs_legacy_review_master(self.project, self.state))


class SharedAnalysisProxyTests(EditorFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.item = self.project.block_media.first()
        self.profile = ProjectProxyService._profile(self.project)
        self.profile.max_width = settings.EXTERNAL_MEDIA_PROXY_WIDTH
        self.profile.video_crf = settings.EXTERNAL_MEDIA_PROXY_CRF
        self.profile.fps = 30
        self.profile.audio_bitrate_kbps = 96
        self.profile.save()
        self.pipeline = ExternalMediaProjectPipeline()
        self.pipeline._source_manifest = SourceManifestBuilder.build(self.project)
        source = next(x for x in self.pipeline._source_manifest['sources'] if x.get('source_reference') == str(self.item.pk))
        self.source = AssemblySource(Path(self.item.file.path), label=source['id'], block_key='original')
        self.shared = SimpleNamespace(file=self.item.file)

    def test_matching_recipe_reuses_shared_file_without_encoding(self):
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=self.shared) as resolve, \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            result = self.pipeline._create_proxies([self.source], Path(tmp), project=self.project)
        resolve.assert_called_once()
        encode.assert_not_called()
        self.assertEqual(result[0].path, self.source.path)
        self.assertEqual(result[0].block_key, 'original')

    def test_trim_profile_or_wrong_source_uses_original_encoding(self):
        cases = [AssemblySource(self.source.path, label=self.source.label, trim_start_ms=17),
                 AssemblySource(self.source.path, label=self.source.label, trim_end_ms=1000),
                 AssemblySource(Path('/tmp/unrelated-source.mp4'), label=self.source.label)]
        for source in cases:
            with self.subTest(source=source), TemporaryDirectory() as tmp, \
                 patch('website.external_media.source_proxies.SharedSourceProxyService.resolve') as resolve, \
                 patch.object(self.pipeline.assembly, 'create_proxy') as encode:
                self.pipeline._create_proxies([source], Path(tmp), project=self.project)
                resolve.assert_not_called(); encode.assert_called_once()
        self.profile.video_crf += 1
        self.profile.save()
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve') as resolve, \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            self.pipeline._create_proxies([self.source], Path(tmp), project=self.project)
            resolve.assert_not_called(); encode.assert_called_once()

    def test_unavailable_cache_falls_back_to_existing_encode(self):
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', side_effect=OSError('unavailable')), \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            self.pipeline._create_proxies([self.source], Path(tmp), project=self.project)
        encode.assert_called_once()

    def test_progress_callback_failure_is_not_treated_as_cache_miss(self):
        def fail_progress(*args):
            raise ValueError('progress failed')
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=self.shared), \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            with self.assertRaises(ValueError):
                self.pipeline._create_proxies([self.source], Path(tmp), on_progress=fail_progress, project=self.project)
        encode.assert_not_called()

    @override_settings(USE_S3=True)
    def test_s3_shared_proxy_avoids_temporary_upload(self):
        from website.external_media.media_input import RemoteMediaSource
        source = AssemblySource(RemoteMediaSource('https://example.test/original', storage_name=self.item.file.name), label=self.source.label)
        signed = RemoteMediaSource('https://example.test/shared', storage_name='shared.mp4')
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=self.shared), \
             patch.object(self.pipeline.storage, 'ffmpeg_input', return_value=signed), \
             patch.object(self.pipeline.storage, 'stage_temporary') as upload, \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            result = self.pipeline._create_proxies([source], Path(tmp), project=self.project)
        encode.assert_not_called()
        upload.assert_not_called()
        self.assertIs(result[0].path, signed)
        self.assertEqual(result[0].temporary_storage_name, '')

    @override_settings(USE_S3=True)
    def test_s3_identity_failure_never_falls_back_to_mutable_remote_input(self):
        from website.external_media.media_input import RemoteMediaSource
        source = AssemblySource(RemoteMediaSource('https://example.test/object', storage_name=self.item.file.name), label=self.source.label)
        with TemporaryDirectory() as tmp, \
             patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', side_effect=OSError('source changed')), \
             patch.object(self.pipeline.assembly, 'create_proxy') as encode:
            with self.assertRaises(OSError):
                self.pipeline._create_proxies([source], Path(tmp), project=self.project)
        encode.assert_not_called()


class ReviewMasterIntegrationTests(EditorFixture, TestCase):
    def test_incomplete_legacy_plan_still_generates_baked_fallback(self):
        from website.external_media.preview import REVIEW_MASTER_PROXY_ID
        from website.external_media.services import VideoAssemblyService
        revision = self.project.current_timeline_revision
        revision.edit_decision_set = {'operations': [{'type': 'reframe', 'plan_reference': {'plan': {'crop_width': 100}}}]}
        revision.save(update_fields=['edit_decision_set'])
        self.project.refresh_from_db()
        shared = SimpleNamespace(file=self.project.block_media.first().file, duration_ms=10000, key='shared-test')
        def write_proxy(source, destination, **kwargs):
            Path(destination).write_bytes(b'legacy-proxy')
        with patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=shared), \
             patch('website.external_media.thumbnails.TimelineThumbnailService.request'), \
             patch.object(VideoAssemblyService, 'create_proxy', side_effect=write_proxy) as encode, \
             patch.object(VideoAssemblyService, '_has_audio', return_value=False), \
             patch.object(VideoAssemblyService, '_duration_ms', return_value=10000):
            ProjectProxyService.prepare(self.project)
        encode.assert_called_once()
        proxy = self.project.source_proxies.get(source_id=REVIEW_MASTER_PROXY_ID)
        self.assertEqual(proxy.status, 'READY')

    def test_empty_reframe_plan_does_not_encode_a_master(self):
        from website.external_media.preview import REVIEW_MASTER_PROXY_ID
        from website.external_media.services import VideoAssemblyService
        shared = SimpleNamespace(file=self.project.block_media.first().file, duration_ms=10000, key='shared-test')
        with patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=shared), \
             patch('website.external_media.thumbnails.TimelineThumbnailService.request'), \
             patch.object(VideoAssemblyService, 'create_proxy') as encode:
            ProjectProxyService.prepare(self.project)
        encode.assert_not_called()
        self.assertFalse(self.project.source_proxies.filter(source_id=REVIEW_MASTER_PROXY_ID).exists())
