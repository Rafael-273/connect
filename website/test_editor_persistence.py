import json
import uuid
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from website.external_media.canonical import SourceManifestBuilder
from website.external_media.preview import TimelineRevisionService
from website.models import MinistryMembership
from website.models.external_media import (
    ExternalMediaProject, MediaTemplate, MediaTemplateBlock, MediaTemplateVersion,
    PreviewOperation, ProjectBlockMedia, ProjectBrollAsset, SubtitleCue, SubtitleTrack,
)
from website.test_external_media import ExternalMediaFixtureMixin
from website.views.external_media import ExternalMediaProjectPreviewSubtitleView


class EditorFixture(ExternalMediaFixtureMixin):
    def setUp(self):
        super().setUp()
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        template = MediaTemplate.objects.create(name='Editor', slug='editor-persistence')
        version = MediaTemplateVersion.objects.create(
            template=template, version=1, preset=self.preset, subtitle_style=self.style,
        )
        block = MediaTemplateBlock.objects.create(version=version, key='video', name='Vídeo', order=1)
        self.project = ExternalMediaProject.objects.create(
            name='Editor', template_version=version, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW, render_job=self.make_job(),
        )
        ProjectBlockMedia.objects.create(
            project=self.project, block=block, position=1, original_filename='take.mp4', duration_ms=10000,
            file=SimpleUploadedFile('take.mp4', b'fake-video'),
        )
        self.project.configuration = {'source_manifest': SourceManifestBuilder.build(self.project)}
        self.project.save(update_fields=['configuration'])
        track = SubtitleTrack.objects.create(job=self.project.render_job, language='pt', is_source=True)
        self.cue = SubtitleCue.objects.create(track=track, cue_index=1, start_ms=1000, end_ms=2000, text='Um')
        self.other = SubtitleCue.objects.create(track=track, cue_index=2, start_ms=3000, end_ms=4000, text='Dois')
        TimelineRevisionService.ensure_initial(self.project, self.member)
        self.project.refresh_from_db()
        self.base = self.project.editorial_version
        self.client.force_login(self.user)

    def post(self, cue, body, version=None, operation=None):
        return self.client.post(
            reverse('external_media_project_preview_subtitle', args=[self.project.public_id, cue.pk]),
            json.dumps(body), content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(self.base if version is None else version),
            HTTP_X_EDITOR_OPERATION=str(operation or uuid.uuid4()),
        )


