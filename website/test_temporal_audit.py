"""Local temporal measurements. Use editor_browser_test_settings and an offline container."""
import array
import json
import os
import shutil
import subprocess
from bisect import bisect_right
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.files import File
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from website.ai.service import TranscriptionSegment
from website.external_media.preview import ProjectProxyService, TimelineRevisionService
from website.external_media.render_cache import RenderCheckpointCache
from website.external_media.services import ExternalMediaProjectPipeline, VideoAssemblyService
from website.models import MinistryMembership
from website.models.external_media import (
    ExternalMediaProject, MediaAsset, MediaTemplate, MediaTemplateBlock,
    MediaTemplatePlugin, MediaTemplateVersion, ProjectBlockMedia, SharedSourceProxy,
)
from website.test_external_media import ExternalMediaFixtureMixin


def ffmpeg(*args):
    return subprocess.check_output([settings.FFMPEG_BINARY, '-v', 'error', '-threads', '1', *map(str, args)])


def fixture(path, color, frequency, *, seconds=1, fps=30, size='160x90',
            audio_seconds=None, delay=0, vfr=False, utterance=None, lead_ms=0):
    audio_seconds = seconds if audio_seconds is None else audio_seconds
    filters = [
        f'drawtext=text={color}-%{{n}}:x=4:y=4:fontsize=10:fontcolor=white',
    ]
    if vfr:
        filters.append("select='not(eq(mod(n,5),2))'")
    audio = f'sine=frequency={frequency}:sample_rate=48000:duration={audio_seconds}'
    if utterance:
        audio = f'flite=text={utterance}:voice=slt,adelay={lead_ms},apad,atrim=duration={seconds}'
    ffmpeg('-y', '-f', 'lavfi', '-i', f'color={color}:size={size}:rate={fps}:duration={seconds}',
           '-itsoffset', delay, '-f', 'lavfi', '-i', audio, '-vf', ','.join(filters),
           '-fps_mode', 'vfr', '-c:v', 'libx264', '-preset', 'ultrafast',
           '-c:a', 'aac', path)


def stream_probe(path):
    return json.loads(subprocess.check_output([
        settings.FFPROBE_BINARY, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path),
    ]))


