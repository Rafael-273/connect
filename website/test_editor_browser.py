"""Opt-in browser checks against disposable Django/PostgreSQL fixtures."""
import os
import subprocess
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse

from website.test_editor_persistence import EditorFixture
from website.external_media.preview import TimelineRevisionService


@skipUnless(os.environ.get('FILADELFIA_PLAYWRIGHT_MODULE'), 'Set FILADELFIA_PLAYWRIGHT_MODULE to run Chrome checks')
class EditorBrowserTests(EditorFixture, StaticLiveServerTestCase):
    def test_copy_and_paste_texts_in_timeline(self):
        for name, start in [('clipboard-a', 500), ('clipboard-b', 750)]:
            TimelineRevisionService.mutate_overlay(self.project, self.member, name, {
                'graphic_version': 1, 'content': {'text': name}, 'start_ms': start, 'end_ms': start + 1000,
            }, create=True)
        self.browser_check('editor_text_clipboard.browser.cjs')

    def test_versions_save_before_switching_on_desktop_and_mobile(self):
        self.browser_check('editor_versions.browser.cjs')

    def test_closing_versions_dialog_does_not_show_loading_overlay(self):
        self.browser_check('editor_versions_close.browser.cjs')

    def test_closing_versions_dialog_on_finished_project(self):
        self.project.status = self.project.Status.FINISHED
        self.project.save(update_fields=['status'])
        self.browser_check(
            'editor_versions_close.browser.cjs',
            path=reverse('external_media_project_detail', args=[self.project.public_id]),
        )

    def test_multiple_font_uploads(self):
        self.browser_check('editor_fonts_multiple.browser.cjs')

    def test_multiple_visual_uploads(self):
        self.browser_check('editor_visual_upload_multiple.browser.cjs')

    def test_audio_catalog(self):
        self.browser_check('editor_audio_catalog.browser.cjs')

    def test_youtube_loading_overlay(self):
        self.browser_check('editor_youtube_overlay.browser.cjs')

    def test_youtube_loading_overlay_mobile(self):
        self.browser_check('editor_youtube_overlay.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_music_tabs(self):
        self.browser_check('editor_music_tabs.browser.cjs')

    def test_music_tabs_mobile(self):
        self.browser_check('editor_music_tabs.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def browser_check(self, filename, extra_env=None, path=None):
        env = {
            **os.environ,
            **(extra_env or {}),
            'FILADELFIA_QA_URL': self.live_server_url + (path or reverse(
                'external_media_project_preview', args=[self.project.public_id],
            )),
            'FILADELFIA_QA_SESSION': self.client.cookies[settings.SESSION_COOKIE_NAME].value,
        }
        result = subprocess.run(
            ['node', str(Path(settings.BASE_DIR) / 'static' / 'tests' / filename)],
            env=env, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())

    def test_demands_header_mobile_navigation(self):
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        self.browser_check('demands_header.browser.cjs', path=reverse('media_content_list'))

    def test_event_types_mobile_layout(self):
        from website.models import MediaEventType
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        MediaEventType.objects.create(name='Tipo de evento de teste mobile com nome comprido')
        self.browser_check('event_types_mobile.browser.cjs', path=reverse('media_event_type_list'))

    def test_template_detail_mobile_layout(self):
        from website.models.media_event_type import MediaEventType, MediaPlanningTemplate, MediaPlanningTemplateItem, MediaPlanningTemplateItemStep
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        event_type = MediaEventType.objects.create(name='Conferência especial de teste')
        template = MediaPlanningTemplate.objects.create(event_type=event_type, name='Conferência')
        item = MediaPlanningTemplateItem.objects.create(template=template, title='Arte principal para divulgação', content_type='design')
        MediaPlanningTemplateItemStep.objects.create(template_item=item, title='Designer', due_offset_days=-40)
        MediaPlanningTemplateItemStep.objects.create(template_item=item, title='Publicador', due_offset_days=-2)
        self.browser_check('template_detail_mobile.browser.cjs', path=reverse('media_template_detail', args=[template.pk]))

    def test_calendar_mobile_layout(self):
        from django.utils import timezone
        from website.models import MediaContent, MediaTask
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        content = MediaContent.objects.create(title='Campanha do calendário', content_type='video')
        MediaTask.objects.create(content=content, title='Revisar vídeo', due_date=timezone.now(), assigned_to=self.user)
        self.browser_check('calendar_mobile.browser.cjs', {'FILADELFIA_QA_HUB': self.live_server_url + reverse('media_content_list')}, path=reverse('media_dashboard'))

    def test_demand_steps_mobile_layout(self):
        from django.utils import timezone
        from website.models import MediaContent, MediaTask
        from website.models.content_delivery import MediaDeliveryRequirement
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        content = MediaContent.objects.create(title='Campanha especial', content_type='video')
        completed = MediaTask.objects.create(content=content, title='Designer de conteúdo', assigned_to=self.user, due_date=timezone.now(), status='completed')
        task = MediaTask.objects.create(content=content, title='Publicador de conteúdo com título comprido', description='Revisar as informações antes da publicação.')
        MediaDeliveryRequirement.objects.create(task=task, format='video', label='Vídeo')
        self.browser_check('demands_steps.browser.cjs', path=reverse('media_demand_detail_page', args=[content.pk]))

    def test_event_mobile_details(self):
        from django.utils import timezone
        from website.models import Event, MediaContent, MediaEventType
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        today = timezone.localdate()
        event_type = MediaEventType.objects.create(name='Conferência de teste mobile')
        event = Event.objects.create(title='Conferência especial', description='Orientações do evento', event_date=today, display_start=today, display_end=today, event_type=event_type)
        MediaContent.objects.create(title='Vídeo de divulgação', content_type='video', event=event)
        self.browser_check('event_mobile.browser.cjs', {'FILADELFIA_QA_HUB': self.live_server_url + reverse('media_content_list')}, path=reverse('media_event_detail_page', args=[event.pk]))

    def test_delivery_review_sheet_and_downloads(self):
        import base64
        from unittest.mock import patch
        from django.core.files.storage import FileSystemStorage
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from website.models import MediaContent, MediaTask, MediaDelivery, MediaDeliveryRequirement
        from website.models.content_delivery import ContentFile
        self.member.ministry_memberships.filter(ministry=self.ministry).update(role='leader')
        settings_override = override_settings(CONTENT_FILES_ROOT=settings.MEDIA_ROOT)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        storage_patch = patch.object(ContentFile._meta.get_field('file'), 'storage', FileSystemStorage(location=settings.MEDIA_ROOT))
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        content = MediaContent.objects.create(title='Campanha', content_type='video')
        task = MediaTask.objects.create(content=content, title='Produção', assigned_to=self.user)
        image = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
        for label, name, mime, data in [('Feed','imagem.png','image/png',image),('Vídeo','video.mp4','video/mp4',b'video-de-teste')]:
            requirement = MediaDeliveryRequirement.objects.create(task=task, format=label.lower().replace('í','i'), label=label)
            asset = ContentFile.objects.create(file=SimpleUploadedFile(name, data, content_type=mime), original_name=name, mime_type=mime, size=len(data), created_by=self.user, ready=True)
            self.addCleanup(asset.file.delete, save=False)
            MediaDelivery.objects.create(requirement=requirement, asset=asset, version=1, original_name=name, submitted_by=self.user, status='approved')
        self.browser_check('delivery_review_sheet.browser.cjs', path=reverse('media_demand_detail_page', args=[content.pk]))

    def test_mobile_touch_editing_and_responsive_workspace(self):
        self.browser_check('editor_mobile.browser.cjs')

    def test_mobile_caption_timeline_default_zoom(self):
        self.browser_check('editor_mobile_caption_zoom.browser.cjs')

    def test_mobile_playback_speed_beside_time(self):
        self.browser_check('editor_mobile_playback_speed.browser.cjs')

    def test_mobile_caption_drag_requires_hold(self):
        self.browser_check('editor_mobile_caption_hold.browser.cjs')

    def test_mobile_context_actions_keep_cut_centered(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from website.models.external_media import BackgroundMusicTrack, ProjectBrollAsset

        asset = ProjectBrollAsset.objects.create(
            project=self.project, file='fixture-broll.png', media_type=ProjectBrollAsset.MediaType.IMAGE,
            original_filename='fixture-broll.png',
        )
        TimelineRevisionService.add_broll(self.project, self.member, asset, 1000)
        TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-test', {
            'type': 'TEXT', 'start_ms': 1000, 'end_ms': 4000, 'content': {'text': 'Aviso'},
        }, create=True)
        music = BackgroundMusicTrack.objects.create(name='Música', audio_file=SimpleUploadedFile('music.wav', b'music'))
        TimelineRevisionService.update_music_tracks(self.project, self.member, [{
            'track_id': music.pk, 'start_ms': 0, 'end_ms': 4000,
        }])
        self.browser_check('editor_mobile_context_actions.browser.cjs')

    def test_visual_transition_toolbar_saves_on_mobile_and_desktop(self):
        from website.models.external_media import ProjectBrollAsset

        storages = {**settings.STORAGES, 'staticfiles': {
            'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
        }}
        with override_settings(STORAGES=storages), patch.object(TimelineRevisionService, '_enqueue_timeline_review_proxy'):
            broll = ProjectBrollAsset.objects.create(
                project=self.project, file='fixture-broll.png', media_type=ProjectBrollAsset.MediaType.IMAGE,
                original_filename='fixture-broll.png',
            )
            TimelineRevisionService.add_broll(self.project, self.member, broll, 1000)
            TimelineRevisionService.mutate_overlay(self.project, self.member, 'text-transition', {
                'type': 'TEXT', 'start_ms': 1000, 'end_ms': 4500, 'content': {'text': 'Texto de teste'},
            }, create=True)
            self.browser_check('visual_transitions.browser.cjs')

    def test_graphic_text_and_presets_on_desktop_and_mobile(self):
        import json
        from tempfile import TemporaryDirectory

        from PIL import Image, ImageChops, ImageStat

        from website.external_media.text_composition import clone_items, group_layers, new_text
        from website.external_media.text_raster import GraphicFrames

        current = self.project.current_timeline_revision
        sequence = current.timeline['sequence']
        text = []
        for index in range(2):
            item = {'id': f'load-preview-{index}', 'type': 'TEXT', 'source': 'MANUAL', 'start_ms': 6500, 'end_ms': 9000}
            new_text(item, sequence)
            item['content'] = {'text': f'Amostra de carga {index}'}
            item['position'].update(scale=.45, x=.25 + index * .45, y=.35)
            text.append(item)
        group = group_layers(text, [item['id'] for item in text], 'Composição de carga', sequence)
        overlays = []
        for index in range(30):
            root, *children = clone_items([group, *text[:-1]])
            root['purpose'] = f'Composição de carga {index + 1}'
            root['position'].update(x=.3 + (index % 6) * .08, y=.18 + (index // 6) * .14, scale=.4)
            overlays.extend([*children, root])
        TimelineRevisionService._create(
            self.project, current.source_manifest, current.edit_decision_set, 'Teste de carga gráfica',
            self.member, current, overlays=overlays,
        )
        with TemporaryDirectory() as directory:
            self.browser_check('editor_text_graphics.browser.cjs', {'FILADELFIA_QA_GRAPHIC_FRAMES': directory})
            root = Path(directory)
            timeline = json.loads((root / 'timeline.json').read_text())
            with Image.open(root / 'browser.png') as preview:
                group = next(layer for layer in timeline['overlays'] if layer['id'] == timeline['group'])
                compositor = GraphicFrames(timeline['overlays'], *preview.size, timeline['sequence'])
                alpha = compositor.frame(group, timeline['time'])
                expected = Image.new('RGBA', preview.size, 'black')
                expected.alpha_composite(alpha)
                region = alpha.getbbox()
                self.assertIsNotNone(region)
                difference = ImageChops.difference(preview.convert('RGB'), expected.convert('RGB'))
                self.assertLess(max(ImageStat.Stat(difference.crop(region)).mean), 24)

    @override_settings(PIXABAY_API_KEY='browser-pixabay', COVERR_API_KEY='browser-coverr', PEXELS_API_KEY='',
                       EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0)
    def test_stock_search_preview_and_import_on_desktop_and_mobile(self):
        from io import BytesIO

        from PIL import Image

        from website.external_media.stock.imports import run_import
        from website.external_media.stock.providers import Coverr, Pixabay, stock_cache
        from website.test_stock_media import search_fixture, stock_hit

        stock_cache().clear()
        picture = BytesIO()
        Image.new('RGB', (320, 180), '#AAFFBB').save(picture, 'JPEG')
        content = picture.getvalue()

        def download(url, hosts, kind, destination, limit):
            destination.write_bytes(content)
            return len(content)

        def details(adapter, identifier, kind):
            return adapter.normalize(stock_hit(adapter.code, int(identifier.lstrip('c')), kind), kind)

        with patch.object(Pixabay, 'search', search_fixture), patch.object(Coverr, 'search', search_fixture), \
             patch.object(Pixabay, 'details', details), patch.object(Coverr, 'details', details), \
             patch('website.external_media.stock.imports.download', side_effect=download), \
             patch('website.external_media.preview_artifacts.PreviewArtifactService.enqueue'), \
             patch('website.views.stock_media.dispatch', side_effect=run_import):
            self.browser_check('editor_stock_media.browser.cjs')

    def test_transform_handles_on_desktop_and_mobile(self):
        self.browser_check('editor_transform_handles.browser.cjs')

    def test_deselect_by_clicking_empty_preview_area(self):
        self.browser_check('editor_preview_deselect.browser.cjs')

    def test_mobile_real_media_preview(self):
        self.browser_check('editor_media.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_caption_design_panel_saves_on_desktop_and_mobile(self):
        from website.models.external_media import SubtitleStyle

        SubtitleStyle.objects.create(name='Modelo de legenda QA', font_size=61)
        TimelineRevisionService.update_subtitle(
            self.project, self.member, self.cue.pk, text='Um texto simples sobre o coração',
        )
        self.browser_check('editor_caption_design.browser.cjs')

    def test_caption_style_matches_output_canvas(self):
        import json
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from website.external_media.ffmpeg_runner import FFmpegRunner
        from website.external_media.preview import PreviewCompositionService
        from website.external_media.services import RenderService, SubtitleService

        width, height = 1920, 1080
        self.preset.width, self.preset.height = width, height
        self.preset.save(update_fields=['width', 'height'])
        self.style.font_name = 'Montserrat'
        self.style.font_size = 72
        self.style.font_weight = 700
        self.style.primary_color = '#ffcc00'
        self.style.alignment = 2
        self.style.margin_bottom = 140
        self.style.max_lines = 1
        self.style.outline_width = 0
        self.style.shadow = 0
        self.style.save()
        translated = SimpleNamespace(**{
            **vars(self.style), 'font_size': 58, 'primary_color': '#00ff80', 'margin_bottom': 64,
        })
        pairs = [
            ('pt', 'O amor de Cristo dentro do nosso país e além'),
            ('en', 'The love of Christ throughout our country and beyond'),
        ]
        tracks = [
            SimpleNamespace(language=language, cues=SimpleNamespace(all=lambda text=text: [
                SimpleNamespace(cue_index=1, start_ms=1000, end_ms=2000, text=text),
            ]))
            for language, text in pairs
        ]
        with TemporaryDirectory(prefix='caption-size-') as directory:
            ass = Path(directory) / 'captions.ass'
            frame = Path(directory) / 'frame.png'
            SubtitleService().write_dual_ass(tracks, ass, self.style, width, height, 'pt', translated)
            FFmpegRunner().run([
                settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi', '-i', f'color=black:s={width}x{height}',
                '-vf', f"ass='{ass}':fontsdir='{RenderService.subtitle_fonts_dir()}'",
                '-ss', '1.5', '-frames:v', '1', '-threads', '1', str(frame),
            ])
            self.browser_check('editor_caption_style.browser.cjs', {
                'FILADELFIA_QA_CAPTION_FRAME': str(frame),
                'FILADELFIA_QA_CAPTION_CASE': json.dumps({
                    'texts': dict(pairs), 'translatedStyle': PreviewCompositionService.subtitle_style_payload(translated),
                }),
            })

    def prepare_template_music(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        version = self.project.template_version
        version.music_file = SimpleUploadedFile('default.wav', b'test-music')
        version.save(update_fields=['music_file'])
        self.addCleanup(version.music_file.delete, save=False)

    def test_remove_template_music(self):
        self.prepare_template_music()
        self.browser_check('editor_music_remove.browser.cjs')

    def test_remove_template_music_on_mobile(self):
        self.prepare_template_music()
        self.browser_check('editor_music_remove.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_retained_nodes_focus_and_large_timeline(self):
        self.browser_check('editor_fluency.browser.cjs')

    def test_adaptive_timeline_presentation(self):
        self.browser_check('editor_timeline_presentation.browser.cjs')

    def test_real_media_scrubbing_playback_and_waveforms(self):
        self.browser_check('editor_media.browser.cjs')

    def test_caption_visibility_can_be_restored_after_save_and_reload(self):
        self.browser_check('editor_caption_visibility.browser.cjs')

    def test_mobile_caption_icon_toggles_visibility_after_reload(self):
        self.browser_check('editor_caption_visibility.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_magnetic_alignment_precision_and_history(self):
        self.browser_check('editor_precision.browser.cjs')

    def test_framing_without_an_automatic_reframe_decision(self):
        self.preset.width = 1080
        self.preset.height = 1920
        self.preset.save(update_fields=['width', 'height'])
        self.assertFalse(any(item['type'] == 'reframe' for item in self.project.current_timeline_revision.timeline['decisions']))
        from website.models.external_media import ProjectSourceProxy
        from website.external_media.preview import ProjectProxyService
        item = self.project.block_media.first()
        ProjectSourceProxy.objects.create(project=self.project, source_id=f'project-media-{item.pk}',
                                          profile=ProjectProxyService._profile(self.project),
                                          source_storage_name=item.file.name, proxy_file='fixture-proxy.mp4',
                                          status=ProjectSourceProxy.Status.READY, duration_ms=10000)
        TimelineRevisionService.create_video_split(self.project, self.member, 5000)
        self.browser_check('editor_framing.browser.cjs')

    def test_video_blade_after_reload(self):
        self.browser_check('editor_blade_regression.browser.cjs')

    def test_linked_audio_blade_is_immediate_and_survives_reload(self):
        from website.external_media.source_audio import compose_source_audio

        revision = self.project.current_timeline_revision
        timeline = revision.timeline
        source_id = timeline['clips'][0]['asset_id']
        for asset in timeline['assets']:
            if asset['id'] == source_id:
                asset['has_audio'] = True
        for source in revision.source_manifest['sources']:
            if source['id'] == source_id:
                source.setdefault('metadata', {})['has_audio'] = True
        compose_source_audio(timeline)
        revision.timeline = timeline
        revision.save(update_fields=['timeline', 'source_manifest'])
        self.browser_check('editor_blade_regression.browser.cjs', {'FILADELFIA_QA_LINKED_AUDIO': '1'})

    def test_editor_sync_recovers_ordered_caption_edits(self):
        self.browser_check('editor_sync.browser.cjs')

    def test_editor_sync_recovers_ordered_caption_edits_on_mobile(self):
        self.browser_check('editor_sync.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_caption_cut_latency_benchmark(self):
        self.browser_check('editor_sync.browser.cjs', {'FILADELFIA_SYNC_BENCHMARK': '1'})

    def test_optimistic_cut_deletion_and_retry(self):
        for point in (2000, 4000, 6000):
            TimelineRevisionService.create_video_split(self.project, self.member, point)
        self.browser_check('editor_cut.browser.cjs')

    def test_soundtrack_transitions_and_optimistic_saves(self):
        import io
        import math
        import struct
        import wave
        from django.core.files.uploadedfile import SimpleUploadedFile
        from website.models.external_media import BackgroundMusicTrack
        tracks = []
        for frequency in (240, 480):
            data = io.BytesIO()
            with wave.open(data, 'wb') as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(8000)
                output.writeframes(b''.join(struct.pack('<h', round(4000 * math.sin(2 * math.pi * frequency * i / 8000))) for i in range(96000)))
            tracks.append(BackgroundMusicTrack.objects.create(name=f'Música {frequency}', audio_file=SimpleUploadedFile(f'music-{frequency}.wav', data.getvalue())))
        TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'track_id': tracks[0].pk, 'start_ms': 0, 'end_ms': 5000},
            {'track_id': tracks[1].pk, 'start_ms': 5000, 'end_ms': 10000, 'source_in_ms': 1000},
        ])
        self.browser_check('editor_music_transitions.browser.cjs')

    def test_music_layers_and_transitions(self):
        import io
        import wave
        from django.core.files.uploadedfile import SimpleUploadedFile
        from website.models.external_media import BackgroundMusicTrack

        data = io.BytesIO()
        with wave.open(data, 'wb') as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes(b'\0\0' * 96000)
        original = BackgroundMusicTrack.objects.create(name='Música original', audio_file=SimpleUploadedFile('original.wav', data.getvalue()))
        BackgroundMusicTrack.objects.create(name='Música adicional', audio_file=SimpleUploadedFile('adicional.wav', data.getvalue()))
        TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'clip_id': 'left', 'track_id': original.pk, 'start_ms': 0, 'end_ms': 5000, 'source_in_ms': 0},
            {'clip_id': 'right', 'track_id': original.pk, 'start_ms': 5000, 'end_ms': 10000, 'source_in_ms': 5000,
             'audio_transition': {'type': 'CONSTANT_POWER', 'from_clip_id': 'left', 'duration_ms': 2000}},
        ])
        self.browser_check('editor_music_layers.browser.cjs')

    def test_music_layers_mobile(self):
        import io
        import wave
        from django.core.files.uploadedfile import SimpleUploadedFile
        from website.models.external_media import BackgroundMusicTrack

        data = io.BytesIO()
        with wave.open(data, 'wb') as output:
            output.setnchannels(1); output.setsampwidth(2); output.setframerate(8000)
            output.writeframes(b'\0\0' * 96000)
        track = BackgroundMusicTrack.objects.create(name='Música original', audio_file=SimpleUploadedFile('original.wav', data.getvalue()))
        TimelineRevisionService.update_music_tracks(self.project, self.member, [
            {'clip_id': 'left', 'track_id': track.pk, 'start_ms': 0, 'end_ms': 5000, 'source_in_ms': 0},
            {'clip_id': 'right', 'track_id': track.pk, 'start_ms': 5000, 'end_ms': 10000, 'source_in_ms': 5000},
        ])
        self.browser_check('editor_music_layers.browser.cjs', {'FILADELFIA_QA_MOBILE': '1'})

    def test_free_timeline_reorders_with_touch_and_mouse(self):
        import shutil

        from django.core.files.uploadedfile import SimpleUploadedFile

        from website.external_media.tasks import create_project_preview
        from website.models.external_media import ExternalMediaProject, ProjectBlockMedia

        if not shutil.which(settings.FFMPEG_BINARY):
            self.skipTest('FFmpeg is required for browser playback')
        self.preset.width, self.preset.height = 320, 180
        self.preset.save(update_fields=['width', 'height'])
        self.project = ExternalMediaProject.objects.create(
            name='Edição livre de teste', free_preset=self.preset, created_by=self.member,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        video = subprocess.check_output([
            settings.FFMPEG_BINARY, '-v', 'error', '-f', 'lavfi', '-i',
            'testsrc2=size=320x180:rate=30:duration=4', '-c:v', 'libx264',
            '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', '-',
        ])
        for index in range(9):
            item = ProjectBlockMedia.objects.create(
                project=self.project, original_filename=f'Fonte {index}.mp4', duration_ms=4000, editor_only=True,
                file=SimpleUploadedFile(f'take-{index}.mp4', video),
            )
            create_project_preview.run(item.pk)
        self.browser_check('editor_free_reorder.browser.cjs')

    def test_caption_context_menu_mouse_and_touch(self):
        self.browser_check('editor_caption_context.browser.cjs')
