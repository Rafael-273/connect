import io
import json
import shutil
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .external_media.ffmpeg_runner import FFmpegRunner
from .external_media.overlays import OverlayRenderService
from .external_media.preview import TimelineRevisionService
from .external_media.text_composition import adapt_items, group_layers, new_text, sample_pose
from .external_media.text_raster import GraphicFrames
from .models.external_media import ExternalMediaProject, GraphicFontFace, ProjectBlockMedia
from .test_editor_persistence import EditorFixture


class GraphicTimelineTests(EditorFixture, TestCase):
    def mutation(self, payload, layer=None, project=None, want=200):
        project = project or self.project
        project.refresh_from_db()
        url = reverse('external_media_project_preview_overlay' if layer else 'external_media_project_preview_overlay_create',
                      args=[project.public_id, layer] if layer else [project.public_id])
        response = self.client.post(url, json.dumps(payload), content_type='application/json',
                                    HTTP_X_EDITOR_VERSION=str(project.editorial_version),
                                    HTTP_X_EDITOR_OPERATION=str(uuid.uuid4()))
        self.assertEqual(response.status_code, want, response.content[:300])
        return response.json()

    def layer(self, text='Culto', **options):
        answer = self.mutation({'graphic_version': 1, 'content': {'text': text}, 'start_ms': 500, 'end_ms': 4500, **options})
        return answer['overlay_id']

    def save_preset(self, payload):
        response = self.client.post(reverse('external_media_graphic_presets'), json.dumps(payload),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()['preset']

    def test_reorder_text_layers_relative_to_a_sibling(self):
        first = self.layer('Primeiro')
        second = self.layer('Segundo')
        third = self.layer('Terceiro')
        result = self.mutation({'graphic_action': 'reorder', 'target_id': second, 'placement': 'after'}, first)
        layers = [item['id'] for item in result['timeline']['overlays'] if item['id'] in (first, second, third)]
        self.assertEqual(layers, [second, first, third])
        self.mutation({'graphic_action': 'reorder', 'target_id': 'inexistente', 'placement': 'after'}, first, want=400)

    def test_root_graphic_keeps_blend_mode_and_existing_position_opacity(self):
        layer = self.layer('Celebração', position={'opacity': .65})
        self.mutation({'blend_mode': 'soft-light'}, layer)
        result = self.mutation({'content': {'text': 'Culto de celebração'}}, layer)
        graphic = next(item for item in result['timeline']['overlays'] if item['id'] == layer)
        self.assertEqual(graphic['blend_mode'], 'soft-light')
        self.assertEqual(graphic['position']['opacity'], .65)
        self.mutation({'blend_mode': 'invalid'}, layer, want=400)

    def test_paste_preserves_copied_group_and_spacing_in_one_revision(self):
        first = self.layer('Primeiro', end_ms=1500, style={'font_size': 93})
        second = self.layer('Segundo', start_ms=700, end_ms=1700)
        third = self.layer('Terceiro', start_ms=2300, end_ms=3100)
        grouped = self.mutation({'graphic_action': 'group', 'ids': [first, second]})
        group = grouped['overlay_id']
        self.mutation({'delete': True}, third)
        payload = {'graphic_action': 'paste_text', 'ids': [group, first, third],
                   'source_revision': grouped['revision'], 'start_ms': 5000}
        pasted = self.mutation(payload)
        overlays = {item['id']: item for item in pasted['timeline']['overlays']}
        new_group, new_third = pasted['overlay_ids']
        self.assertEqual(overlays[new_group]['start_ms'], 5000)
        self.assertEqual(overlays[new_third]['start_ms'], 6800)
        children = sorted((item for item in overlays.values() if item.get('parent_id') == new_group),
                          key=lambda item: item['start_ms'])
        self.assertEqual([(item['start_ms'], item['end_ms']) for item in children], [(5000, 6000), (5200, 6200)])
        self.assertEqual(children[0]['style']['font_size'], 93)
        self.assertEqual(overlays[first]['parent_id'], group)
        self.mutation({**payload, 'start_ms': 9000}, want=400)

    def test_timeline_groups_styles_composition_and_independent_instances(self):
        first = self.layer('Culto de', style={'color': '#FA3415', 'font_face': 'montserrat-400', 'underline': True})
        second = self.layer('Celebração', start_ms=750, position={'x': .42, 'y': .62}, style={'font_size': 93})
        third = self.layer('Domingo, às 19h', start_ms=1000, position={'x': .51, 'y': .74})
        preset = self.save_preset({'kind': 'STYLE', 'name': 'Título', 'project': str(self.project.public_id), 'overlay_id': first})
        updated = self.mutation({'graphic_action': 'apply_style', 'preset_id': preset['id']}, second)
        styled = next(item for item in updated['timeline']['overlays'] if item['id'] == second)
        self.assertEqual(styled['start_ms'], 750)
        self.assertEqual(styled['position']['x'], .42)
        self.assertEqual(styled['content']['text'], 'Celebração')
        self.assertTrue(styled['style']['underline'])

        result = self.mutation({'graphic_action': 'group', 'ids': [second, third, first], 'name': 'Aviso'})
        group = result['overlay_id']
        self.mutation({
            'position': {'rotation': 14, 'opacity': .75, 'scale': 1.15},
            'start_ms': 1500, 'end_ms': 5500,
            'keyframes': [{'time_ms': 1500, 'x': .62}],
            'transitions': {'out': {'duration_ms': 900, 'effects': [{'type': 'blur_fade', 'blur': 6}]}},
        }, group)
        self.mutation({'keyframes': [{'time_ms': 200, 'opacity': .5}, {'time_ms': 800, 'opacity': 1}]}, third)
        self.mutation({'locked': True}, group)
        self.mutation({'position': {'x': .3}}, third, want=400)
        self.mutation({'locked': False}, group)
        preset = self.save_preset({'kind': 'COMPOSITION', 'name': 'Aviso pronto', 'project': str(self.project.public_id), 'overlay_id': group})
        thumb = self.client.get(preset['thumbnail'])
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(Image.open(io.BytesIO(thumb.content)).mode, 'RGBA')
        original = ProjectBlockMedia.objects.get(project=self.project)
        other_project = ExternalMediaProject.objects.create(
            name='Outra edição', template_version=self.project.template_version,
            created_by=self.member, status=ExternalMediaProject.Status.AWAITING_REVIEW,
        )
        ProjectBlockMedia.objects.create(project=other_project, block=original.block, position=1,
                                         file=original.file, original_filename=original.original_filename, duration_ms=10000)
        TimelineRevisionService.ensure_initial(other_project, self.member)
        data = self.mutation({'graphic_action': 'insert_preset', 'preset_id': preset['id'], 'start_ms': 2000}, project=other_project)
        new_group = data['overlay_id']
        copy = [layer for layer in data['timeline']['overlays'] if layer.get('parent_id') == new_group]
        self.assertEqual([layer['start_ms'] for layer in copy], [2000, 2250, 2500])
        self.assertEqual(copy[2]['keyframes'][-1]['time_ms'], 800)
        self.assertTrue(set(layer['id'] for layer in copy).isdisjoint({first, second, third}))
        self.mutation({'content': {'text': 'Alterado'}}, copy[0]['id'], project=other_project)
        data = self.mutation({'graphic_action': 'insert_preset', 'preset_id': preset['id'], 'start_ms': 3000}, project=other_project)
        self.assertIn('Culto de', [layer.get('content', {}).get('text') for layer in data['timeline']['overlays']])
        page = self.client.get(reverse('external_media_project_preview', args=[other_project.public_id]))
        self.assertContains(page, 'Alterado')
        ungrouped = self.mutation({'graphic_action': 'ungroup'}, new_group, project=other_project)
        layers = ungrouped['timeline']['overlays']
        self.assertFalse(any(layer.get('parent_id') == new_group for layer in layers))
        copy_after = next(layer for layer in layers if layer['id'] == copy[0]['id'])
        self.assertEqual(copy_after['position']['scale'], 1.15)

    def test_font_upload_is_shared_and_removal_keeps_saved_revision_renderable(self):
        endpoint = reverse('external_media_graphic_fonts')
        data = (Path(settings.BASE_DIR) / 'static/fonts/subtitles/Montserrat-SemiBold.ttf').read_bytes()
        font_ids = []
        for _ in range(2):
            response = self.client.post(endpoint, {'font': SimpleUploadedFile('custom.ttf', data), 'license': 'confirmed'})
            self.assertEqual(response.status_code, 200, response.content)
            font_ids.append(response.json()['font']['id'])
        self.assertEqual(font_ids[0], font_ids[1])
        self.assertEqual(GraphicFontFace.objects.count(), 1)
        layer = self.layer('Água viva\nCelebração', style={'font_face': font_ids[0], 'shadow_enabled': True,
                           'stroke_enabled': True, 'letter_spacing': 2, 'vertical_alignment': 'bottom'},
                           position={'box_width': 450, 'box_height': 220})
        asset = reverse('external_media_project_preview_overlay_asset', args=[self.project.public_id, layer])
        png = self.client.get(asset)
        self.assertEqual(png.status_code, 200)
        retired = self.client.post(endpoint, json.dumps({'action': 'remove', 'id': font_ids[0]}), content_type='application/json')
        self.assertEqual(retired.status_code, 200)
        self.assertNotIn(font_ids[0], [font['id'] for font in self.client.get(endpoint).json()['fonts']])
        self.assertEqual(self.client.get(asset).content, png.content)
        self.assertEqual(self.client.get(asset, HTTP_IF_NONE_MATCH=png['ETag']).status_code, 304)

    @override_settings(GOOGLE_FONTS_API_KEY='test-configuration')
    def test_google_catalog_import_downloads_only_selected_variant(self):
        endpoint = reverse('external_media_graphic_fonts')
        mock_catalog = Mock()
        mock_catalog.json.return_value = {'items': [{'family': 'Catalog fixture', 'variants': ['regular', '700'],
            'files': {'700': 'http://fonts.gstatic.com/s/example/v1/example.ttf'}}]}
        mock_font = Mock(status_code=200)
        mock_font.iter_content.return_value = [(Path(settings.BASE_DIR) / 'static/fonts/subtitles/Montserrat-Bold.ttf').read_bytes()]
        mock_context = Mock()
        mock_context.__enter__ = Mock(return_value=mock_font)
        mock_context.__exit__ = Mock(return_value=False)
        with patch('website.external_media.text_library.cache') as cache, \
             patch('website.external_media.text_library.requests.get', side_effect=[mock_catalog, mock_catalog, mock_context]) as get:
            cache.get.return_value = None
            response = self.client.get(endpoint, {'source': 'google', 'q': 'catalog'})
            self.assertEqual(response.json()['families'][0]['variants'], ['regular', '700'])
            self.assertEqual(get.call_count, 1)
            response = self.client.post(endpoint, json.dumps({'family': 'Catalog fixture', 'variant': '700'}), content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['font']['source'], 'google')
            self.assertEqual(get.call_args.args[0], 'https://fonts.gstatic.com/s/example/v1/example.ttf')


class GraphicCompositionTests(SimpleTestCase):
    def make_items(self, sequence):
        items = []
        for index, (x, color) in enumerate(((.3, '#EF2222'), (.53, '#22EF22'), (.72, '#2222EF'))):
            item = {'id': str(index), 'type': 'TEXT', 'source': 'MANUAL', 'start_ms': 200 + index * 100, 'end_ms': 1500}
            new_text(item, sequence)
            item['position'].update(x=x, y=.5, box_width=132, box_height=132)
            item['content'] = {'text': ''}
            item['style'].update(background_enabled=True, background=color, background_opacity=1)
            items.append(item)
        group = group_layers(items, ['0', '1', '2'], 'Teste', sequence)
        return items, group

    def test_adaptation_preserves_proportions_and_offsets(self):
        source = {'width': 1920, 'height': 1080}
        items, original = self.make_items(source)
        for width, height in [(1080, 1920), (1080, 1080), (1920, 1080)]:
            target = {'width': width, 'height': height}
            new = adapt_items([original, *items[:-1]], source, target, 500)
            group, first, second, third = new
            self.assertEqual([layer['start_ms'] for layer in new], [500, 500, 600, 700])
            self.assertTrue(all(layer['parent_id'] == group['id'] for layer in (first, second, third)))
            scale = min(width / 1920, height / 1080)
            self.assertAlmostEqual((third['position']['x'] - first['position']['x']) * width,
                                   (.72 - .3) * 1920 * scale)
            self.assertEqual(first['position']['box_width'], 132)
            self.assertAlmostEqual(first['position']['scale'] * min(width, height) / 1080, scale)

    @skipUnless(shutil.which(settings.FFMPEG_BINARY), 'FFmpeg não está disponível.')
    @override_settings(EXTERNAL_MEDIA_FFMPEG_TIMEOUT=30)
    def test_group_render_respects_timing_alpha_motion_and_layer_order_without_audio(self):
        w, h = 320, 180
        sequence = {'width': w, 'height': h, 'duration_ms': 2000}
        items, group = self.make_items(sequence)
        group['position']['opacity'] = .6
        group['position']['rotation'] = 9
        items[0]['keyframes'] = [{'time_ms': 0, 'x': .3}, {'time_ms': 500, 'x': .42}]
        group['keyframes'] = [{'time_ms': 0, 'y': .5, 'opacity': .6}, {'time_ms': 800, 'y': .62, 'opacity': .6}]
        group['transitions'] = {'out': {'duration_ms': 300, 'easing': 'linear', 'effects': [{'type': 'blur_fade', 'blur': 9}]}}
        static = {'id': 'static', 'type': 'TEXT', 'source': 'MANUAL', 'start_ms': 900, 'end_ms': 1900}
        new_text(static, sequence)
        static['position'].update(x=.8, y=.79, box_width=90, box_height=90)
        static['style'].update(background_enabled=True, background='#EEEE22', background_opacity=1)
        items.append(static)
        compositor = GraphicFrames(items, w, h, sequence)
        self.assertAlmostEqual(sample_pose(items[0], 250)['x'], .36)
        runner = FFmpegRunner()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / 'video.mp4', root / 'output.mp4'
            runner.run([settings.FFMPEG_BINARY, '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=2',
                        '-an', '-c:v', 'libx264', str(source)])
            result = OverlayRenderService(runner).apply(source, output, items, w, h, root, sequence=sequence)
            self.assertEqual(result, output)
            for ms in (100, 500, 1000, 1700, 1933):
                expected = Image.new('RGBA', (w, h), 'black')
                for item in (group, static):
                    expected.alpha_composite(compositor.frame(item, ms))
                file = root / f'{ms}.png'
                runner.run([settings.FFMPEG_BINARY, '-y', '-i', str(output), '-ss', str(ms / 1000),
                            '-frames:v', '1', '-threads', '1', str(file)])
                actual = Image.open(file).convert('RGB')
                for x in range(10, w - 2, 4):
                    for y in range(10, h - 2, 4):
                        rgb = expected.getpixel((x, y))[:3]
                        if any(expected.getpixel((x + dx, y + dy))[:3] != rgb
                               for dx in (-2, 0, 2) for dy in (-2, 0, 2)):
                            continue
                        self.assertLessEqual(max(abs(a - b) for a, b in zip(actual.getpixel((x, y)), rgb)), 32, (ms, x, y))
