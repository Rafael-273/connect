import json
import io
import tempfile
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import FileSystemStorage
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from website.external_media.broll import copy_template_brolls, import_missing_template_brolls
from website.forms.admin_external_media import AdminMediaTemplateBlockForm
from website.external_media.services import ExternalMediaProjectPipeline
from website.models.external_media import (
    ExternalMediaProject, MediaTemplate, MediaTemplateBlock, MediaTemplateVersion,
    ProjectBlockMedia, ProjectBrollAsset, SubtitleCue, SubtitleTrack, TemplateBrollAsset,
)
from website.models.ministry_membership import MinistryMembership
from website.test_external_media import ExternalMediaFixtureMixin


class TemplateBrollTests(ExternalMediaFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.storage_settings = override_settings(MEDIA_ROOT=self.directory.name)
        self.storage_settings.enable()
        self.addCleanup(self.storage_settings.disable)
        storage = FileSystemStorage(location=self.directory.name)
        for model in (TemplateBrollAsset, ProjectBrollAsset):
            storage_patch = patch.object(model._meta.get_field('file'), 'storage', storage)
            storage_patch.start()
            self.addCleanup(storage_patch.stop)
        template = MediaTemplate.objects.create(name='Convite', slug='broll-convite', is_active=True)
        self.version = MediaTemplateVersion.objects.create(template=template, preset=self.preset, subtitle_style=self.style)
        self.block = MediaTemplateBlock.objects.create(version=self.version, key='convite', name='Convite')

    def test_multiple_uploads_edits_removal_and_project_snapshot(self):
        entries = [{'upload': 'a', 'description': 'Pessoas adorando', 'blend_mode': 'screen', 'opacity': .8},
                   {'upload': 'b', 'description': 'Congregação'}]
        data = {'name': 'Convite', 'key': 'convite', 'brolls_raw': json.dumps(entries)}
        files = {'broll-a': SimpleUploadedFile('a.mp4', b'video-a'), 'broll-b': SimpleUploadedFile('b.mp4', b'video-b')}
        form = AdminMediaTemplateBlockForm(data, files, instance=self.block)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        form.save_brolls()
        originals = list(self.block.default_brolls.all())
        self.assertEqual([item.description for item in originals], ['Pessoas adorando', 'Congregação'])
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        with patch('website.views.external_media.ExternalMediaProjectBrollUploadView._enqueue_preview'):
            response = self.client.post(reverse('external_media_create'), {'name': 'Projeto', 'template_version': self.version.pk})
        self.assertEqual(response.status_code, 302)
        project = self.member.external_media_projects.get(name='Projeto')
        copied = list(project.broll_assets.all())
        self.assertEqual([item.description for item in copied], ['Pessoas adorando', 'Congregação'])
        self.assertEqual((originals[0].blend_mode, originals[0].opacity), ('screen', .8))
        self.assertEqual((copied[0].defaults['blend_mode'], copied[0].defaults['opacity']), ('screen', .8))
        self.assertNotEqual(copied[0].file.name, originals[0].file.name)
        data['brolls_raw'] = json.dumps([{'id': originals[1].pk, 'description': 'Pessoas reunidas'}])
        form = AdminMediaTemplateBlockForm(data, instance=self.block)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        form.save_brolls()
        self.assertEqual(list(self.block.default_brolls.values_list('description', flat=True)), ['Pessoas reunidas'])
        self.assertEqual(list(project.broll_assets.values_list('description', flat=True)), ['Pessoas adorando', 'Congregação'])

    def test_opening_existing_project_imports_template_brolls_once(self):
        project = ExternalMediaProject.objects.create(
            name='Projeto anterior', template_version=self.version, created_by=self.member,
            status=ExternalMediaProject.Status.DRAFT,
        )
        TemplateBrollAsset.objects.create(
            block=self.block, original_filename='foto.jpeg', description='Área para crianças',
            file=SimpleUploadedFile('foto.jpeg', b'image'),
        )
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        url = reverse('external_media_project_detail', args=[project.public_id])
        detail = self.client.get(url)
        self.assertContains(detail, 'foto.jpeg')
        self.assertNotContains(detail, 'Adicionar B-rolls do modelo')
        asset = project.broll_assets.get()
        self.assertEqual(asset.description, 'Área para crianças')
        self.assertEqual(asset.media_type, 'IMAGE')
        self.client.get(url)
        self.assertEqual(project.broll_assets.count(), 1)

    def test_opening_block_adds_late_template_brolls_alongside_manual_uploads(self):
        project = ExternalMediaProject.objects.create(name='Projeto em andamento', template_version=self.version, created_by=self.member)
        manual = ProjectBrollAsset.objects.create(
            project=project, block=self.block, media_type='IMAGE', original_filename='manual.png',
            file=SimpleUploadedFile('manual.png', b'manual'), position=7,
        )
        TemplateBrollAsset.objects.create(
            block=self.block, original_filename='tardio.png', file=SimpleUploadedFile('tardio.png', b'late'),
        )
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        detail = reverse('external_media_project_detail', args=[project.public_id])
        response = self.client.get(detail)
        self.assertContains(response, 'tardio.png')
        self.assertContains(response, 'manual.png')
        self.assertNotContains(response, 'aguardando importação')
        self.client.get(detail)
        self.assertEqual(list(project.broll_assets.values_list('original_filename', 'position')), [
            (manual.original_filename, 7), ('tardio.png', 8),
        ])
        self.assertNotContains(self.client.get(detail), 'Adicionar B-rolls do modelo')

    def test_unavailable_storage_does_not_block_opening_the_project(self):
        project = ExternalMediaProject.objects.create(
            name='Projeto em edição', template_version=self.version, created_by=self.member,
        )
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        with patch('website.views.external_media.import_missing_template_brolls', side_effect=OSError), \
             self.assertLogs('website.views.external_media', level='WARNING'):
            response = self.client.get(reverse('external_media_project_detail', args=[project.public_id]))
        self.assertContains(response, 'Alguns B-rolls do modelo não puderam ser carregados.')

    def test_new_published_version_adds_media_to_the_old_block_without_changing_project_version(self):
        project = ExternalMediaProject.objects.create(name='Projeto anterior', template_version=self.version, created_by=self.member)
        original = TemplateBrollAsset.objects.create(
            block=self.block, original_filename='removida.png', file=SimpleUploadedFile('removida.png', b'original'),
        )
        [copied] = list(copy_template_brolls(project, self.block))
        # Verify older removals from before the provenance marker was added.
        copied.defaults = {}
        copied.save(update_fields=['defaults'])
        copied.delete()
        newer = MediaTemplateVersion.objects.create(
            template=self.version.template, version=2, status=MediaTemplateVersion.Status.PUBLISHED, preset=self.preset,
        )
        same_block = MediaTemplateBlock.objects.create(version=newer, key=self.block.key, name='Novo nome')
        extra_block = MediaTemplateBlock.objects.create(version=newer, key='outro', name='Outro')
        TemplateBrollAsset.objects.create(block=same_block, original_filename=original.original_filename, file=original.file.name)
        TemplateBrollAsset.objects.create(block=same_block, original_filename='novo.png', file=SimpleUploadedFile('novo.png', b'new'))
        TemplateBrollAsset.objects.create(block=extra_block, original_filename='outro.png', file=SimpleUploadedFile('outro.png', b'other'))

        self.assertEqual(import_missing_template_brolls(project), 1)
        self.assertEqual(import_missing_template_brolls(project), 0)
        [asset] = list(project.broll_assets.all())
        self.assertEqual((asset.block_id, asset.original_filename), (self.block.pk, 'novo.png'))
        project.refresh_from_db()
        self.assertEqual(project.template_version_id, self.version.pk)

    def test_legacy_copy_with_the_same_name_does_not_hide_a_different_file(self):
        project = ExternalMediaProject.objects.create(name='Projeto anterior', template_version=self.version, created_by=self.member)
        for content in (b'old', b'new'):
            TemplateBrollAsset.objects.create(
                block=self.block, original_filename='foto.png', file=SimpleUploadedFile('foto.png', content),
            )
        ProjectBrollAsset.objects.create(
            project=project, block=self.block, media_type='IMAGE', original_filename='foto.png',
            file=SimpleUploadedFile('foto.png', b'old'), file_size=3,
        )
        self.assertEqual(import_missing_template_brolls(project), 1)
        [old, new] = list(project.broll_assets.all())
        self.assertNotEqual(old.defaults, new.defaults)
        with new.file.open('rb') as content:
            self.assertEqual(content.read(), b'new')
        self.assertEqual(import_missing_template_brolls(project), 0)

    def test_image_is_validated_and_copied_as_image(self):
        image = io.BytesIO()
        Image.new('RGB', (8, 8), 'red').save(image, format='PNG')
        data = {'name': 'Convite', 'key': 'convite', 'brolls_raw': json.dumps([
            {'upload': 'image', 'description': 'Congregação reunida'},
        ])}
        upload = SimpleUploadedFile('reuniao.png', image.getvalue(), content_type='image/png')
        form = AdminMediaTemplateBlockForm(data, {'broll-image': upload}, instance=self.block)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        form.save_brolls()
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        self.client.post(reverse('external_media_create'), {'name': 'Imagem', 'template_version': self.version.pk})
        asset = self.member.external_media_projects.get(name='Imagem').broll_assets.get()
        self.assertEqual(asset.media_type, ProjectBrollAsset.MediaType.IMAGE)
        self.assertEqual(asset.description, 'Congregação reunida')
        with asset.file.open('rb') as copied:
            self.assertEqual(copied.read(), image.getvalue())

        bad_upload = SimpleUploadedFile('quebrada.png', b'invalid')
        invalid = AdminMediaTemplateBlockForm(data, {'broll-image': bad_upload}, instance=self.block)
        self.assertFalse(invalid.is_valid())
        self.assertIn('brolls_raw', invalid.errors)

    def test_jpeg_gif_and_bmp_are_accepted(self):
        for extension, image_format in [('jpeg', 'JPEG'), ('gif', 'GIF'), ('bmp', 'BMP')]:
            with self.subTest(extension=extension):
                buffer = io.BytesIO()
                Image.new('RGB', (8, 8), 'red').save(buffer, format=image_format)
                data = {'name': 'Convite', 'key': 'convite', 'brolls_raw': json.dumps([
                    {'upload': 'image', 'description': 'Congregação', 'name': f'foto.{extension}'},
                ])}
                upload = SimpleUploadedFile(f'foto.{extension}', buffer.getvalue())
                form = AdminMediaTemplateBlockForm(data, {'broll-image': upload}, instance=self.block)
                self.assertTrue(form.is_valid(), form.errors)

    def test_missing_upload_reports_reselection(self):
        data = {'name': 'Convite', 'key': 'convite', 'brolls_raw': json.dumps([
            {'upload': 'image', 'description': 'Congregação', 'name': 'foto.jpeg'},
        ])}
        form = AdminMediaTemplateBlockForm(data, instance=self.block)
        self.assertFalse(form.is_valid())
        self.assertIn('Selecione novamente', str(form.errors['brolls_raw']))

    def test_direct_render_receives_brolls_in_their_blocks_without_transcription(self):
        self.version.interactive_preview_enabled = False
        self.version.subtitles_enabled = False
        self.version.translated_subtitles_enabled = False
        self.version.save(update_fields=['interactive_preview_enabled', 'subtitles_enabled', 'translated_subtitles_enabled'])
        other = MediaTemplateBlock.objects.create(version=self.version, key='final', name='Final', order=2)
        job = self.make_job()
        project = ExternalMediaProject.objects.create(
            name='Projeto sem revisão', template_version=self.version, created_by=self.member, render_job=job,
        )
        ProjectBrollAsset.objects.create(
            project=project, block=self.block, media_type='IMAGE', original_filename='manual.png',
            file=SimpleUploadedFile('manual.png', b'manual'),
        )
        ranges = []
        for index, block in enumerate([self.block, other]):
            ProjectBlockMedia.objects.create(
                project=project, block=block, duration_ms=5000, original_filename='take.mp4',
                file=SimpleUploadedFile('take.mp4', b'video'),
            )
            TemplateBrollAsset.objects.create(
                block=block, original_filename='foto.png',
                file=SimpleUploadedFile('foto.png', b'image'),
            )
            ranges.append({'block_key': block.key, 'start_ms': index * 5000, 'end_ms': (index + 1) * 5000})

        pipeline = ExternalMediaProjectPipeline()
        pipeline.assembly.assemble = Mock(return_value=False)
        pipeline.assembly._duration_ms = Mock(return_value=10000)
        pipeline.assembly.last_block_ranges = ranges
        pipeline._materialize = Mock(return_value=([], None, None))
        pipeline._create_render_job = Mock(return_value=job)
        pipeline.render = Mock()
        with patch('website.external_media.broll.get_ai_service') as ai:
            pipeline.run(project.pk)
        ai.assert_not_called()
        pipeline.render.assert_called_once_with(project.pk)
        project.refresh_from_db()
        self.assertEqual(project.broll_assets.count(), 3)
        self.assertEqual([
            (item['block_key'], item['start_ms'], item['end_ms'])
            for item in project.current_timeline_revision.timeline['brolls']
        ], [('convite', 0, 2500), ('convite', 2500, 5000), ('final', 5000, 8000)])

    def test_pipeline_places_one_template_asset_semantically_and_one_by_default(self):
        self.version.interactive_preview_enabled = False
        self.version.subtitles_enabled = False
        self.version.save(update_fields=['interactive_preview_enabled', 'subtitles_enabled'])
        job = self.make_job()
        project = ExternalMediaProject.objects.create(
            name='Novo templo', template_version=self.version, created_by=self.member, render_job=job,
        )
        ProjectBlockMedia.objects.create(
            project=project, block=self.block, duration_ms=20000, original_filename='take.mp4',
            file=SimpleUploadedFile('take.mp4', b'video'),
        )
        for index, description in enumerate(('Quando mencionar a expansão da igreja', 'Quando anunciar o batismo')):
            TemplateBrollAsset.objects.create(
                block=self.block, position=index, description=description, original_filename=f'foto-{index}.png',
                blend_mode='screen', opacity=.8,
                file=SimpleUploadedFile(f'foto-{index}.png', b'image'),
            )
        track = SubtitleTrack.objects.create(job=job, is_source=True, language='pt')
        SubtitleCue.objects.create(track=track, cue_index=1, start_ms=10000, end_ms=15000,
                                   text='As obras da nossa futura casa de culto avançaram.')
        pipeline = ExternalMediaProjectPipeline()
        pipeline.assembly.assemble = Mock(return_value=False)
        pipeline.assembly._duration_ms = Mock(return_value=20000)
        pipeline.assembly.last_block_ranges = [{'block_key': self.block.key, 'start_ms': 0, 'end_ms': 20000}]
        pipeline._materialize = Mock(return_value=([], None, None))
        pipeline._create_render_job = Mock(return_value=job)
        pipeline.render = Mock()

        def select(prompt, **kwargs):
            payload = json.loads(prompt)
            first, second = payload['assets']
            [cue] = payload['transcript']
            return json.dumps({'placements': [
                {'asset_id': first['asset_id'], 'found': True, 'candidates': [
                    {'cue_id': cue['id'], 'confidence': .95, 'display_mode': 'FULLSCREEN'},
                ]},
                {'asset_id': second['asset_id'], 'found': False, 'candidates': []},
            ]})

        with patch('website.external_media.broll.get_ai_service') as ai:
            ai.return_value.generate_text.side_effect = select
            pipeline.run(project.pk)
        ai.return_value.generate_text.assert_called_once()
        pipeline.render.assert_called_once_with(project.pk)
        project.refresh_from_db()
        self.assertEqual(project.broll_assets.count(), 2)
        self.assertEqual([
            (item['start_ms'], item['end_ms'], item['source'])
            for item in project.current_timeline_revision.timeline['brolls']
        ], [(10000, 13000, 'AI'), (0, 3000, 'TEMPLATE')])
        self.assertTrue(all((item['blend_mode'], item['opacity']) == ('screen', .8)
                            for item in project.current_timeline_revision.timeline['brolls']))