def read_media(path, planned_boundaries=(), colors=(), *, speech=False, caption_pixels=False):
    probe = stream_probe(path)
    pts = json.loads(subprocess.check_output([
        settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'v:0', '-show_frames',
        '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'json', str(path),
    ]))['frames']
    rgb = ffmpeg('-i', path, '-vf', 'crop=2:2:iw/2:ih/2,scale=1:1,format=rgb24',
                 '-fps_mode', 'passthrough', '-an', '-f', 'rawvideo', '-')
    frames = [
        (round(1000 * float(frame['best_effort_timestamp_time']), 3),
         ('red', 'green', 'blue')[max(range(3), key=rgb[index * 3:index * 3 + 3].__getitem__)])
        for index, frame in enumerate(pts)
    ]
    assert len(frames) == len(rgb) // 3
    runs = [{'at_ms': next(run)[0], 'color': color} for color, run in groupby(frames, lambda row: row[1])]
    pcm = array.array('h')
    pcm.frombytes(ffmpeg('-i', path, '-vn', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'))
    audio = []
    for start in range(0, len(pcm) - 80, 80):
        samples = pcm[start:start + 80]
        crossings = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
        freq = min((400, 800, 1200), key=lambda value: abs(crossings * 100 - value))
        active = 'speech' if speech else ('red', 'green', 'blue')[(400, 800, 1200).index(freq)]
        audio.append(active if max(samples) - min(samples) > 700 else 'silence')
    audio_runs = [
        {'at_ms': start * 10, 'signal': signal}
        for signal, run in groupby(enumerate(audio), lambda row: row[1])
        for start, _ in [next(run)]
    ]
    measurement = {
        'container_ms': round(1000 * float(probe['format']['duration']), 3),
        'streams': [{key: stream.get(key) for key in (
            'codec_type', 'start_time', 'duration', 'time_base', 'avg_frame_rate', 'nb_frames',
        )} for stream in probe['streams']],
        'color_changes': runs, 'audio_changes_10ms': audio_runs, 'frame_count': len(frames),
        'wrong_frames': (sum(color != colors[bisect_right(planned_boundaries, pts)] for pts, color in frames)
                         if colors else None),
        'boundaries': [{
            'expected_ms': time,
            'observed_ms': run['at_ms'],
            'delta_ms': round(run['at_ms'] - time, 3),
            'frames_near': [frame for frame in frames if abs(frame[0] - time) < 70],
        } for time, run in zip(planned_boundaries, runs[1:])],
    }
    if caption_pixels:
        # All fixture exports have a 160x90 canvas. Exclude the white frame
        # counter at the top. The three solid source colors are dark in gray.
        gray = ffmpeg('-i', path, '-vf', 'crop=160:70:0:20,format=gray',
                      '-fps_mode', 'passthrough', '-an', '-f', 'rawvideo', '-')
        size = 160 * 70
        assert len(gray) == size * len(frames)
        present = [sum(pixel >= 200 for pixel in gray[i:i + size]) >= 3 for i in range(0, len(gray), size)]
        measurement['bright_caption_pixels'] = [
            {'at_ms': frames[i][0], 'visible': value}
            for i, value in enumerate(present) if not i or value != present[i - 1]
        ]
    return measurement


@override_settings(EXTERNAL_MEDIA_TAKE_SUGGESTIONS_ENABLED=False, RENDER_WORKFLOW_ENABLED=False)
class TemporalAudit(ExternalMediaFixtureMixin, TransactionTestCase):
    def test_preparation_and_render(self):
        if settings.USE_S3 or settings.DATABASES['default']['ENGINE'] != 'django.db.backends.sqlite3':
            self.fail('Use the isolated editor_browser_test_settings profile')
        self.preset.width, self.preset.height = 160, 90
        self.preset.save(update_fields=['width', 'height'])
        template = MediaTemplate.objects.create(name='Auditoria temporal', slug='auditoria-temporal')
        self.version = MediaTemplateVersion.objects.create(
            template=template, preset=self.preset, subtitle_style=self.style, output_languages=['pt'],
            interactive_preview_enabled=True,
        )
        self.blocks = {
            number: MediaTemplateBlock.objects.create(
                version=self.version, key=f'block-{number}', name=f'Bloco {number}', order=number,
                is_required=False, min_occurrences=0, max_occurrences=60,
            )
            for number in range(1, 10)
        }
        MediaTemplatePlugin.objects.create(version=self.version, code=MediaTemplatePlugin.Code.SUBTITLE_PT)
        MinistryMembership.objects.create(member=self.member, ministry=self.ministry)
        self.client.force_login(self.user)
        self.results = {}
        with TemporaryDirectory() as root, patch('website.external_media.thumbnails.TimelineThumbnailService.request'):
            root = Path(root)
            self.assets = {}
            for color, frequency, options in [
                ('red', 400, {}),
                ('green', 800, {}),
                ('blue', 1200, {}),
                ('red-long-audio', 400, {'audio_seconds': 0.67, 'seconds': 1}),
                ('green-vfr', 800, {'fps': 25, 'seconds': 1.72, 'size': '90x160',
                                  'delay': .12, 'audio_seconds': 1.15, 'vfr': True}),
                ('blue-fractional', 1200, {'fps': '24000/1001', 'seconds': 1.37}),
            ]:
                path = root / f'{color}.mp4'
                fixture(path, color.split('-')[0], frequency, **options)
                self.assets[color] = path
            self.results['input_media'] = {name: read_media(path) for name, path in self.assets.items()}

            self.run_case('integer', ['red', 'green', 'blue'], [1, 2, 2], [
                (770, 990, 'primeira', 'word'), (950, 1120, 'agora', 'word'),
                (1720, 1980, 'segunda', 'word'), (2000, 2200, 'mensagem', 'word'),
            ], rerun=True, delivery=True)
            self.run_case('fractional', ['red', 'green-vfr', 'blue-fractional'], [1, 2, 2], [
                (800, 920, 'primeira', 'word'), (970, 1080, 'agora', 'word'),
                (1170, 1310, 'segunda', 'word'), (1900, 2100, 'mensagem', 'word'),
            ], trims={0: [(231, 642), (701, 971)]}, delivery=True)
            profile = ProjectProxyService._profile(None)
            profile.max_width = settings.EXTERNAL_MEDIA_PROXY_WIDTH
            profile.video_crf = settings.EXTERNAL_MEDIA_PROXY_CRF
            profile.save(update_fields=['max_width', 'video_crf'])
            self.run_case('unequal_av', ['red-long-audio', 'green', 'blue'], [1, 2, 2], [
                (750, 900, 'primeira', 'word'), (950, 1120, 'agora', 'word'),
                (1180, 1300, 'segunda', 'word'), (2110, 2300, 'ultima', 'word'),
            ], rerun=True, delivery=True)
            self.run_case('long_batched', ['red', 'green-vfr', 'blue-fractional'] * 9,
                          [number for number in range(1, 10) for _ in range(3)], delivery=True)
            speech_names, speech_words = [], []
            for i, (color, utterance, lead) in enumerate([
                ('red', 'first', 400), ('green', 'second', 0), ('blue', 'last', 250),
            ]):
                name = f'{color}-speech'
                path = root / f'{name}.mp4'
                fixture(path, color, 0, seconds=1.2, utterance=utterance, lead_ms=lead)
                self.assets[name] = path
                speech_names.append(name)
                measurement = read_media(path, speech=True)
                signals = measurement['audio_changes_10ms']
                on = next(row['at_ms'] for row in signals if row['signal'] == 'speech')
                off = signals[-1]['at_ms']
                speech_words.append((i * 1200 + on, i * 1200 + off, utterance, 'word'))
                self.results['input_media'][name] = measurement
            self.run_case('spoken_fixture', speech_names, [1, 2, 3], speech_words, delivery=True, speech=True)
            self.run_case('segment_fallback', ['red', 'green'], [1, 2], [
                (870, 1260, 'primeira agora segunda', 'segment'),
            ])
            output = os.environ.get('TEMPORAL_AUDIT_OUTPUT')
            if output:
                Path(output).write_text(json.dumps(self.results, indent=2), encoding='utf-8')
            for name in ('integer', 'fractional', 'unequal_av', 'long_batched', 'spoken_fixture'):
                case = self.results[name]
                self.assertEqual(case['analysis_ends'], case['timeline_ends'], name)
                for stage in ('master', 'delivery'):
                    for boundary in case[stage]['boundaries']:
                        self.assertLessEqual(abs(boundary['delta_ms']), 1000 / 30, (name, stage, boundary))
            case = self.results['segment_fallback']
            boundary = case['timeline_ends'][0]
            self.assertEqual(case['captions'], [[boundary, 1260, 'primeira agora segunda']])
            self.assertEqual(case['caption_review_required'], [True])
            case = self.results['fractional']
            vfr_proxy = next(proxy for proxy in case['proxies'] if proxy['source_ms'] == 1680)
            audio_start = next(item['at_ms'] for item in vfr_proxy['decoded']['audio_changes_10ms']
                               if item['signal'] == 'green')
            self.assertGreaterEqual(audio_start, 90)
            self.assertLessEqual(audio_start, 130)
        output = os.environ.get('TEMPORAL_AUDIT_OUTPUT')
        if output:
            Path(output).write_text(json.dumps(self.results, indent=2), encoding='utf-8')
        for label, data in self.results.items():
            if label == 'input_media':
                continue
            print(label, 'ranges', data['analysis_ends'], 'timeline', data['timeline_ends'],
                  'master transitions', [r['at_ms'] for r in data['master']['color_changes']],
                  'delivery transitions', [r['at_ms'] for r in data.get('delivery', {}).get('color_changes', [])],
                  'captions', data['captions'], 'checkpoints', data['cache'])

    def run_case(self, label, names, blocks, words=(), trims=None, *, rerun=False, delivery=False, speech=False):
        project = ExternalMediaProject.objects.create(name=label, template_version=self.version, created_by=self.member)
        colors = []
        for index, (name, block) in enumerate(zip(names, blocks)):
            path = self.assets[name]
            ranges = (trims or {}).get(index, [])
            colors.extend([name.split('-')[0]] * max(1, len(ranges)))
            with path.open('rb') as source:
                ProjectBlockMedia.objects.create(
                    project=project, block=self.blocks[block],
                    position=index + 1, original_filename=path.name, file=File(source, name=path.name),
                    file_size=path.stat().st_size,
                    trim_ranges=[{'start_ms': start, 'end_ms': end} for start, end in ranges],
                )
        fake_ai = Mock()
        fake_ai.transcribe_segments.return_value = [TranscriptionSegment(*value) for value in words]
        cache_metrics, concat_inputs = [], []
        concat = VideoAssemblyService._concat_group
        for _ in range(2 if rerun else 1):
            hits, encodes = [], []
            restore, create_proxy = RenderCheckpointCache.restore, VideoAssemblyService.create_proxy

            def tracked_restore(cache, key, destination, expected_duration_ms=None):
                result = restore(cache, key, destination, expected_duration_ms)
                if result:
                    hits.append(Path(destination).name)
                return result

            def tracked_proxy(assembly, source, destination, *args, **kwargs):
                encodes.append(Path(destination).name)
                return create_proxy(assembly, source, destination, *args, **kwargs)

            def tracked_concat(assembly, paths, output, intervals=None):
                if label in {'integer', 'fractional', 'unequal_av'} and not concat_inputs:
                    concat_inputs.extend(stream_probe(path) for path in paths)
                return concat(assembly, paths, output, intervals)

            with patch('website.external_media.services.get_ai_service', return_value=fake_ai), \
                    patch.object(RenderCheckpointCache, 'restore', tracked_restore), \
                    patch.object(VideoAssemblyService, 'create_proxy', tracked_proxy), \
                    patch.object(VideoAssemblyService, '_concat_group', tracked_concat):
                ExternalMediaProjectPipeline().run(project.pk)
            project.refresh_from_db()
            self.assertEqual(project.status, ExternalMediaProject.Status.AWAITING_REVIEW)
            timeline = project.current_timeline_revision.timeline
            ends = [clip['timeline_out_ms'] for clip in timeline['clips']]
            analysis_ends = [row['end_ms'] for row in project.configuration['analysis_source_block_ranges']]
            # Ignore internal boundaries between consecutive cuts of the same color.
            cuts = [i for i in range(1, len(colors)) if colors[i] != colors[i - 1]]
            visible = [colors[0], *(colors[i] for i in cuts)]
            master = read_media(project.render_job.original_video.path, [ends[i - 1] for i in cuts], visible, speech=speech)
            captions = [[c['start_ms'], c['end_ms'], c['text']] for c in timeline['captions']]
            cache_metrics.append({'proxy_encodes': encodes, 'checkpoint_hits': hits,
                                  'visual': master['color_changes'], 'captions': captions})
        self.assertEqual(len(ends), len(colors))
        self.assertEqual(fake_ai.transcribe_segments.call_count, 2 if rerun else 1)
        result = {
            'analysis_ends': analysis_ends, 'timeline_ends': ends, 'master': master,
            'captions': captions, 'transcript': words, 'cache': cache_metrics,
            'caption_review_required': [cue.get('timing_review_required') for cue in timeline['captions']],
            'clip_ranges': [[c['timeline_in_ms'], c['timeline_out_ms'], c['source_in_ms'], c['source_out_ms'],
                             c['block']['key']] for c in timeline['clips']],
            'proxies': [{
                'source_ms': row.source_duration_ms, 'proxy_ms': row.duration_ms,
                'decoded': (read_media(row.file.path, speech=speech) if label in {
                    'integer', 'fractional', 'unequal_av', 'spoken_fixture',
                } else None),
            } for row in SharedSourceProxy.objects.filter(
                file__in=project.source_proxies.values_list('proxy_file', flat=True),
            ).order_by('pk')],
            'normalized_streams': [[
                [stream['codec_type'], stream.get('start_time'), stream.get('duration')]
                for stream in probe['streams']
            ] for probe in concat_inputs],
            'stored_caption_rows': list(project.render_job.subtitle_tracks.get(is_source=True)
                                       .cues.order_by('start_ms').values_list('start_ms', 'end_ms', 'text')),
        }
        if rerun:
            self.assertEqual(cache_metrics[0]['visual'], cache_metrics[1]['visual'])
            self.assertEqual(cache_metrics[0]['captions'], cache_metrics[1]['captions'])
        if label in {'integer', 'fractional', 'unequal_av'}:
            self.capture_browser_fixture(label, project, timeline)
        if delivery:
            TimelineRevisionService.approve(project, self.member)
            ExternalMediaProjectPipeline().render(project.pk)
            project.refresh_from_db()
            self.assertEqual(project.status, ExternalMediaProject.Status.FINISHED)
            asset = project.render_job.assets.get(kind=MediaAsset.Kind.VIDEO, language='pt')
            result['delivery'] = read_media(
                asset.file.path, [ends[i - 1] for i in cuts], visible,
                speech=speech, caption_pixels=bool(words),
            )
            srt = project.render_job.assets.filter(kind=MediaAsset.Kind.SRT, language='pt').first()
            if srt:
                result['delivery_srt'] = Path(srt.file.path).read_text(encoding='utf-8')
        self.results[label] = result

    def capture_browser_fixture(self, label, project, timeline):
        page_url = reverse('external_media_project_preview', args=[project.public_id])
        response = self.client.get(page_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['timeline']['clips'], timeline['clips'])
        self.assertEqual(response.context['timeline']['captions'], timeline['captions'])
        target = os.environ.get('TEMPORAL_AUDIT_BROWSER_DIR')
        if not target:
            return
        root = Path(target) / label
        root.mkdir(parents=True, exist_ok=True)
        (root / 'preview.html').write_bytes(response.content)
        media = {}
        for proxy in project.source_proxies.all():
            asset = next((asset for asset in timeline['assets'] if asset['id'] == proxy.source_id), None)
            if asset and asset.get('url'):
                filename = f'{proxy.pk}.mp4'
                shutil.copyfile(proxy.proxy_file.path, root / filename)
                media[asset['url']] = filename
        (root / 'routes.json').write_text(json.dumps({'page': page_url, 'media': media}), encoding='utf-8')
