"""Benchmark an already generated shared source proxy versus preparation."""
import hashlib
import inspect
import json
import os
import resource
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.files.base import ContentFile
from django.test import TransactionTestCase
from website.external_media.canonical import SourceManifestBuilder
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.preview import ProjectProxyService
from website.external_media.services import AssemblySource, ExternalMediaProjectPipeline
from website.external_media.source_proxies import SharedSourceProxyService
from website.test_editor_persistence import EditorFixture


class SourceProxyBenchmark(EditorFixture, TransactionTestCase):
    def test_run_benchmark(self):
        output_path = os.environ.get('SOURCE_PROXY_BENCH_OUTPUT')
        if not output_path:
            self.skipTest('Set SOURCE_PROXY_BENCH_OUTPUT for an explicit local benchmark')
        results = []
        real_run = FFmpegRunner.run_capture
        profile = ProjectProxyService._profile(self.project)
        profile.max_width = settings.EXTERNAL_MEDIA_PROXY_WIDTH
        profile.video_crf = settings.EXTERNAL_MEDIA_PROXY_CRF
        profile.fps = 30
        profile.audio_bitrate_kbps = 96
        profile.save()
        item = self.project.block_media.first()
        with tempfile.TemporaryDirectory() as tmpdir:
            for label, duration, size in [('small', 5, '640x360'), ('medium', 15, '1280x720'), ('large', 30, '1280x720')]:
                source = Path(tmpdir) / f'{label}.mp4'
                subprocess.run([settings.FFMPEG_BINARY, '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'testsrc2=size={size}:rate=30:duration={duration}', '-f', 'lavfi', '-i',
                    f'sine=frequency=440:sample_rate=48000:duration={duration}', '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-c:a', 'aac', '-shortest', str(source)], check=True)
                item.file.save(f'{label}.mp4', ContentFile(source.read_bytes()), save=True)
                shared = SharedSourceProxyService.resolve(item.file, profile, item.pk, project_id=self.project.pk, operation='project-preview')
                pipeline = ExternalMediaProjectPipeline()
                pipeline._source_manifest = SourceManifestBuilder.build(self.project)
                source_id = next(x['id'] for x in pipeline._source_manifest['sources'] if x.get('source_reference') == str(item.pk))
                assembly = AssemblySource(Path(item.file.path), label=source_id)
                for sample in range(3):
                    calls = []
                    def tracked(runner, command, **kwargs):
                        started = time.monotonic()
                        try:
                            return real_run(runner, command, **kwargs)
                        finally:
                            calls.append({'binary': Path(str(command[0])).name, 'seconds': time.monotonic()-started,
                                'video_encode': '-c:v' in command and 'libx264' in command})
                    usage0 = resource.getrusage(resource.RUSAGE_CHILDREN)
                    started = time.monotonic()
                    with patch.object(FFmpegRunner, 'run_capture', tracked):
                        options = {'project': self.project} if 'project' in inspect.signature(pipeline._create_proxies).parameters else {}
                        proxies = pipeline._create_proxies([assembly], Path(tmpdir), **options)
                    elapsed = time.monotonic()-started
                    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    produced = Path(proxies[0].path)
                    def digest(stream, fmt):
                        data = subprocess.check_output([settings.FFMPEG_BINARY, '-v', 'error', '-i', str(produced), '-map', f'0:{stream}:0', '-f', fmt, '-'])
                        return hashlib.sha256(data).hexdigest()
                    results.append({'scenario': label, 'source_duration_s': duration, 'resolution': size, 'sample': sample,
                        'wall_s': elapsed, 'child_cpu_s': (usage.ru_utime+usage.ru_stime)-(usage0.ru_utime+usage0.ru_stime),
                        'children_maxrss_kib_cumulative': usage.ru_maxrss, 'ffmpeg_calls': sum(x['binary']=='ffmpeg' for x in calls),
                        'ffprobe_calls': sum(x['binary']=='ffprobe' for x in calls), 'video_encodes': sum(x['video_encode'] for x in calls),
                        'subprocess_wall_s': sum(x['seconds'] for x in calls), 'output_bytes': produced.stat().st_size,
                        'video_framemd5_sha256': digest('v', 'framemd5'), 'audio_md5_sha256': digest('a', 'md5'),
                        'shared_key': shared.key})
        Path(output_path).write_text(json.dumps(results, indent=2))