class EditorPersistenceTests(EditorFixture, TestCase):
    def test_visual_layer_at_end_extends_timeline_and_preserves_captions(self):
        asset = ProjectBrollAsset.objects.create(
            project=self.project, file='final.png', original_filename='final.png',
            media_type=ProjectBrollAsset.MediaType.IMAGE, duration_ms=5000,
        )
        self.project.refresh_from_db()
        before = self.project.current_timeline_revision
        end = before.timeline['sequence']['duration_ms']
        revision = TimelineRevisionService.add_broll(self.project, self.member, asset, end)
        item = revision.timeline['brolls'][-1]
        self.assertEqual((item['start_ms'], item['end_ms']), (end, end + 5000))
        self.assertEqual(revision.timeline['sequence']['duration_ms'], end + 5000)
        self.assertEqual(revision.timeline['captions'], before.timeline['captions'])
        undone = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertEqual(undone.timeline['sequence']['duration_ms'], end)
        redone = TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertEqual(redone.timeline['sequence']['duration_ms'], end + 5000)

    def test_visual_layer_can_start_an_empty_free_timeline(self):
        from unittest.mock import patch
        from website.external_media.services import ExternalMediaProjectPipeline
        from django.core.files.base import ContentFile

        project = ExternalMediaProject.objects.create(
            name='Sem vídeo', free_preset=self.preset, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        initial = TimelineRevisionService.ensure_initial(project, self.member)
        asset = ProjectBrollAsset.objects.create(
            project=project, original_filename='imagem.png',
            file=ContentFile(b'image', name='imagem.png'),
            media_type=ProjectBrollAsset.MediaType.IMAGE,
        )
        revision = TimelineRevisionService.add_broll(project, self.member, asset, 0)
        self.assertEqual(revision.timeline['sequence']['duration_ms'], 5000)
        self.assertEqual((revision.timeline['brolls'][0]['start_ms'], revision.timeline['brolls'][0]['end_ms']), (0, 5000))
        project.refresh_from_db()
        with patch('website.external_media.services.FFmpegRunner.run') as run:
            from tempfile import TemporaryDirectory
            from pathlib import Path
            with TemporaryDirectory() as directory:
                pipeline = ExternalMediaProjectPipeline()
                pipeline._assemble_revision_base(project, Path(directory), revision)
                self.assertTrue(any('color=c=black' in str(part) for part in run.call_args.args[0]))
        undone = TimelineRevisionService.navigate_history(project, self.member, 'undo')
        self.assertEqual(undone.pk, initial.pk)
        redone = TimelineRevisionService.navigate_history(project, self.member, 'redo')
        self.assertEqual(redone.timeline['sequence']['duration_ms'], 5000)
        approved = TimelineRevisionService.approve(project, self.member)
        self.assertTrue(approved.timeline['brolls'])

    def test_caption_design_survives_edits_and_is_used_in_approved_ass(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from website.external_media.caption_design import resolve_caption_style
        from website.external_media.services import SubtitleService
        from website.models.external_media import SubtitleStyle

        model = SubtitleStyle.objects.create(name='Estilo para o editor', font_name='Arial', font_size=61, uppercase=True)
        response = self.client.post(
            reverse('external_media_project_preview_caption_design', args=[self.project.public_id]),
            json.dumps({'track_id': self.cue.track_id, 'style_id': model.pk,
                        'design': {'color': '#EEAA44', 'alignment': 8}}),
            content_type='application/json', HTTP_X_EDITOR_VERSION=str(self.base),
            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.content)
        saved = response.json()
        self.assertEqual(saved['timeline']['caption_styles']['source']['color'], '#EEAA44')
        self.assertTrue(saved['timeline']['caption_styles']['source']['uppercase'])
        changed = self.post(self.cue, {'text': 'Trecho revisado'}, saved['editorial_version'])
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json()['timeline']['caption_styles']['source']['font_size'], 61)
        approved = TimelineRevisionService.approve(self.project, self.member)
        self.project.refresh_from_db()
        style = resolve_caption_style(self.project.render_job, approved, 'source')
        self.assertEqual(style.alignment, 8)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'legenda.ass'
            SubtitleService().write_ass(self.cue.track, path, style)
            self.assertIn('&H0044AAEE', path.read_text())
            self.assertIn('TRECHO REVISADO', path.read_text())
        model.refresh_from_db()
        self.assertNotEqual(model.primary_color, '#EEAA44')

    def test_caption_design_can_apply_font_and_wrapping_to_all_tracks(self):
        response = self.client.post(
            reverse('external_media_project_preview_caption_design', args=[self.project.public_id]),
            json.dumps({
                'track_id': self.cue.track_id, 'scope': 'all',
                'design': {'font': 'Montserrat', 'font_size': 72, 'max_characters': 10, 'max_lines': 3},
            }),
            content_type='application/json', HTTP_X_EDITOR_VERSION=str(self.base),
            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.content)
        styles = response.json()['timeline']['caption_styles']
        for role in ('source', 'translated'):
            self.assertEqual(styles[role]['font'], 'Montserrat')
            self.assertEqual(styles[role]['font_size'], 72)
            self.assertEqual(styles[role]['max_characters'], 10)
            self.assertEqual(styles[role]['max_lines'], 3)

    def test_mixer_is_available_in_finished_and_free_projects_without_music(self):
        self.project.status = ExternalMediaProject.Status.FINISHED
        self.project.save(update_fields=['status'])
        free_project = ExternalMediaProject.objects.create(
            name='Edição livre', free_preset=self.preset, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        detail = self.client.get(reverse('external_media_project_detail', args=[self.project.public_id]))
        self.assertContains(detail, 'Reabrir editor')

        for project in (self.project, free_project):
            with self.subTest(project=project.name):
                url = reverse('external_media_project_preview', args=[project.public_id])
                page = self.client.get(url)
                self.assertContains(page, 'id="editor-audio-mixer"')
                self.assertFalse(page.context['timeline']['has_music'])
                self.assertEqual(page.context['timeline']['music_volume'], float(project.editor_settings.music_volume))
                project.refresh_from_db()
                saved = self.client.post(
                    reverse('external_media_project_preview_music', args=[project.public_id]),
                    json.dumps({'audio_mix': {'buses': {'original': {'volume': .4}}}}),
                    content_type='application/json', HTTP_X_EDITOR_VERSION=str(project.editorial_version),
                    HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
                )
                self.assertEqual(saved.status_code, 200, saved.content)
                timeline = self.client.get(url).context['timeline']
                self.assertEqual(timeline['audio_mix']['buses']['original']['volume'], .4)

    def test_mixer_uses_audible_source_ranges_instead_of_captions(self):
        from website.external_media.editor_audio_mix import editor_ducking
        from website.views.external_media import preview_timeline_with_music

        narration_id = str(uuid.uuid4())
        mix = {
            'speech_source': 'narration', 'speech_analysis': {f'narration:{narration_id}': [[500, 1500]]},
            'ducking': {'enabled': True, 'base_duck_db': 6, 'hold_ms': 0, 'attack_ms': 100, 'release_ms': 200},
            'buses': {'original': {'muted': True}, 'music': {'volume': .4}, 'narration': {'volume': .8}},
        }
        revision = TimelineRevisionService.update_audio_mix(self.project, self.member, mix)
        timeline = {**revision.timeline, 'narration_clips': [
            {'id': 'clip', 'narration_id': narration_id, 'start_ms': 4000, 'end_ms': 5000,
             'source_in_ms': 1000, 'volume': .5, 'fade_in_ms': 0, 'fade_out_ms': 0},
        ]}
        result = preview_timeline_with_music(self.project, timeline)['editor_ducking']
        self.assertEqual(result['intervals'], [[4000, 4500]])
        self.assertAlmostEqual(dict(result['envelope'])[4100], 10 ** (-6 / 20))
        self.assertEqual(editor_ducking({**timeline, 'captions': []}, self.project.editor_settings), result)
        timeline['narration_clips'][0]['muted'] = True
        self.assertEqual(editor_ducking(timeline, self.project.editor_settings)['envelope'], [])

    def test_generate_captions_for_an_audio_layer_with_silence_and_timeline_offsets(self):
        from website.ai import TranscriptionSegment
        from website.models.external_media import BackgroundMusicTrack, SubtitleStyle
        music = BackgroundMusicTrack.objects.create(name='Fala', audio_file=SimpleUploadedFile('fala.wav', b'audio'))
        TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'clip_id': 'fala', 'track_id': music.pk, 'start_ms': 5000, 'end_ms': 6500, 'source_in_ms': 1000, 'layer': 0},
            {'clip_id': 'silencio', 'track_id': music.pk, 'start_ms': 6500, 'end_ms': 7500, 'layer': 0},
            {'clip_id': 'final', 'track_id': music.pk, 'start_ms': 8000, 'end_ms': 10000, 'source_in_ms': 4000, 'layer': 0},
            {'clip_id': 'outra-faixa', 'track_id': music.pk, 'start_ms': 5000, 'end_ms': 6500, 'layer': 1},
        ])
        self.project.refresh_from_db()
        style = SubtitleStyle.objects.create(name='Fonte nova', font_name='Arial')
        endpoint = reverse('external_media_project_preview_transcribe_audio', args=[self.project.public_id])
        payload = {'kind': 'music', 'clip_ids': ['final', 'silencio', 'fala'],
                   'style_id': style.pk, 'editorial_version': self.project.editorial_version}
        with patch('website.external_media.caption_audio.CaptionAudioExtractor.extract', side_effect=[[], [object()], [object()]]), \
             patch('website.external_media.services.TranscriptionService.transcribe_detailed', side_effect=[
                 [TranscriptionSegment(100, 600, 'Olá mundo', 'segment')],
                 [TranscriptionSegment(100, 600, 'Até logo', 'segment')],
             ]) as transcription:
            response = self.client.post(endpoint, json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(transcription.call_count, 2)
        cue = SubtitleCue.objects.get(track=self.cue.track, text='Olá mundo')
        self.assertEqual((cue.start_ms, cue.end_ms), (6600, 7100))
        final = SubtitleCue.objects.get(track=self.cue.track, text='Até logo')
        self.assertEqual((final.start_ms, final.end_ms), (8100, 8600))
        self.project.render_job.refresh_from_db()
        self.assertEqual(self.project.render_job.subtitle_style_id, style.pk)
        self.assertTrue(any(item['text'] == 'Olá mundo' for item in response.json()['timeline']['captions']))
        stale = self.client.post(endpoint, json.dumps(payload), content_type='application/json')
        self.assertEqual(stale.status_code, 409)

    def test_compact_split_can_be_retried_and_its_cues_are_addressable_before_reconciliation(self):
        track = SubtitleTrack.objects.create(job=self.project.render_job, language='en')
        translation = SubtitleCue.objects.create(track=track, cue_index=self.cue.cue_index,
                                                  start_ms=1000, end_ms=2000, text='One')
        split = reverse('external_media_project_preview_subtitle', args=[self.project.public_id, self.cue.pk])
        operation_id = uuid.uuid4()
        headers = dict(HTTP_X_EDITOR_VERSION=str(self.base), HTTP_X_EDITOR_OPERATION=str(operation_id),
                       HTTP_X_EDITOR_ACK='compact')
        response = self.client.post(split, '{"split_at_ms":1500}', content_type='application/json', **headers)
        self.assertEqual(response.status_code, 200, response.content)
        ack = response.json()
        self.assertNotIn('timeline', ack)
        self.assertEqual(set(ack['created_cue_ids']), {str(self.cue.track_id), str(translation.track_id)})
        alias = f'{split.rsplit("/", 2)[0]}/pending-{operation_id}-track-{track.pk}/'
        update = self.client.post(alias, '{"text":"Edited"}', content_type='application/json',
                                  HTTP_X_EDITOR_VERSION=str(ack['editorial_version']), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(update.status_code, 200, update.content)
        updated = next(cue for cue in update.json()['timeline']['captions'] if cue['id'] == ack['created_cue_ids'][str(track.pk)])
        self.assertEqual((updated['text'], updated['start_ms']), ('Edited', 1500))
        retry = self.client.post(split, '{"split_at_ms":1500}', content_type='application/json', **headers)
        self.assertEqual(retry.json(), ack)
        delete = self.client.post(alias, '{"delete":true}', content_type='application/json',
                                  HTTP_X_EDITOR_VERSION=str(update.json()['editorial_version']), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(delete.status_code, 200, delete.content)
        self.project.refresh_from_db()
        self.assertNotIn(updated['id'], [cue['id'] for cue in self.project.current_timeline_revision.timeline['captions']])
        self.assertFalse(SubtitleCue.objects.filter(pk=updated['id']).exists())

    def test_compact_ack_reduces_response_bytes_and_queries(self):
        def split(cue, version, compact):
            url = reverse('external_media_project_preview_subtitle', args=[self.project.public_id, cue.pk])
            with CaptureQueriesContext(connection) as queries:
                response = self.client.post(url, json.dumps({'split_at_ms': cue.start_ms + 500}),
                                            content_type='application/json', HTTP_X_EDITOR_VERSION=str(version),
                                            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()), HTTP_X_EDITOR_ACK=compact)
            self.assertEqual(response.status_code, 200, response.content)
            return response, len(queries)

        full, full_queries = split(self.cue, self.base, '')
        compact, compact_queries = split(self.other, full.json()['editorial_version'], 'compact')
        self.assertLess(compact_queries, full_queries)
        self.assertLess(len(compact.content), len(full.content) / 2)
        print(f'ACK full={full_queries} queries/{len(full.content)} bytes compact={compact_queries} queries/{len(compact.content)} bytes')

    def test_caption_group_moves_atomically_across_its_previous_positions(self):
        self.other.start_ms, self.other.end_ms = 2000, 3000
        self.other.save(update_fields=['start_ms', 'end_ms'])
        url = reverse('external_media_project_preview', args=[self.project.public_id]) + 'subtitles/move/'
        body = {'move_group': [{'id':self.cue.pk, 'start_ms':2000, 'end_ms':3000},
                               {'id':self.other.pk, 'start_ms':3000, 'end_ms':4000}]}
        response = self.client.post(url, json.dumps(body), content_type='application/json',
                                    HTTP_X_EDITOR_VERSION=str(self.base), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200, response.content)
        self.cue.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.cue.start_ms, self.other.start_ms), (2000, 3000))
        body['move_group'][1].update(start_ms=2500, end_ms=3500)
        response = self.client.post(url, json.dumps(body), content_type='application/json',
                                    HTTP_X_EDITOR_VERSION=str(response.json()['editorial_version']), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 400)
        self.other.refresh_from_db()
        self.assertEqual(self.other.start_ms, 3000)

    def test_premiere_rejects_stale_revision_and_pins_current_approval(self):
        revision = TimelineRevisionService.approve(self.project, self.member)
        self.project.refresh_from_db()
        self.project.status = self.project.Status.FINISHED
        self.project.save(update_fields=['status'])
        url = reverse('external_media_project_export_premiere', args=[self.project.public_id])
        with patch('website.views.external_media.enqueue_video_work', return_value='test-export') as enqueue:
            self.client.post(url, {'editorial_version': self.project.editorial_version + 1})
            enqueue.assert_not_called()
            self.assertFalse(self.project.exports.exists())
            self.client.post(url, {'editorial_version': self.project.editorial_version})
            self.assertEqual(self.project.exports.get().timeline_revision, revision.revision)
            enqueue.assert_called_once()

    def test_ambiguous_caption_is_flagged_until_it_is_edited(self):
        self.project.configuration = {
            **self.project.configuration,
            'caption_timing_review': {
                'job_id': self.project.render_job_id,
                'cues': [{'index': 1, 'text': 'Um', 'start_ms': 1000, 'end_ms': 2000}],
            },
        }
        self.project.save(update_fields=['configuration'])
        from website.external_media.preview import PreviewCompositionService
        current = self.project.current_timeline_revision
        timeline = PreviewCompositionService.compose(
            self.project, current.source_manifest, current.edit_decision_set, 99,
        )
        self.assertTrue(next(cue for cue in timeline['captions'] if cue['id'] == self.cue.pk)['timing_review_required'])
        self.cue.text = 'Um ajustado'
        self.cue.save(update_fields=['text'])
        timeline = PreviewCompositionService.compose(
            self.project, current.source_manifest, current.edit_decision_set, 100,
        )
        self.assertFalse(next(cue for cue in timeline['captions'] if cue['id'] == self.cue.pk)['timing_review_required'])

    def test_visual_edit_uses_source_previews_without_rendering_revision_proxy(self):
        from website.views.external_media import preview_revision_response

        with patch.object(TimelineRevisionService, '_enqueue_timeline_review_proxy') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                revision = TimelineRevisionService.create_video_split(self.project, self.member, 5000)
            enqueue.assert_not_called()
        response = preview_revision_response(self.project, self.member, revision)
        timeline = json.loads(response.content)['timeline']
        self.assertEqual(timeline['review_proxy_status'], 'SOURCE')
        self.assertIsNone(timeline['review_master_url'])

    def test_one_hundred_edits_are_saved_without_dispatching_video_render(self):
        with patch.object(TimelineRevisionService, '_enqueue_timeline_review_proxy') as enqueue, \
                patch('website.external_media.render_workflow.enqueue_video_work') as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                for index in range(1, 101):
                    revision = TimelineRevisionService.create_video_split(self.project, self.member, index * 80)
        enqueue.assert_not_called()
        dispatch.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, revision.pk)
        self.assertEqual(len(revision.edit_decision_set['video_splits_ms']), 100)
        self.assertIsNone(revision.timeline['review_master_url'])

    def test_hundred_edits_do_not_start_render_workflows_or_legacy_celery_task(self):
        import sys
        from types import ModuleType
        from unittest.mock import Mock
        from django.test import override_settings

        sdk = ModuleType('render_sdk')
        client = Mock()
        sdk.Render = Mock(return_value=client)
        with override_settings(RENDER_WORKFLOW_ENABLED=True, USE_S3=True, RENDER_API_KEY='test',
                               RENDER_WORKFLOW_TASK='test/process_video_work'), \
             patch('website.processing_costs.dispatch.requests.post') as render_post, \
             patch('website.external_media.tasks.create_timeline_review_proxy.apply_async') as celery_dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                for index in range(1, 101):
                    revision = TimelineRevisionService.create_video_split(self.project, self.member, index * 80)
        render_post.assert_not_called()
        celery_dispatch.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, revision.pk)
        self.assertEqual(len(revision.edit_decision_set['video_splits_ms']), 100)

    def test_existing_revision_proxy_never_replaces_live_timeline(self):
        from website.external_media.preview import ProjectProxyService, TIMELINE_REVIEW_TIMING_VERSION
        from website.models.external_media import ProjectSourceProxy
        from website.views.external_media import preview_revision_response

        revision = self.project.current_timeline_revision
        profile = ProjectProxyService._profile(self.project)
        ProjectSourceProxy.objects.create(
            project=self.project, profile=profile,
            source_id=ProjectProxyService.timeline_review_proxy_id(revision),
            source_storage_name='old-source.mp4', proxy_file='old-review.mp4',
            status=ProjectSourceProxy.Status.READY,
            metadata={'timing_version': TIMELINE_REVIEW_TIMING_VERSION,
                      'timeline_revision_id': revision.pk, 'rendered_layers': ['CAPTIONS']},
        )
        payload = json.loads(preview_revision_response(self.project, self.member, revision).content)['timeline']
        self.assertIsNone(payload['review_master_url'])
        self.assertEqual(payload['review_rendered_layers'], [])
        page = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertIsNone(page.context['timeline']['review_master_url'])
        endpoint = reverse('external_media_project_preview_revision_proxy', args=[self.project.public_id])
        self.assertEqual(self.client.get(endpoint).json()['status'], 'SOURCE')
        self.assertEqual(self.client.post(endpoint).json()['status'], 'SOURCE')

    def test_finished_template_project_can_render_its_approved_revision_again(self):
        revision = TimelineRevisionService.approve(self.project, self.member)
        self.project.refresh_from_db()
        self.project.status = self.project.Status.FINISHED
        self.project.final_render_outdated = False
        self.project.stage_started_at = timezone.now() - timedelta(hours=1)
        self.project.finished_at = timezone.now() - timedelta(minutes=30)
        self.project.save(update_fields=['status', 'final_render_outdated', 'stage_started_at', 'finished_at'])
        with patch('website.views.external_media.ExternalMediaProjectRenderView._enqueue') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse('external_media_project_preview_approve', args=[self.project.public_id]),
                    '{}', content_type='application/json',
                    HTTP_X_EDITOR_VERSION=str(self.project.editorial_version),
                    HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
                )
        self.assertEqual(response.status_code, 200)
        enqueue.assert_called_once_with(self.project.pk)
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, self.project.Status.PENDING)
        self.assertEqual(self.project.approved_timeline_revision_id, revision.pk)
        self.assertIsNone(self.project.finished_at)
        self.assertLess(self.project.stage_duration_seconds, 10)

    def test_rejected_cut_returns_the_last_saved_timeline(self):
        revision = self.project.current_timeline_revision
        response = self.client.post(
            reverse('external_media_project_preview_cut_create', args=[self.project.public_id]),
            json.dumps({'start_ms': 1200, 'end_ms': 1201}), content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(self.base), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 400)
        result = response.json()
        self.assertEqual(result['revision'], revision.revision)
        self.assertEqual(result['editorial_version'], self.base)
        self.assertEqual(result['timeline']['clips'], revision.timeline['clips'])

    def test_legacy_history_response_restores_font_metrics_from_render_job(self):
        from website.views.external_media import preview_revision_response

        self.style.font_name = 'Montserrat'
        self.style.save(update_fields=['font_name'])
        self.project.refresh_from_db()
        revision = self.project.current_timeline_revision
        revision.timeline.pop('caption_styles', None)

        response = preview_revision_response(self.project, self.member, revision)

        source = json.loads(response.content)['timeline']['caption_styles']['source']
        self.assertEqual(source['font'], 'Montserrat')
        self.assertAlmostEqual(source['font_em_scale'], 1000 / 1562)

    def test_removing_template_music_is_revisioned_and_used_by_render(self):
        from website.external_media.services import MusicService
        version = self.project.template_version
        version.music_file = SimpleUploadedFile('default.wav', b'test-music')
        version.save(update_fields=['music_file'])
        self.addCleanup(version.music_file.delete, save=False)
        initial = self.project.current_timeline_revision
        self.assertTrue(MusicService.selected_tracks(version, initial.timeline, {}))
        removed = TimelineRevisionService.update_music_tracks(self.project, self.member, [])
        self.assertNotEqual(removed.pk, initial.pk)
        self.assertEqual(removed.timeline['music_tracks'], [])
        self.assertEqual(MusicService.selected_tracks(version, removed.timeline, {}), [])
        self.project.refresh_from_db()
        restored = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertTrue(MusicService.selected_tracks(version, restored.timeline, {}))
        self.project.refresh_from_db()
        redone = TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertEqual(MusicService.selected_tracks(version, redone.timeline, {}), [])
        approved = TimelineRevisionService.approve(self.project, self.member)
        self.assertEqual(MusicService.selected_tracks(version, approved.timeline, {}), [])

    def test_removing_one_music_clip_keeps_the_other_for_render(self):
        from website.external_media.services import MusicService
        from website.models.external_media import BackgroundMusicTrack
        tracks = [BackgroundMusicTrack.objects.create(name=f'Trilha {index}', audio_file=SimpleUploadedFile(f'track-{index}.wav', b'music')) for index in range(2)]
        for track in tracks:
            self.addCleanup(track.audio_file.delete, save=False)
        revision = TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'clip_id': 'first', 'track_id': tracks[0].pk, 'start_ms': 0, 'end_ms': 5000},
            {'clip_id': 'second', 'track_id': tracks[1].pk, 'start_ms': 5000, 'end_ms': 10000},
        ])
        self.project.refresh_from_db()
        removed = TimelineRevisionService.update_music_tracks(self.project, self.member, [revision.timeline['music_tracks'][1]])
        resolved = MusicService.selected_tracks(self.project.template_version, removed.timeline, {})
        self.assertEqual([(item['id'], item['start_ms'], item['end_ms']) for item in resolved], [(tracks[1].pk, 5000, 10000)])

    def test_removing_legacy_override_and_undo_restore_the_original_track(self):
        from website.external_media.services import MusicService
        from website.models.external_media import BackgroundMusicTrack
        track = BackgroundMusicTrack.objects.create(name='Trilha antiga', audio_file=SimpleUploadedFile('legacy.wav', b'music'))
        self.addCleanup(track.audio_file.delete, save=False)
        self.project.configuration = {**self.project.configuration, 'music_override_track_id': track.pk}
        self.project.save(update_fields=['configuration'])
        removed = TimelineRevisionService.update_music_tracks(self.project, self.member, [])
        self.project.refresh_from_db()
        self.assertEqual(MusicService.selected_tracks(self.project.template_version, removed.timeline, self.project.configuration), [])
        restored = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.project.refresh_from_db()
        self.assertEqual(MusicService.selected_tracks(self.project.template_version, restored.timeline, self.project.configuration)[0]['id'], track.pk)

    def test_cached_editor_media_survives_reopening_without_enqueuing_another_job(self):
        from unittest.mock import patch
        from django.core.files.base import ContentFile
        from website.external_media.preview_artifacts import PreviewArtifactService
        source = self.project.render_job.original_video
        with patch.object(PreviewArtifactService, 'enqueue') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                first = PreviewArtifactService.request(self.project, 'waveform', source, version='v1')
                duplicate = PreviewArtifactService.request(self.project, 'waveform', source, version='v1')
            self.assertEqual(first.pk, duplicate.pk)
            enqueue.assert_called_once()
            first.file.save('peaks.json', ContentFile(b'{"schema":"connect.waveform.v1","durationMs":1000,"peaks":[0.5]}'), save=False)
            self.addCleanup(first.file.delete, save=False)
            first.status = 'READY'
            first.save(update_fields=['file', 'status'])
            with self.captureOnCommitCallbacks(execute=True):
                reopened = PreviewArtifactService.request(self.project, 'waveform', source, version='v1')
            self.assertEqual(reopened.pk, first.pk)
            self.assertEqual(reopened.file.name, first.file.name)
            enqueue.assert_called_once()

    def test_volume_and_mix_edits_reuse_the_same_picture_without_enqueuing_ffmpeg(self):
        from unittest.mock import patch
        from website.external_media.preview import ProjectProxyService
        initial = self.project.current_timeline_revision
        with patch.object(TimelineRevisionService, '_enqueue_timeline_review_proxy') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                volume = TimelineRevisionService.update_music_volume(self.project, self.member, .42)
                self.project.refresh_from_db()
                mix = TimelineRevisionService.update_audio_mix(self.project, self.member, {
                    'ducking': {'enabled': True, 'base_duck_db': 6},
                    'music_keyframes': [{'time_ms': 1200, 'gain_db': -3}],
                })
            enqueue.assert_not_called()
        self.assertEqual(volume.timeline['music_volume'], .42)
        self.assertEqual(mix.timeline['audio_mix']['music_keyframes'], [{'time_ms': 1200, 'gain_db': -3.0}])
        for changed in (volume, mix):
            self.assertEqual(ProjectProxyService.timeline_review_proxy_id(changed), ProjectProxyService.timeline_review_proxy_id(initial))

    def test_adding_music_preserves_split_clips_and_places_only_the_new_source(self):
        clips=[
            {'clip_id':'left','track_id':123,'start_ms':0,'end_ms':2000,'source_in_ms':500,'volume':.25,'audio_transition':None},
            {'clip_id':'right','track_id':123,'start_ms':4000,'end_ms':10000,'source_in_ms':2500,'volume':.8,'audio_transition':None},
        ]
        before=TimelineRevisionService.update_music_tracks(self.project,self.member,clips)
        self.project.refresh_from_db()
        original=before.timeline['music_tracks']
        revision=TimelineRevisionService.update_music_tracks(self.project,self.member,[*original,{'track_id':124}])
        after={row['clip_id']:row for row in revision.timeline['music_tracks']}
        for row in original:
            self.assertEqual(after[row['clip_id']],row)
        added=next(row for row in after.values() if row['track_id']==124)
        self.assertEqual((added['start_ms'],added['end_ms']),(2000,4000))

    def test_music_layers_preserve_transition_order_for_preview_and_render(self):
        from website.external_media.services import MusicService
        from website.models.external_media import BackgroundMusicTrack

        original = BackgroundMusicTrack.objects.create(name='Original', audio_file=SimpleUploadedFile('original.wav', b'music'))
        extra = BackgroundMusicTrack.objects.create(name='Adicional', audio_file=SimpleUploadedFile('additional.wav', b'music'))
        clips = [
            {'clip_id': 'left', 'track_id': original.pk, 'layer': 0, 'start_ms': 0, 'end_ms': 5000},
            {'clip_id': 'other', 'track_id': extra.pk, 'layer': 1, 'start_ms': 1000, 'end_ms': 9000},
            {'clip_id': 'right', 'track_id': original.pk, 'layer': 0, 'start_ms': 5000, 'end_ms': 10000,
             'audio_transition': {'type': 'CONSTANT_POWER', 'from_clip_id': 'left', 'duration_ms': 1500}},
        ]
        revision = TimelineRevisionService.update_music_tracks(self.project, self.member, clips)
        self.assertEqual([item['clip_id'] for item in revision.timeline['music_tracks']], ['left', 'right', 'other'])
        resolved = MusicService.selected_tracks(self.project.editor_settings, revision.timeline, {})
        self.assertEqual([(item['clip_id'], item['layer']) for item in resolved], [('left', 0), ('right', 0), ('other', 1)])
        self.assertEqual(resolved[1]['audio_transition']['from_clip_id'], 'left')
        self.project.refresh_from_db()
        moved = [dict(item, layer=2) if item['clip_id'] == 'right' else item for item in revision.timeline['music_tracks']]
        updated = TimelineRevisionService.update_music_tracks(self.project, self.member, moved)
        self.assertEqual(next(item for item in updated.timeline['music_tracks'] if item['clip_id'] == 'right')['audio_transition']['from_clip_id'], 'left')
        self.project.refresh_from_db()
        restored = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertEqual(next(item for item in restored.timeline['music_tracks'] if item['clip_id'] == 'right')['layer'], 0)

    def test_cutting_legacy_template_music_persists_both_clips(self):
        from website.models.external_media import BackgroundMusicTrack

        version = self.project.template_version
        version.music_file.save('legacy.wav', SimpleUploadedFile('legacy.wav', b'audio'), save=True)
        self.addCleanup(version.music_file.delete, save=False)
        tracks = [
            {'clip_id': 'legacy-null', 'track_id': 'template', 'start_ms': 0, 'end_ms': 4000},
            {'clip_id': 'right', 'track_id': 'template', 'start_ms': 4000, 'end_ms': 10000, 'source_in_ms': 4000},
        ]
        response = self.client.post(
            reverse('external_media_project_preview_music', args=[self.project.public_id]),
            json.dumps({'tracks': tracks}), content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(self.base), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.project.refresh_from_db()
        saved = self.project.current_timeline_revision.timeline['music_tracks']
        self.assertEqual([item['clip_id'] for item in saved], ['legacy-null', 'right'])
        self.assertEqual(saved[0]['track_id'], saved[1]['track_id'])
        self.assertEqual(saved[1]['source_in_ms'], 4000)
        self.assertEqual(BackgroundMusicTrack.objects.get(pk=saved[0]['track_id']).audio_file.name, version.music_file.name)

    def test_soundtrack_changes_reuse_video_proxy_without_enqueuing_video_render(self):
        from unittest.mock import patch
        from website.external_media.preview import ProjectProxyService
        current = self.project.current_timeline_revision
        with patch.object(TimelineRevisionService, '_enqueue_timeline_review_proxy') as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                revision = TimelineRevisionService.update_music_tracks(self.project, self.member, [
                    {'track_id': 123, 'start_ms': 0, 'end_ms': 5000},
                    {'track_id': 124, 'start_ms': 5000, 'end_ms': 10000,
                     'audio_transition': {'type': 'CONSTANT_POWER', 'from_track_id': 123, 'duration_ms': 2000}},
                ])
            enqueue.assert_not_called()
        self.assertEqual(ProjectProxyService.timeline_review_proxy_id(revision), ProjectProxyService.timeline_review_proxy_id(current))
        changed = TimelineRevisionService.update_music_tracks(self.project, self.member, [])
        self.assertEqual(changed.timeline['review_video_revision_id'], current.pk)

    def test_manual_framing_can_start_without_an_automatic_decision(self):
        current = self.project.current_timeline_revision
        source_id = current.source_manifest['sources'][0]['id']
        TimelineRevisionService.create_video_split(self.project, self.member, 5000)
        revision = TimelineRevisionService.update_transform(
            self.project, self.member, f'reframe-source-{source_id}', {
                'scale': 1.35, 'x': .2, 'y': -.1, 'rotation': 45, 'fit': 'contain',
                'segment_start_ms': 0, 'segment_end_ms': 5000,
            },
        )
        clips = revision.timeline['clips']
        self.assertEqual(clips[0]['timeline_out_ms'], 5000)
        transform = next(item for item in clips[0]['effects'] if item['type'] == 'transform')
        self.assertEqual(transform['scale'], 1.35)
        self.assertEqual(transform['rotation'], 45)
        self.assertEqual(transform['fit'], 'contain')
        self.assertFalse(any(item['type'] == 'transform' for item in clips[1]['effects']))

    def test_manual_framing_rejects_a_source_outside_the_revision(self):
        with self.assertRaisesMessage(ValueError, 'Enquadramento não encontrado'):
            TimelineRevisionService.update_transform(
                self.project, self.member, 'reframe-source-unknown', {'scale': 1.35},
            )
        self.project.refresh_from_db()
        self.assertEqual(self.project.editorial_version, self.base)

    def test_manual_take_keeps_automatic_plan_and_master_available_after_reload(self):
        from copy import deepcopy
        from website.views.external_media import preview_timeline_with_music
        current = self.project.current_timeline_revision
        source_id = current.source_manifest['sources'][0]['id']
        decisions = deepcopy(current.edit_decision_set)
        automatic = {
            'id': 'automatic-take', 'type': 'reframe', 'source_id': source_id,
            'origin': 'AUTO', 'enabled': True, 'metadata': {},
            'plan_reference': {'plan': {'crop_width': 300, 'crop_height': 500,
                                      'keyframes': [{'time_seconds': 0, 'x': 70, 'y': 30}]}},
        }
        decisions['operations'].append(automatic)
        TimelineRevisionService._create(self.project, current.source_manifest, decisions, 'Auto', self.member, current)
        self.project.refresh_from_db()
        TimelineRevisionService.create_video_split(self.project, self.member, 5000)
        revision = TimelineRevisionService.update_transform(
            self.project, self.member, automatic['id'], {
                'scale': 1.4, 'x': .3, 'y': 0,
                'segment_start_ms': 0, 'segment_end_ms': 5000,
            },
        )
        self.assertEqual(revision.edit_decision_set['operations'][0], automatic)
        self.assertFalse(any(effect['type'] == 'transform' for effect in revision.timeline['clips'][1]['effects']))
        self.project.refresh_from_db()
        payload = preview_timeline_with_music(self.project, self.project.current_timeline_revision.timeline)
        self.assertIsNone(payload['review_master_url'])
        self.assertEqual(payload['framing_master_url'], reverse(
            'external_media_project_preview_master', args=[self.project.public_id],
        ))
        self.assertNotIn('framing_master_url', self.project.current_timeline_revision.timeline)
        self.assertEqual(next(item for item in payload['decisions'] if item['id'] == automatic['id']), automatic)
        response = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['timeline']['framing_master_url'], payload['framing_master_url'])
        self.assertIsNone(response.context['timeline']['review_master_url'])

    def test_sequential_edits_survive_reload_and_preserve_other_cues(self):
        first = self.post(self.cue, {'end_ms': 1800})
        self.assertEqual(first.status_code, 200)
        second = self.post(self.other, {'end_ms': 3800}, first.json()['editorial_version'])
        self.assertEqual(second.status_code, 200)
        self.project.refresh_from_db()
        captions = {item['id']: item for item in self.project.current_timeline_revision.timeline['captions']}
        self.assertEqual(captions[self.cue.pk]['end_ms'], 1800)
        self.assertEqual(captions[self.other.pk]['end_ms'], 3800)
        self.cue.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.cue.end_ms, self.other.end_ms), (1800, 3800))

    def test_stale_command_cannot_overwrite_a_newer_edit(self):
        self.assertEqual(self.post(self.cue, {'end_ms': 1700}).status_code, 200)
        self.assertEqual(self.post(self.cue, {'end_ms': 1900}).status_code, 409)
        self.cue.refresh_from_db()
        self.assertEqual(self.cue.end_ms, 1700)

    def test_retry_after_commit_returns_receipt_without_duplicate_revision(self):
        operation = uuid.uuid4()
        first = self.post(self.cue, {'end_ms': 1800}, operation=operation)
        count = self.project.timeline_revisions.count()
        retry = self.post(self.cue, {'end_ms': 1800}, operation=operation)
        self.assertEqual(first.json(), retry.json())
        self.assertEqual(self.project.timeline_revisions.count(), count)
        self.assertEqual(PreviewOperation.objects.filter(project=self.project).count(), 1)

    def test_operation_id_cannot_be_reused_with_different_content(self):
        operation = uuid.uuid4()
        self.post(self.cue, {'end_ms': 1800}, operation=operation)
        self.assertEqual(self.post(self.cue, {'end_ms': 1900}, operation=operation).status_code, 409)

    def test_invalid_save_creates_no_receipt_and_does_not_advance_version(self):
        self.assertEqual(self.post(self.cue, {'end_ms': 1000}).status_code, 400)
        self.project.refresh_from_db()
        self.assertEqual(self.project.editorial_version, self.base)
        self.assertFalse(PreviewOperation.objects.filter(project=self.project).exists())

    def test_undo_moves_revision_back_but_increases_concurrency_version(self):
        before = self.project.current_timeline_revision_id
        saved = self.post(self.cue, {'end_ms': 1800}).json()
        undone = self.client.post(
            reverse('external_media_project_preview_undo', args=[self.project.public_id]), '{}',
            content_type='application/json', HTTP_X_EDITOR_VERSION=str(saved['editorial_version']),
            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(undone.status_code, 200)
        self.assertGreater(undone.json()['editorial_version'], saved['editorial_version'])
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, before)
        self.cue.refresh_from_db()
        self.assertEqual(self.cue.end_ms, 2000)
        self.assertEqual(self.post(self.cue, {'end_ms': 1900}, saved['editorial_version']).status_code, 409)

    def test_edits_are_rejected_while_final_render_is_in_progress(self):
        self.project.status = ExternalMediaProject.Status.PROCESSING
        self.project.save(update_fields=['status'])
        self.assertEqual(self.post(self.cue, {'end_ms': 1800}).status_code, 409)
        self.cue.refresh_from_db()
        self.assertEqual(self.cue.end_ms, 2000)

    def test_legacy_client_cannot_change_cues_during_render(self):
        self.project.status = ExternalMediaProject.Status.PROCESSING
        self.project.save(update_fields=['status'])
        response = self.client.post(
            reverse('external_media_project_preview_subtitle', args=[self.project.public_id, self.cue.pk]),
            json.dumps({'end_ms': 1800}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)

    def test_approval_pins_the_confirmed_revision_and_blocks_later_edits(self):
        saved = self.post(self.cue, {'end_ms': 1800}).json()
        approval_url = reverse('external_media_project_preview_approve', args=[self.project.public_id])
        stale = self.client.post(
            approval_url, '{}', content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(self.base), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(stale.status_code, 409)
        approved = self.client.post(
            approval_url, '{}', content_type='application/json',
            HTTP_X_EDITOR_VERSION=str(saved['editorial_version']), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
        )
        self.assertEqual(approved.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, self.project.approved_timeline_revision_id)
        self.assertEqual(approved.json()['approved_revision'], saved['revision'])
        self.assertEqual(self.post(self.cue, {'end_ms': 1900}, saved['editorial_version']).status_code, 409)

    def test_partial_overlay_preserves_other_position_fields(self):
        revision = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {
            'type': 'TEXT', 'start_ms': 1000, 'end_ms': 2000, 'content': {'text': 'Texto'},
            'position': {'x': .5, 'y': .7, 'width': .4},
        }, create=True)
        updated = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {'position': {'x': .8}})
        overlay = next(item for item in updated.timeline['overlays'] if item['id'] == 'text-1')
        self.assertEqual(overlay['position'], {'x': .8, 'y': .7, 'width': .4})
        self.assertEqual((overlay['start_ms'], overlay['end_ms']), (1000, 2000))

    def test_transition_json_survives_revisions_and_only_outer_edges_survive_split(self):
        transitions = {
            'in': {'duration_ms': 800, 'effects': [{'type': 'wipe', 'direction': 'right'}]},
            'out': {'duration_ms': 600, 'effects': [{'type': 'zoom', 'scale': 1.3}]},
        }
        revision = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {
            'type': 'TEXT', 'start_ms': 1000, 'end_ms': 3000, 'content': {'text': 'Texto'},
            'position': {'x': .7, 'y': .65}, 'transitions': transitions,
        }, create=True)
        duplicate = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {'duplicate': True})
        self.assertEqual(duplicate.timeline['overlays'][1]['transitions'], revision.timeline['overlays'][0]['transitions'])
        split = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {'split_at_ms': 2000})
        left, right = (next(item for item in split.timeline['overlays'] if item['id'].startswith(prefix))
                       for prefix in ('text-1', 'text-1-split'))
        self.assertEqual(set(left['transitions']), {'in'})
        self.assertEqual(set(right['transitions']), {'out'})
        self.assertEqual(left['position'], right['position'])
        removed = TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-1', {'transitions': {}})
        self.assertEqual(removed.timeline['overlays'][0]['transitions'], {})
        undone = TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.assertEqual(undone.timeline['overlays'][0]['transitions'], left['transitions'])
        redone = TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.assertEqual(redone.timeline['overlays'][0]['transitions'], {})

    def test_broll_transition_follows_move_trim_and_duplication(self):
        asset = ProjectBrollAsset.objects.create(
            project=self.project, file='broll-test.mp4', original_filename='broll-test.mp4',
            media_type=ProjectBrollAsset.MediaType.VIDEO, duration_ms=2000,
        )
        created = TimelineRevisionService.add_broll(self.project, self.member, asset, 1000)
        clip_id = created.timeline['brolls'][0]['id']
        updated = TimelineRevisionService.mutate_broll(self.project, self.member, clip_id, {'transitions': {
            'in': {'duration_ms': 800, 'effects': [{'type': 'zoom', 'scale': .8}]},
            'out': {'duration_ms': 500, 'effects': [{'type': 'slide', 'direction': 'bottom'}]},
        }, 'blend_mode': 'screen', 'opacity': .8})
        moved = TimelineRevisionService.mutate_broll(self.project, self.member, clip_id, {
            'start_ms': 3000, 'end_ms': 3500, 'layer': 1,
        })
        self.assertEqual(moved.timeline['brolls'][0]['transitions'], updated.timeline['brolls'][0]['transitions'])
        self.assertEqual(moved.timeline['brolls'][0]['transform'], updated.timeline['brolls'][0]['transform'])
        copied = TimelineRevisionService.mutate_broll(self.project, self.member, clip_id, {'duplicate': True})
        self.assertEqual(copied.timeline['brolls'][1]['transitions'], moved.timeline['brolls'][0]['transitions'])
        self.assertEqual(copied.timeline['brolls'][1]['start_ms'], 3500)
        self.assertEqual((copied.timeline['brolls'][1]['blend_mode'], copied.timeline['brolls'][1]['opacity']), ('screen', .8))
        deleted = TimelineRevisionService.mutate_broll(self.project, self.member, clip_id, {}, delete=True)
        self.assertEqual(len(deleted.timeline['brolls']), 1)


class EditorConcurrentPersistenceTests(EditorFixture, TransactionTestCase):
    def test_same_base_concurrent_requests_only_commit_one_operation(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Requires PostgreSQL row locks')
        for same_element in (False, True):
            with self.subTest(same_element=same_element):
                self.project.refresh_from_db()
                base = self.project.editorial_version
                barrier = Barrier(2)

                def edit(cue_id, end):
                    close_old_connections()
                    try:
                        request = RequestFactory().post(
                            '/preview/subtitles/', json.dumps({'end_ms': end}), content_type='application/json',
                            HTTP_X_EDITOR_VERSION=str(base), HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()),
                        )
                        request.user = self.user
                        barrier.wait(timeout=10)
                        return ExternalMediaProjectPreviewSubtitleView.as_view()(
                            request, public_id=self.project.public_id, cue_id=cue_id,
                        ).status_code
                    finally:
                        close_old_connections()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(edit, self.cue.pk, 1550 if same_element else 1600)
                    second = pool.submit(edit, self.cue.pk if same_element else self.other.pk, 1800 if same_element else 3600)
                    self.assertEqual(sorted([first.result(timeout=20), second.result(timeout=20)]), [200, 409])
