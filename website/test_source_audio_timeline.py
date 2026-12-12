from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from website.external_media.preview import TimelineRevisionService
from website.external_media.services import ExternalMediaProjectPipeline
from website.models import Member, Ministry, MinistryMembership, User
from website.models.external_media import (
    BackgroundMusicTrack, ExternalMediaProject, MediaAsset, ProjectBlockMedia, ProjectBrollAsset,
    ProjectNarration, ProjectSourceProxy, ProxyProfile,
    RenderPreset, SubtitleStyle, TimelineMutation,
)


@skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg is required for source audio integration tests')
class SourceAudioTimelineTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        media_settings = override_settings(MEDIA_ROOT=directory.name)
        media_settings.enable()
        self.addCleanup(media_settings.disable)
        self.user = User.objects.create_user('source-audio@example.com', 'test')
        self.member = Member.objects.create(user=self.user, name='Editor')
        ministry, _ = Ministry.objects.get_or_create(code='midia_externa', defaults={'name': 'Mídia Externa'})
        MinistryMembership.objects.create(member=self.member, ministry=ministry)
        self.client.force_login(self.user)
        self.preset, _ = RenderPreset.objects.update_or_create(
            code='av-test', defaults={'name': 'AV test', 'width': 160, 'height': 90},
        )
        SubtitleStyle.objects.get_or_create(name='AV test', defaults={'is_active': True})
        self.project = ExternalMediaProject.objects.create(
            name='Áudio da timeline', created_by=self.member, free_preset=self.preset,
            status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        self.profile, _ = ProxyProfile.objects.get_or_create(code='av-test', defaults={'name': 'AV test'})
        self.first = self.make_take('primario', 1, 440)
        self.second = self.make_take('sem-audio', 2)

    def make_take(self, name, position, tone=None):
        path = self.root / f'{name}.mp4'
        audio = ['-f', 'lavfi', '-i', f'sine=f={tone}:r=48000', '-c:a', 'aac'] if tone else []
        subprocess.run([
            settings.FFMPEG_BINARY, '-loglevel', 'error', '-f', 'lavfi',
            '-i', 'color=c=blue:s=160x90:r=30', *audio, '-t', '2', '-c:v', 'libx264', '-movflags', '+faststart', str(path),
        ], check=True, capture_output=True, timeout=20)
        media = ProjectBlockMedia.objects.create(
            project=self.project, position=position, original_filename=path.name, duration_ms=2000,
            file=ContentFile(path.read_bytes(), name=path.name),
        )
        ProjectSourceProxy.objects.create(
            project=self.project, source_id=f'project-media-{media.pk}', profile=self.profile,
            source_storage_name=media.file.name, proxy_file=media.file.name, duration_ms=2000,
            status=ProjectSourceProxy.Status.READY,
        )
        return media

    def command(self, action, **fields):
        response = self.client.post(
            reverse('external_media_project_preview_source_audio', args=[self.project.public_id]),
            {'action': action, **fields}, content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.project.refresh_from_db()
        return self.project.current_timeline_revision

    def render(self, revision):
        project = self.project
        self.assertEqual(TimelineRevisionService.approve(project, self.member).pk, revision.pk)
        ExternalMediaProjectPipeline().render(project.pk)
        project.refresh_from_db()
        self.assertEqual(project.status, ExternalMediaProject.Status.FINISHED)
        return project.render_job.assets.get(kind=MediaAsset.Kind.VIDEO).file.path

    def verify_sound(self, path, windows):
        import numpy as np

        for second, tone in windows:
            samples = subprocess.run([
                settings.FFMPEG_BINARY, '-loglevel', 'error', '-ss', str(second), '-i', path,
                '-t', '0.25', '-vn', '-ac', '1', '-ar', '48000', '-f', 's16le', '-',
            ], check=True, capture_output=True, timeout=15).stdout
            values = np.frombuffer(samples, dtype='<i2').astype(float)
            rms = np.sqrt(np.mean(values**2))
            if tone is None:
                self.assertLess(rms, 8, (second, rms))
            else:
                self.assertGreater(rms, 300, (second, rms))
                spectrum = abs(np.fft.rfft(values))
                peak = np.fft.rfftfreq(len(values), 1 / 48000)[spectrum.argmax()]
                if isinstance(tone, tuple):
                    frequencies = np.fft.rfftfreq(len(values), 1 / 48000)
                    for frequency in tone:
                        nearby = spectrum[np.abs(frequencies - frequency) < 5]
                        self.assertGreater(nearby.max(), spectrum.max() * .12)
                else:
                    self.assertAlmostEqual(peak, tone, delta=5)

    def test_revisions_and_final_audio_after_unlink_move_delete_and_undo(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline['source_audio_clips']
        original_id = audio['id']
        first, second = initial.timeline['clips']
        self.assertEqual(first['link_group_id'], audio['link_group_id'])
        self.assertNotIn('link_group_id', second)
        initial_file = self.render(initial)
        self.verify_sound(initial_file, [(0.65, 440), (2.65, None)])

        unlinked = self.command('unlink', audio_id=original_id)
        [unlinked_audio] = unlinked.timeline['source_audio_clips']
        self.assertEqual({**audio, 'link_group_id': None}, unlinked_audio)
        self.assertFalse(unlinked.timeline['source_audio_requires_mix'])
        self.verify_sound(self.render(unlinked), [(0.65, 440), (2.65, None)])

        moved = self.command('move', audio_id=original_id, start_ms=1750)
        self.assertEqual(moved.timeline['clips'][0]['timeline_in_ms'], 0)
        self.verify_sound(self.render(moved), [(0.65, None), (2.65, 440)])

        deleted = self.command('delete', audio_id=original_id)
        self.assertEqual(deleted.timeline['clips'], moved.timeline['clips'])
        self.assertEqual(deleted.timeline['source_audio_clips'], [])
        self.verify_sound(self.render(deleted), [(0.65, None), (2.65, None)])
        self.assertTrue(self.first.file.storage.exists(self.first.file.name))
        self.assertTrue(TimelineRevisionService.navigate_history(self.project, self.member, 'undo'))
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, moved.pk)
        response = self.client.get(reverse('external_media_project_preview', args=[self.project.public_id]))
        self.assertContains(response, original_id)
        TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, deleted.pk)

    def test_linked_move_trim_split_and_delete_are_single_mutations(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline['source_audio_clips']
        first, second = initial.timeline['clips']
        moved = TimelineRevisionService.move_video(self.project, self.member, first['asset_id'], 0, 2000)
        self.assertEqual([clip['asset_id'] for clip in moved.timeline['clips']], [second['asset_id'], first['asset_id']])
        self.assertEqual(moved.timeline['source_audio_clips'][0]['start_ms'], 2000)
        trimmed = self.command('trim', audio_id=audio['id'], start_ms=2300, end_ms=3700)
        [trimmed_audio] = trimmed.timeline['source_audio_clips']
        self.assertEqual((trimmed_audio['start_ms'], trimmed_audio['end_ms'], trimmed_audio['source_in_ms']), (2000, 3400, 300))
        split = self.command('split', audio_id=audio['id'], at_ms=2700)
        left, right = split.timeline['source_audio_clips']
        self.assertEqual((left['end_ms'], right['start_ms'], right['source_in_ms']), (2700, 2700, 1000))
        self.assertNotEqual(left['link_group_id'], right['link_group_id'])
        deleted = self.command('delete', audio_id=left['id'])
        self.assertEqual(len(deleted.timeline['clips']), 2)
        [retained] = deleted.timeline['source_audio_clips']
        self.assertEqual(retained['source_in_ms'], 1000)
        self.assertEqual(TimelineMutation.objects.filter(project=self.project).count(), 4)

    def test_detached_audio_survives_picture_removal_and_can_be_relinked_at_an_offset(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline['source_audio_clips']
        first, silent = initial.timeline['clips']
        self.command('unlink', audio_id=audio['id'])
        removed = TimelineRevisionService.create_manual_cut(self.project, self.member, first['master_in_ms'], first['master_out_ms'])
        self.assertEqual(removed.timeline['source_audio_clips'][0]['asset_id'], first['asset_id'])
        self.assertEqual(removed.timeline['clips'][0]['asset_id'], silent['asset_id'])
        trimmed = self.command('trim', audio_id=audio['id'], start_ms=200, end_ms=1800)
        self.assertEqual(trimmed.timeline['clips'][0]['timeline_in_ms'], 0)
        self.command('properties', audio_id=audio['id'], volume=.5, fade_in_ms=100)
        relinked = self.command('link', audio_id=audio['id'], video_key=silent['editor_key'])
        [relinked_audio] = relinked.timeline['source_audio_clips']
        self.assertEqual(relinked_audio['link_group_id'], relinked.timeline['clips'][0]['link_group_id'])
        self.assertEqual((relinked_audio['start_ms'], relinked_audio['source_in_ms'], relinked_audio['volume']), (200, 200, .5))
        self.verify_sound(self.render(relinked), [(0.65, 440)])
        self.command('unlink', audio_id=audio['id'])
        audio_only = TimelineRevisionService.create_manual_cut(
            self.project, self.member, silent['master_in_ms'], silent['master_out_ms'],
        )
        self.assertEqual(audio_only.timeline['clips'], [])
        self.verify_sound(self.render(audio_only), [(0.65, 440)])

    def test_relinked_offset_survives_move_and_split_outside_the_partner(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        first, second = initial.timeline['clips']
        [audio] = initial.timeline['source_audio_clips']
        self.command('unlink', audio_id=audio['id'])
        self.command('move', audio_id=audio['id'], start_ms=1500)
        self.command('link', audio_id=audio['id'], video_key=first['editor_key'])
        moved = TimelineRevisionService.move_video(self.project, self.member, first['asset_id'], 0, 2000)
        [moved_audio] = moved.timeline['source_audio_clips']
        self.assertEqual(moved_audio['start_ms'], 3500)
        self.assertEqual(moved.timeline['clips'][-1]['timeline_in_ms'], 2000)
        self.assertEqual(moved.timeline['sequence']['duration_ms'], 5500)

        split = self.command('split', audio_id=audio['id'], at_ms=4500)
        left, right = split.timeline['source_audio_clips']
        self.assertEqual([clip['asset_id'] for clip in split.timeline['clips']], [second['asset_id'], first['asset_id']])
        self.assertEqual(left['link_group_id'], split.timeline['clips'][-1]['link_group_id'])
        self.assertIsNone(right['link_group_id'])
        self.assertEqual((left['end_ms'], right['start_ms'], right['source_in_ms']), (4500, 4500, 1000))
        self.verify_sound(self.render(split), [(0.5, None), (3.8, 440), (4.8, 440)])

    def test_legacy_missing_audio_is_recovered_from_proxy_and_deletion_stays_deleted(self):
        from copy import deepcopy
        from website.external_media.exceptions import ExternalMediaError
        from website.external_media.services import VideoAssemblyService

        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        timeline = deepcopy(initial.timeline)
        timeline['source_audio_clips'] = []
        for asset in timeline['assets']:
            asset.pop('has_audio', None)
        for clip in timeline['clips']:
            clip.pop('source_audio_managed', None)
            clip.pop('link_group_id', None)
        manifest = deepcopy(initial.source_manifest)
        for source in manifest['sources']:
            source['metadata'].pop('has_audio', None)
        initial.timeline = timeline
        initial.source_manifest = manifest
        initial.save(update_fields=['timeline', 'source_manifest'])
        from django.core.cache import cache
        cache.clear()
        probe = VideoAssemblyService._has_audio
        calls = []

        def fail_original_then_probe_proxy(assembly, path):
            calls.append(path)
            if len(calls) in (1, 3):
                raise ExternalMediaError('original indisponível')
            return probe(assembly, path)

        with patch.object(VideoAssemblyService, '_has_audio', fail_original_then_probe_proxy):
            hydrated = TimelineRevisionService.hydrate_source_audio(self.project, initial, deepcopy(timeline))
        self.assertEqual(len(hydrated['source_audio_clips']), 1)
        self.assertEqual(len(calls), 4)
        audio = hydrated['source_audio_clips'][0]
        self.assertEqual(audio['link_group_id'], hydrated['clips'][0]['link_group_id'])
        self.command('unlink', audio_id=audio['id'])
        deleted = self.command('delete', audio_id=audio['id'])
        recovered = TimelineRevisionService.hydrate_source_audio(self.project, deleted, deepcopy(deleted.timeline))
        self.assertEqual(recovered['source_audio_clips'], [])
        self.verify_sound(self.render(deleted), [(0.65, None), (2.65, None)])

    def test_free_editor_upload_recovers_audio_from_upload_preview_without_project_proxy(self):
        from copy import deepcopy
        from django.core.cache import cache
        from website.external_media.exceptions import ExternalMediaError
        from website.external_media.services import VideoAssemblyService

        TimelineRevisionService.ensure_initial(self.project, self.member)
        self.first.editor_only = True
        self.first.preview_status = ProjectBlockMedia.PreviewStatus.READY
        self.first.preview_file.name = self.first.file.name
        self.first.save(update_fields=['editor_only', 'preview_status', 'preview_file'])
        self.project.source_proxies.filter(source_id=f'project-media-{self.first.pk}').delete()
        inserted = TimelineRevisionService.insert_video(self.project, self.member, self.first.pk)
        timeline = deepcopy(inserted.timeline)
        source = next(source for source in inserted.source_manifest['sources'] if source.get('proxy_source_id'))
        asset = next(asset for asset in timeline['assets'] if asset['id'] == source['id'])
        clip = next(clip for clip in timeline['clips'] if clip['asset_id'] == source['id'])
        timeline['source_audio_clips'] = [
            item for item in timeline['source_audio_clips'] if item['asset_id'] != source['id']
        ]
        asset.pop('has_audio', None)
        clip.pop('source_audio_managed', None)
        clip.pop('link_group_id', None)
        source['metadata'].pop('has_audio', None)
        cache.clear()
        with patch.object(VideoAssemblyService, '_has_audio', side_effect=ExternalMediaError('FFprobe indisponível')) as probe:
            recovered = TimelineRevisionService.hydrate_source_audio(self.project, inserted, timeline)
        recovered_audio = next(item for item in recovered['source_audio_clips'] if item['asset_id'] == source['id'])
        self.assertEqual(recovered_audio['link_group_id'], clip['link_group_id'])
        self.assertEqual(probe.call_count, 2)

    def test_known_audio_with_unmanaged_legacy_clips_is_recovered(self):
        from copy import deepcopy

        revision = TimelineRevisionService.ensure_initial(self.project, self.member)
        timeline = deepcopy(revision.timeline)
        timeline['source_audio_clips'] = []
        for clip in timeline['clips']:
            clip.pop('source_audio_managed', None)
            clip.pop('link_group_id', None)
        recovered = TimelineRevisionService.hydrate_source_audio(self.project, revision, timeline)
        self.assertEqual(len(recovered['source_audio_clips']), 1)
        self.assertEqual(
            recovered['source_audio_clips'][0]['link_group_id'],
            recovered['clips'][0]['link_group_id'],
        )
        self.assertFalse(recovered['source_audio_requires_mix'])

    def test_library_insertion_and_new_canvas_keep_existing_clip_state(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline['source_audio_clips']
        self.command('unlink', audio_id=audio['id'])
        library_video = self.make_take('biblioteca-com-audio', 3, 660)
        library_video.editor_only = True
        library_video.save(update_fields=['editor_only'])
        silent_library_video = self.make_take('biblioteca-sem-audio', 4)
        silent_library_video.editor_only = True
        silent_library_video.save(update_fields=['editor_only'])
        new_preset = RenderPreset.objects.create(code='av-portrait', name='Vertical', width=90, height=160)
        self.project.free_preset = new_preset
        self.project.save(update_fields=['free_preset'])
        inserted = TimelineRevisionService.insert_video(self.project, self.member, library_video.pk, 500, 1500)
        [old, new] = inserted.timeline['source_audio_clips']
        self.assertIsNone(old['link_group_id'])
        self.assertEqual(new['link_group_id'], inserted.timeline['clips'][-1]['link_group_id'])
        self.assertEqual((new['start_ms'], new['end_ms'], new['source_in_ms']), (4000, 5000, 500))
        self.assertEqual((inserted.timeline['sequence']['width'], inserted.timeline['sequence']['height']), (90, 160))
        silent = TimelineRevisionService.insert_video(self.project, self.member, silent_library_video.pk)
        self.assertEqual(len(silent.timeline['source_audio_clips']), 2)
        self.assertNotIn('link_group_id', silent.timeline['clips'][-1])

    def test_legacy_revision_can_unlink_and_duplicate_preserves_edited_audio(self):
        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline.pop('source_audio_clips')
        initial.timeline.pop('source_audio_requires_mix')
        for clip in initial.timeline['clips']:
            for key in ('editor_key', 'source_audio_managed', 'link_group_id'):
                clip.pop(key, None)
        for asset in initial.timeline['assets']:
            asset.pop('has_audio', None)
        for source in initial.source_manifest['sources']:
            source['metadata'].pop('has_audio', None)
        initial.save(update_fields=['timeline', 'source_manifest'])
        self.command('unlink', audio_id=audio['id'])
        moved = self.command('move', audio_id=audio['id'], start_ms=1000)

        response = self.client.post(reverse('external_media_project_duplicate', args=[self.project.public_id]))
        self.assertEqual(response.status_code, 302)
        duplicate = ExternalMediaProject.objects.exclude(pk=self.project.pk).get()
        [copied] = duplicate.current_timeline_revision.timeline['source_audio_clips']
        self.assertEqual(copied['start_ms'], moved.timeline['source_audio_clips'][0]['start_ms'])
        self.assertIsNone(copied['link_group_id'])
        new_media = duplicate.block_media.get(position=1)
        self.assertEqual(copied['asset_id'], f'project-media-{new_media.pk}')
        self.assertEqual(new_media.file.name, self.first.file.name)
        self.assertContains(
            self.client.get(reverse('external_media_project_preview', args=[duplicate.public_id])),
            copied['id'],
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('external_media_project_delete', args=[self.project.public_id]))
        self.assertTrue(new_media.file.storage.exists(new_media.file.name))
        self.project = duplicate
        self.verify_sound(self.render(duplicate.current_timeline_revision), [(0.4, None), (1.6, 440)])

    def test_delivery_combines_text_layered_music_narration_and_moved_source_audio(self):
        from website.test_narration import mp3_tone

        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [audio] = initial.timeline['source_audio_clips']
        self.command('unlink', audio_id=audio['id'])
        moved = self.command('move', audio_id=audio['id'], start_ms=2000)
        narration = ProjectNarration.objects.create(
            project=self.project, created_by=self.member, script='fala', voice_id='test', voice_name='Test',
            model_id='test', characters=4, request_key=uuid4(), duration_ms=2000,
            status=ProjectNarration.Status.READY,
            audio_file=ContentFile(mp3_tone(880, 2), name='narration.mp3'),
        )
        TimelineRevisionService._create(
            self.project, moved.source_manifest, moved.edit_decision_set, 'Narração', self.member, moved,
            music_volume=1,
            narration_clips=[{
                'id': uuid4().hex, 'narration_id': str(narration.public_id), 'start_ms': 0, 'end_ms': 1000,
                'source_in_ms': 0, 'duration_ms': 2000, 'volume': 1, 'fade_in_ms': 0, 'fade_out_ms': 0, 'muted': False,
            }],
        )
        tracks = []
        for layer, frequency, start_ms in [(0, 1320, 500), (1, 660, 1000)]:
            music = BackgroundMusicTrack.objects.create(
                name=f'Trilha {layer}',
                audio_file=ContentFile(mp3_tone(frequency, 2), name=f'song-{layer}.mp3'),
            )
            tracks.append({
                'track_id': music.pk, 'layer': layer, 'start_ms': start_ms, 'end_ms': start_ms + 1000,
                'source_in_ms': 0, 'volume': 1,
            })
        TimelineRevisionService.update_music_tracks(self.project, self.member, tracks)
        TimelineRevisionService.mutate_overlay(self.project, self.member, 'delivery-title', {
            'graphic_version': 1, 'content': {'text': 'Culto'}, 'start_ms': 1000, 'end_ms': 1500,
            'position': {'x': .5, 'y': .5},
            'style': {'font_size': 240, 'background_enabled': True, 'background': '#FF0000', 'background_opacity': 1},
        }, create=True)
        effect_path = self.root / 'effect.mp4'
        subprocess.run([
            settings.FFMPEG_BINARY, '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=c=white:s=160x90:r=30',
            '-f', 'lavfi', '-i', 'sine=f=1760:r=48000', '-t', '1', '-c:v', 'libx264', '-c:a', 'aac',
            str(effect_path),
        ], check=True, capture_output=True, timeout=15)
        project = self.project
        project.status = ExternalMediaProject.Status.AWAITING_REVIEW
        project.save(update_fields=['status'])
        effect = ProjectBrollAsset.objects.create(
            project=project, media_type=ProjectBrollAsset.MediaType.VIDEO, original_filename='effect.mp4',
            file=ContentFile(effect_path.read_bytes(), name=effect_path.name), duration_ms=1000,
        )
        effect_revision = TimelineRevisionService.add_broll(project, self.member, effect, start_ms=3000)
        revision = TimelineRevisionService.mutate_broll(
            project, self.member, effect_revision.timeline['brolls'][0]['id'], {'audio_gain': 1},
        )
        output = self.render(revision)
        self.verify_sound(output, [
            (.15, 880), (.65, (880, 1320)), (1.15, (1320, 660)),
            (1.65, 660), (2.65, 440), (3.4, (440, 1760)),
        ])
        for second, has_title in [(.8, False), (1.2, True), (1.7, False)]:
            frame = subprocess.run([
                settings.FFMPEG_BINARY, '-loglevel', 'error', '-ss', str(second), '-i', output,
                '-frames:v', '1', '-an', '-pix_fmt', 'rgb24', '-threads', '1', '-f', 'rawvideo', '-',
            ], check=True, capture_output=True, timeout=15).stdout
            self.assertTrue(frame)
            red_pixels = sum(r > 150 and g < 60 and b < 60 for r, g, b in zip(frame[::3], frame[1::3], frame[2::3]))
            self.assertEqual(red_pixels > 20, has_title, second)

    def test_audio_effects_are_revisioned_and_render_on_each_audio_lane(self):
        from website.external_media.narration import edit_timeline
        from website.test_narration import mp3_tone

        initial = TimelineRevisionService.ensure_initial(self.project, self.member)
        [source] = initial.timeline['source_audio_clips']
        endpoint = reverse('external_media_project_audio_effects', args=[self.project.public_id])

        def change(kind, clip_id, effects, expected=200):
            response = self.client.post(endpoint, {
                'kind': kind, 'clip_id': clip_id, 'effects': effects,
            }, content_type='application/json')
            self.assertEqual(response.status_code, expected, response.content)
            self.project.refresh_from_db()
            return self.project.current_timeline_revision

        slower = {'speed': {'enabled': True, 'rate': .5}}
        change('audio', source['id'], slower, 400)
        linked = change('audio', source['id'], {'pitch': {'enabled': True, 'semitones': -3}})
        self.assertEqual(linked.timeline['clips'], initial.timeline['clips'])
        self.assertTrue(linked.timeline['source_audio_requires_mix'])
        self.assertNotIn('audio_effects', initial.timeline['source_audio_clips'][0])
        self.command('unlink', audio_id=source['id'])
        trimmed = self.command('trim', audio_id=source['id'], start_ms=0, end_ms=1000)
        independent = change('audio', source['id'], {
            **slower, 'pitch': {'enabled': True, 'semitones': -3},
        })
        self.assertEqual(independent.timeline['source_audio_clips'][0]['end_ms'], 2000)
        self.assertEqual(independent.timeline['clips'], trimmed.timeline['clips'])

        narration = ProjectNarration.objects.create(
            project=self.project, created_by=self.member, script='Fala', voice_id='test', voice_name='Test',
            model_id='test', characters=4, request_key=uuid4(), duration_ms=1000,
            status=ProjectNarration.Status.READY,
            audio_file=ContentFile(mp3_tone(660, 1), name='efeitos-narracao.mp3'),
        )
        _, narration_clip = edit_timeline(self.project, self.member, {
            'action': 'add', 'narration_id': str(narration.public_id), 'start_ms': 2000,
        })
        change('narration', narration_clip, {'pitch': {'enabled': True, 'semitones': 3}})
        music = BackgroundMusicTrack.objects.create(
            name='Trilha com efeito', audio_file=ContentFile(mp3_tone(1320, 1), name='efeitos-musica.mp3'),
        )
        TimelineRevisionService.update_music_tracks(self.project, self.member, [{
            'track_id': music.pk, 'clip_id': 'music-effect-test', 'start_ms': 3000, 'end_ms': 4000,
        }])
        TimelineRevisionService.update_music_volume(self.project, self.member, 1)
        final = change('music', 'music-effect-test', {'pitch': {'enabled': True, 'semitones': -4}})
        TimelineRevisionService.navigate_history(self.project, self.member, 'undo')
        self.project.refresh_from_db()
        self.assertNotIn('audio_effects', self.project.current_timeline_revision.timeline['music_tracks'][0])
        TimelineRevisionService.navigate_history(self.project, self.member, 'redo')
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_timeline_revision_id, final.pk)
        self.assertContains(self.client.get(reverse('external_media_project_preview', args=[self.project.public_id])),
                            'Efeitos de áudio')
        self.verify_sound(self.render(final), [(1.10, 370), (2.40, 785), (3.40, 1048)])

    def test_custom_audio_presets_persist_outside_project_revisions(self):
        url = reverse('external_media_audio_effect_presets')

        def command(**payload):
            response = self.client.post(url, payload, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        created = command(action='create', name=' Minha voz ', effects={
            'pitch': {'enabled': True, 'semitones': -3.5}, 'unknown': {'enabled': True},
        })
        key = created['id']
        self.assertEqual(created['presets'][key], {
            'name': 'Minha voz', 'effects': {'pitch': {'enabled': True, 'semitones': -3.5}},
        })
        command(action='rename', id=key, name='Minha voz 2')
        self.member.refresh_from_db()
        self.assertEqual(self.member.editor_audio_presets[key]['name'], 'Minha voz 2')
        command(action='delete', id=key)
        self.member.refresh_from_db()
        self.assertEqual(self.member.editor_audio_presets, {})
        self.assertFalse(self.project.timeline_revisions.exists())
