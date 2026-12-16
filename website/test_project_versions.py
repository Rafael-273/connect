import json
import uuid
from unittest.mock import patch
from urllib.parse import urlparse

from django.core.files.base import ContentFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from website.external_media.preview import TimelineRevisionService
from website.models.external_media import (
    ExternalMediaProject, ProjectSourceProxy, ProxyProfile, SubtitleCue,
)
from website.test_editor_persistence import EditorFixture


class ProjectVersionsTests(EditorFixture, TestCase):
    def url(self, project=None):
        return reverse('external_media_project_versions', args=[(project or self.project).public_id])

    def branch(self, source=None, **data):
        response = self.client.post(self.url(source), {
            'action': 'duplicate', 'name': 'Segunda semana', **data,
        })
        self.assertEqual(response.status_code, 200, response.content)
        public_id = urlparse(response.json()['url']).path.rstrip('/').split('/')[-2]
        return ExternalMediaProject.objects.get(public_id=public_id)

    def test_existing_project_is_original_without_any_new_row(self):
        self.assertContains(self.client.get(self.url()), 'Original')
        self.assertContains(self.client.get(reverse('external_media_project_preview', args=[self.project.public_id])),
                            'editor-versions-open')
        self.assertEqual(ExternalMediaProject.objects.count(), 1)
        self.assertEqual(self.project.edition_name, 'Original')

    def test_fork_from_branch_shares_media_and_does_not_create_dashboard_cards(self):
        original = self.project.block_media.get()
        with patch.object(original.file.storage, 'save', side_effect=AssertionError('unexpected copy')):
            branch = self.branch(editorial_version=self.base)
            grandchild = self.branch(branch, name='Terceira semana')
        self.assertEqual(branch.version_root, self.project)
        self.assertEqual(grandchild.version_root, self.project)
        self.assertEqual(grandchild.version_origin, branch.public_id)
        self.assertEqual(branch.block_media.get().file.name, original.file.name)
        self.assertNotEqual(branch.block_media.get().pk, original.pk)
        self.assertNotEqual(branch.render_job_id, self.project.render_job_id)
        self.assertEqual(branch.current_timeline_revision.timeline['sequence'],
                         self.project.current_timeline_revision.timeline['sequence'])
        dashboard = self.client.get(reverse('external_media_dashboard'))
        self.assertEqual(list(dashboard.context['projects']), [self.project])
        self.assertContains(self.client.get(self.url()), 'Terceira semana')

    def test_branch_reuses_ready_proxy_and_rename_keeps_the_same_editor(self):
        source_id = f'project-media-{self.project.block_media.get().pk}'
        profile = ProxyProfile.objects.create(code='version-qa', name='Proxy QA')
        original_proxy = ProjectSourceProxy.objects.create(
            project=self.project, profile=profile, source_id=source_id,
            source_storage_name=self.project.block_media.get().file.name,
            proxy_file='external_media/shared-proxies/qa.mp4', duration_ms=10000,
            status=ProjectSourceProxy.Status.READY,
        )
        branch = self.branch()
        branch_proxy = branch.source_proxies.get()
        self.assertEqual(branch_proxy.proxy_file.name, original_proxy.proxy_file.name)
        self.assertEqual(branch_proxy.source_id, f'project-media-{branch.block_media.get().pk}')
        response = self.client.post(self.url(branch), {'action': 'rename', 'name': 'Semana final'})
        self.assertEqual(response.json()['url'], reverse('external_media_project_preview', args=[branch.public_id]))
        branch.refresh_from_db()
        self.assertEqual(branch.edition_name, 'Semana final')
        self.assertEqual(ExternalMediaProject.objects.count(), 2)

    def test_adapted_manual_take_reuses_upload_preview_and_thumbnail(self):
        upload = self.project.block_media.get()
        upload.preview_file.save('proxy.mp4', ContentFile(b'lightweight-proxy'), save=False)
        upload.thumbnail.save('thumbnail.jpg', ContentFile(b'jpeg-thumbnail'), save=False)
        upload.preview_status = upload.PreviewStatus.READY
        upload.save(update_fields=['preview_file', 'thumbnail', 'preview_status'])
        TimelineRevisionService.insert_video(self.project, self.member, upload.pk, 1000, 2000)
        branch = self.branch(action='adapt', format='reels', framing='preserve')
        copied_upload = branch.block_media.get()
        self.assertEqual(copied_upload.preview_file.name, upload.preview_file.name)
        self.assertFalse(branch.source_proxies.exists())

        page = self.client.get(reverse('external_media_project_preview', args=[branch.public_id]))
        asset = next(item for item in page.context['timeline']['assets'] if '-manual-' in item['id'])
        media_url = reverse('external_media_project_media_preview', args=[branch.public_id, copied_upload.pk])
        self.assertEqual(urlparse(asset['url']).path, media_url)
        self.assertTrue(asset['has_preview_thumbnail'])
        alias_url = reverse('external_media_project_preview_source', args=[branch.public_id, asset['id']])
        for url in (asset['url'], alias_url):
            response = self.client.get(url, HTTP_RANGE='bytes=0-4')
            self.assertEqual(response.status_code, 206)
            self.assertEqual(b''.join(response.streaming_content), b'light')
            response = self.client.get(url, {'thumbnail': '1'})
            self.assertEqual(b''.join(response.streaming_content), b'jpeg-thumbnail')

    def test_adapted_manual_take_resolves_the_copied_source_proxy(self):
        upload = self.project.block_media.get()
        proxy = ProjectSourceProxy.objects.create(
            project=self.project, profile=ProxyProfile.objects.create(code='manual-qa', name='Proxy QA'),
            source_id=f'project-media-{upload.pk}', source_storage_name=upload.file.name,
            duration_ms=upload.duration_ms, status=ProjectSourceProxy.Status.READY,
        )
        proxy.proxy_file.save('proxy.mp4', ContentFile(b'lightweight-proxy'))
        TimelineRevisionService.insert_video(self.project, self.member, upload.pk, 1000, 2000)
        branch = self.branch(action='adapt', format='reels', framing='preserve')
        page = self.client.get(reverse('external_media_project_preview', args=[branch.public_id]))
        asset = next(item for item in page.context['timeline']['assets'] if '-manual-' in item['id'])
        copied_proxy = branch.source_proxies.get()
        self.assertEqual(copied_proxy.proxy_file.name, proxy.proxy_file.name)
        self.assertEqual(urlparse(asset['url']).path, reverse(
            'external_media_project_preview_source', args=[branch.public_id, copied_proxy.source_id],
        ))
        alias_url = reverse('external_media_project_preview_source', args=[branch.public_id, asset['id']])
        response = self.client.get(alias_url, HTTP_RANGE='bytes=0-4')
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b''.join(response.streaming_content), b'light')

    def test_branch_can_play_shared_original_while_proxy_is_unavailable(self):
        branch = self.branch()
        source_id = f'project-media-{branch.block_media.get().pk}'
        url = reverse('external_media_project_preview_source', args=[branch.public_id, source_id])
        response = self.client.get(url, HTTP_RANGE='bytes=0-3')
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b''.join(response.streaming_content), b'fake')

    def test_dashboard_version_choices_and_single_project_opening(self):
        single_dashboard = self.client.get(reverse('external_media_dashboard'))
        self.assertNotContains(single_dashboard, 'data-version-picker=')
        branch = self.branch(name='Reels')
        dashboard = self.client.get(reverse('external_media_dashboard'))
        self.assertContains(dashboard, 'data-version-picker=', count=2)
        response = self.client.get(self.url(), {'choices': '1'})
        self.assertEqual(response.status_code, 200)
        versions = response.json()['versions']
        self.assertEqual([item['name'] for item in versions], ['Original', 'Reels'])
        self.assertEqual(versions[1]['url'], reverse('external_media_project_preview', args=[branch.public_id]))

    def test_dashboard_opens_final_page_when_all_versions_are_finished(self):
        branch = self.branch(name='Reels')
        dashboard = reverse('external_media_dashboard')
        self.project.status = self.project.Status.FINISHED
        self.project.save(update_fields=['status'])
        self.assertContains(self.client.get(dashboard), 'data-version-picker=', count=2)
        branch.status = branch.Status.FINISHED
        branch.save(update_fields=['status'])
        response = self.client.get(dashboard)
        self.assertNotContains(response, 'data-version-picker=')
        self.assertContains(response, reverse('external_media_project_detail', args=[self.project.public_id]))
        self.project.status = self.project.Status.AWAITING_REVIEW
        self.project.save(update_fields=['status'])
        self.assertContains(self.client.get(dashboard), 'data-version-picker=', count=2)

    def test_finished_detail_lists_rendered_versions_and_historical_renders(self):
        from website.models.external_media import ExternalMediaJob, MediaAsset

        branch = self.branch(name='Reels')
        pending = self.branch(name='Em edição')
        self.project.status = self.project.Status.FINISHED
        self.project.save(update_fields=['status'])
        branch.status = branch.Status.FINISHED
        branch.save(update_fields=['status'])
        for edition in (self.project, branch):
            job = edition.render_job
            job.status = ExternalMediaJob.Status.FINISHED
            job.processing_project = edition
            job.save(update_fields=['status', 'processing_project'])
            MediaAsset.objects.create(job=job, kind=MediaAsset.Kind.VIDEO, language='pt', file='video.mp4')
        old_job = self.make_job()
        old_job.processing_project = branch
        old_job.save(update_fields=['processing_project'])
        old_video = MediaAsset.objects.create(job=old_job, kind=MediaAsset.Kind.VIDEO, language='pt', file='old.mp4')
        for edition in (self.project, branch):
            response = self.client.get(reverse('external_media_project_detail', args=[edition.public_id]))
            self.assertContains(response, 'Renderizações das versões')
            self.assertContains(response, 'Original')
            self.assertContains(response, 'Reels')
            self.assertContains(response, reverse('external_media_asset', args=[old_job.public_id, old_video.pk]))
            self.assertNotContains(response, pending.edition_name)

    def test_autosave_and_approval_are_scoped_to_the_selected_version(self):
        branch = self.branch()
        cue = branch.render_job.subtitle_tracks.get().cues.first()
        response = self.client.post(
            reverse('external_media_project_preview_subtitle', args=[branch.public_id, cue.pk]),
            json.dumps({'text': 'Editado na versão'}), content_type='application/json',
            HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()), HTTP_X_EDITOR_VERSION=str(branch.editorial_version),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.cue.refresh_from_db()
        cue.refresh_from_db()
        self.assertEqual(self.cue.text, 'Um')
        self.assertEqual(cue.text, 'Editado na versão')
        approved = TimelineRevisionService.approve(branch, self.member)
        self.project.refresh_from_db()
        self.assertEqual(self.project.editorial_version, self.base)
        self.assertIsNone(self.project.approved_timeline_revision_id)
        self.assertEqual(approved.project_id, branch.pk)
        self.assertEqual(ExternalMediaProject.objects.count(), 2)

    def test_version_actions_reject_stale_editor_and_unauthorized_member(self):
        response = self.client.post(self.url(), {
            'action': 'duplicate', 'name': 'Segunda semana', 'editorial_version': self.base + 1,
        })
        self.assertEqual(response.status_code, 409)
        self.member.ministry_memberships.all().delete()
        response = self.client.post(self.url(), {'action': 'duplicate', 'name': 'Segunda semana'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ExternalMediaProject.objects.count(), 1)

    def test_deleting_a_branch_preserves_sibling_media_and_lineage(self):
        branch = self.branch()
        sibling = self.branch(branch)
        original_file = branch.block_media.get().file
        cue_ids = list(branch.render_job.subtitle_tracks.get().cues.values_list('pk', flat=True))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('external_media_project_delete', args=[branch.public_id]))
        self.assertRedirects(response, self.url())
        self.assertFalse(ExternalMediaProject.all_objects.filter(pk=branch.pk).exists())
        self.assertFalse(SubtitleCue.objects.filter(pk__in=cue_ids).exists())
        self.assertTrue(original_file.storage.exists(original_file.name))
        self.assertTrue(self.project.block_media.exists())
        sibling.refresh_from_db()
        self.assertEqual(sibling.version_origin, branch.public_id)
        self.assertTrue(sibling.block_media.exists())

    @patch('website.external_media.format_adaptation.target_caption_template', return_value=None)
    def test_adapt_both_directions_and_custom_preserves_timeline_clocks(self, caption_template):
        from website.external_media.format_adaptation import adapted_preset

        self.project.render_job.preset = adapted_preset(self.preset, 'Telão', 3840, 1200)
        self.project.render_job.save(update_fields=['preset'])
        TimelineRevisionService.create_manual_cut(self.project, self.member, 5000, 6500)
        TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'track_id': 'template', 'clip_id': 'music', 'start_ms': 0, 'end_ms': 4000, 'volume': .3},
        ])
        original = TimelineRevisionService.mutate_overlay(self.project, self.member, 'graphic', {
            'graphic_version': 1, 'content': {'text': 'Agenda da semana'},
            'start_ms': 500, 'end_ms': 2500,
            'position': {'x': .88, 'y': .8, 'box_width': 1900},
            'keyframes': [{'time_ms': 0, 'x': 1.2}, {'time_ms': 800, 'x': .8}],
            'transitions': {'in': {'duration_ms': 300, 'easing': 'ease_in_out',
                                   'effects': [{'type': 'slide', 'direction': 'right'}]}},

        }, create=True)
        vertical = self.branch(action='adapt', format='reels', framing='preserve')
        horizontal = self.branch(vertical, action='adapt', format='horizontal', framing='contain')
        custom = self.branch(horizontal, action='adapt', format='custom', width=640, height=480, framing='center')
        for branch, size in ((vertical, (1080, 1920)), (horizontal, (1920, 1080)), (custom, (640, 480))):
            timeline = branch.current_timeline_revision.timeline
            self.assertEqual((timeline['sequence']['width'], timeline['sequence']['height']), size)
            self.assertEqual((branch.editor_settings.preset.width, branch.editor_settings.preset.height), size)
            self.assertEqual(branch.render_job.preset, branch.editor_settings.preset)
            self.assertEqual(branch.template_version, self.project.template_version)
            self.assertEqual(timeline['sequence']['duration_ms'], original.timeline['sequence']['duration_ms'])
            self.assertEqual([clip['timeline_in_ms'] for clip in timeline['clips']],
                             [clip['timeline_in_ms'] for clip in original.timeline['clips']])
            self.assertEqual([cue['text'] for cue in timeline['captions']],
                             [cue['text'] for cue in original.timeline['captions']])
            self.assertEqual(timeline['music_tracks'], original.timeline['music_tracks'])
            self.assertEqual(timeline['sequence']['duration_ms'], 8500)
            graphic = timeline['overlays'][0]
            self.assertEqual(graphic['transitions'], original.timeline['overlays'][0]['transitions'])
            self.assertEqual([point['time_ms'] for point in graphic['keyframes']], [0, 800])
            self.assertGreater(graphic['keyframes'][0]['x'], 1)
        self.assertGreaterEqual(vertical.render_job.subtitle_style.margin_bottom, 384)
        self.assertEqual(original.timeline['sequence']['width'], 3840)

    def test_adapted_take_can_rotate_back_with_full_source_framing(self):
        original = self.project.current_timeline_revision
        source_id = original.timeline['clips'][0]['asset_id']
        TimelineRevisionService.update_transform(self.project, self.member, f'reframe-source-{source_id}', {
            'rotation': 90, 'scale': 1.3, 'x': .3,
        })
        branch = self.branch(action='adapt', format='reels', framing='preserve')
        current = branch.current_timeline_revision
        clip = current.timeline['clips'][0]
        self.assertEqual(clip['effects'][0]['rotation'], 90)
        decision = next(item for item in current.edit_decision_set['operations'] if item['type'] == 'reframe')
        updated = TimelineRevisionService.update_transform(branch, self.member, decision['id'], {
            'rotation': 0, 'scale': 1, 'x': 0, 'y': 0, 'fit': 'contain',
            'segment_start_ms': clip['master_in_ms'], 'segment_end_ms': clip['master_out_ms'],
        })
        self.assertEqual(updated.timeline['clips'][0]['effects'], [
            {'type': 'transform', 'rotation': 0, 'scale': 1, 'x': 0, 'y': 0, 'fit': 'contain'},
        ])
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision.timeline['clips'][0]['effects'][0]['rotation'], 90)

    def test_adaptation_preserves_relative_text_spacing(self):
        from website.external_media.format_adaptation import _adapt_overlays

        items = [
            {'id': 'title', 'type': 'TEXT', 'graphic_version': 1,
             'position': {'x': .5, 'y': .65, 'scale': 1, 'box_width': 500},
             'style': {'font_size': 80}, 'keyframes': [{'time_ms': 100, 'y': .65}]},
            {'id': 'subtitle', 'type': 'TEXT', 'graphic_version': 1,
             'position': {'x': .5, 'y': .72, 'scale': 1, 'box_width': 500},
             'style': {'font_size': 50}, 'keyframes': [{'time_ms': 100, 'y': .72}]},
        ]
        _adapt_overlays(items, {'width': 1080, 'height': 1920}, 3840, 1200)
        pixel_gap = (items[1]['position']['y'] - items[0]['position']['y']) * 1200
        original_gap = (.72 - .65) * 1920
        self.assertAlmostEqual(pixel_gap, original_gap * 1200 / 1920)
        self.assertAlmostEqual(items[1]['keyframes'][0]['y'] - items[0]['keyframes'][0]['y'],
                               items[1]['position']['y'] - items[0]['position']['y'])
        self.assertAlmostEqual(items[0]['position']['scale'], .5625)

    def test_adaptation_uses_matching_published_caption_template(self):
        from website.models.external_media import MediaTemplate, MediaTemplateVersion, RenderPreset, SubtitleStyle

        preset = RenderPreset.objects.create(name='Telão QA', code='telao-qa', width=3840, height=1200)
        style = SubtitleStyle.objects.create(name='Legenda telão QA', font_size=72)
        translated = SubtitleStyle.objects.create(name='Legenda traduzida telão QA', font_size=60)
        template = MediaTemplate.objects.create(name='Template telão QA', slug='telao-qa')
        MediaTemplateVersion.objects.create(
            template=template, version=1, status=MediaTemplateVersion.Status.PUBLISHED,
            preset=preset, subtitle_style=style, translated_subtitle_style=translated,
        )
        branch = self.branch(action='adapt', format='screen', framing='preserve')
        self.assertEqual(branch.render_job.subtitle_style, style)
        self.assertEqual(branch.render_job.translated_subtitle_style, translated)
        self.assertEqual(branch.current_timeline_revision.timeline['caption_styles']['source']['font_size'], 72)
        self.assertEqual(self.project.render_job.subtitle_style, self.style)

    def test_ambiguous_caption_templates_use_adapted_original_style(self):
        from website.external_media.format_adaptation import target_caption_template
        from website.models.external_media import MediaTemplate, MediaTemplateVersion, RenderPreset, SubtitleStyle

        preset = RenderPreset.objects.create(name='Formato exclusivo QA', code='formato-exclusivo-qa', width=832, height=608)
        for number in (1, 2):
            style = SubtitleStyle.objects.create(name=f'Estilo exclusivo {number}')
            template = MediaTemplate.objects.create(name=f'Template exclusivo {number}', slug=f'template-exclusivo-{number}')
            MediaTemplateVersion.objects.create(
                template=template, status=MediaTemplateVersion.Status.PUBLISHED,
                preset=preset, subtitle_style=style,
            )
        self.assertIsNone(target_caption_template(self.project, 832, 608))
        branch = self.branch(action='adapt', format='custom', width=832, height=608, framing='preserve')
        self.assertTrue(branch.render_job.subtitle_style.name.startswith('Legenda adaptada'))

    def test_custom_format_validation_does_not_create_partial_version(self):
        response = self.client.post(self.url(), {
            'action': 'adapt', 'name': 'Inválida', 'format': 'custom',
            'width': '1081', 'height': '0', 'framing': 'center',
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ExternalMediaProject.objects.count(), 1)

    @patch('website.views.external_media.enqueue_render_project')
    def test_two_queued_versions_keep_separate_approved_snapshots(self, enqueue):
        branches = [self.branch(name=name) for name in ['Primeira', 'Segunda']]
        for branch in branches:
            response = self.client.post(
                reverse('external_media_project_preview_approve', args=[branch.public_id]),
                '{}', content_type='application/json',
                HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()), HTTP_X_EDITOR_VERSION=str(branch.editorial_version),
            )
            self.assertEqual(response.status_code, 200, response.content)
            branch.refresh_from_db()
            self.assertEqual(branch.approved_timeline_revision.project_id, branch.pk)
            self.assertEqual(branch.status, branch.Status.PENDING)
            enqueue.assert_called_with(branch.pk, 'render', require_new=True)
        self.assertNotEqual(branches[0].render_job_id, branches[1].render_job_id)
        self.assertNotEqual(branches[0].approved_timeline_revision_id, branches[1].approved_timeline_revision_id)

    def test_reapproval_preserves_previous_completed_render(self):
        from website.models.external_media import MediaAsset

        branch = self.branch()
        job = branch.render_job
        job.status = job.Status.FINISHED
        job.save(update_fields=['status'])
        asset = MediaAsset.objects.create(job=job, kind=MediaAsset.Kind.VIDEO, file='finished.mp4')
        approved = TimelineRevisionService.approve(branch, self.member)
        branch.refresh_from_db()
        self.assertNotEqual(branch.render_job_id, job.pk)
        self.assertEqual(job.assets.get(), asset)
        self.assertContains(self.client.get(self.url(branch)), 'Baixar')
        self.assertEqual(approved.timeline['captions'][0]['id'],
                         branch.render_job.subtitle_tracks.get().cues.first().pk)

    @patch('website.views.external_media.enqueue_video_work')
    @patch('website.external_media.version_reframe.analyze_take')
    def test_smart_reframe_saves_editable_plan_on_branch_only(self, analyze, enqueue):
        from website.external_media.version_reframe import run

        analyze.return_value = {
            'analysis_width': 1920, 'analysis_height': 1080,
            'plan': {'crop_width': 608, 'crop_height': 1080, 'keyframes': [{'x': 700, 'y': 0, 'time_seconds': 0}]},
        }
        branch = self.branch(action='adapt', format='reels', framing='preserve', smart_reframe='1')
        enqueue.assert_called_once_with('version-reframe', branch.pk, branch.current_timeline_revision_id)
        self.assertEqual(run(branch.pk, branch.current_timeline_revision_id), {'applied': 1})
        branch.refresh_from_db()
        self.assertEqual(branch.configuration['smart_reframe_status'], 'ready')
        decision = next(item for item in branch.current_timeline_revision.timeline['decisions'] if item['type'] == 'reframe')
        self.assertEqual(decision['plan_reference'], analyze.return_value)
        adjusted = TimelineRevisionService.update_transform(branch, self.member, decision['id'], {'scale': 1.2})
        transformed = next(item for item in adjusted.timeline['decisions'] if item['id'] == decision['id'])
        self.assertEqual(transformed['metadata']['manual_transform']['scale'], 1.2)
        self.project.refresh_from_db()
        self.assertFalse(any(item['type'] == 'reframe' for item in self.project.current_timeline_revision.timeline['decisions']))

    @patch('website.views.external_media.enqueue_video_work')
    @patch('website.external_media.version_reframe.analyze_take', return_value=None)
    def test_smart_reframe_fallback_preserves_initial_timeline(self, analyze, enqueue):
        from website.external_media.version_reframe import run

        branch = self.branch(action='adapt', format='reels', framing='contain', smart_reframe='1')
        revision_id = branch.current_timeline_revision_id
        self.assertEqual(run(branch.pk, revision_id), {'applied': 0})
        branch.refresh_from_db()
        self.assertEqual(branch.configuration['smart_reframe_status'], 'fallback')
        self.assertEqual(branch.current_timeline_revision_id, revision_id)
        self.assertEqual(self.client.get(self.url(branch), {'reframe': '1'}).json()['status'], 'fallback')


class LegacyProjectMigrationTests(EditorFixture, TransactionTestCase):
    def test_schema_upgrade_keeps_existing_project_urls_and_revisions(self):
        project_id = self.project.pk
        public_id = self.project.public_id
        revision_id = self.project.current_timeline_revision_id
        media_name = self.project.block_media.get().file.name
        latest = [('website', '0164_project_editor_versions')]
        MigrationExecutor(connection).migrate([('website', '0163_processing_currency_quote')])
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT public_id, current_timeline_revision_id FROM website_externalmediaproject WHERE id = %s',
                    [project_id],
                )
                old_public_id, old_revision_id = cursor.fetchone()
            self.assertEqual(uuid.UUID(str(old_public_id)), public_id)
            self.assertEqual(old_revision_id, revision_id)
        finally:
            MigrationExecutor(connection).migrate(latest)
        restored = ExternalMediaProject.objects.get(pk=project_id)
        self.assertEqual(restored.public_id, public_id)
        self.assertEqual(restored.current_timeline_revision_id, revision_id)
        self.assertEqual(restored.block_media.get().file.name, media_name)
        self.assertIsNone(restored.version_root_id)
        self.assertEqual(restored.edition_name, 'Original')
