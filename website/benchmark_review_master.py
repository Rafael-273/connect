"""Local repeatable benchmark of ProjectProxyService.prepare, not a production workload.

Run with Django test runner using disposable SQLite and local FFmpeg. Set
REVIEW_MASTER_BENCH_OUTPUT to save raw samples. Synthetic continuous master
fixtures isolate the legacy master-proxy encode; they are not complete projects.
"""
import json
import os
import resource
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.files.base import ContentFile
from django.test import TransactionTestCase
from safedelete.models import HARD_DELETE
from website.models.external_media import ProjectSourceProxy

from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.preview import ProjectProxyService, REVIEW_MASTER_PROXY_ID
from website.test_editor_persistence import EditorFixture


class ReviewMasterBenchmark(EditorFixture, TransactionTestCase):
    def test_run_benchmark(self):
        output_path = os.environ.get('REVIEW_MASTER_BENCH_OUTPUT')
        if not output_path:
            self.skipTest('Set REVIEW_MASTER_BENCH_OUTPUT for an explicit local benchmark')
        results = []
        real_run = FFmpegRunner.run_capture
        profile = ProjectProxyService._profile(self.project)
        shared = SimpleNamespace(file=SimpleNamespace(name='synthetic-shared-proxy.mp4'),
                                 duration_ms=10000, key='fixture-shared-key')
        with tempfile.TemporaryDirectory() as tmpdir:
            for label, duration, size in [('small', 5, '640x360'), ('medium', 15, '1280x720'), ('large', 30, '1280x720')]:
                source = Path(tmpdir) / f'{label}.mp4'
                subprocess.run([settings.FFMPEG_BINARY, '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'testsrc2=size={size}:rate=30:duration={duration}', '-f', 'lavfi', '-i',
                    f'sine=frequency=440:sample_rate=48000:duration={duration}', '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-c:a', 'aac', '-shortest', str(source)], check=True)
                job = self.project.render_job
                job.original_video.save(f'{label}.mp4', ContentFile(source.read_bytes()), save=True)
                self.project.refresh_from_db()
                for sample in range(3):
                    ProjectSourceProxy.all_objects.filter(project=self.project, source_id=REVIEW_MASTER_PROXY_ID).delete(force_policy=HARD_DELETE)
                    calls = []
                    def tracked(runner, command, **kwargs):
                        started = time.monotonic()
                        try:
                            return real_run(runner, command, **kwargs)
                        finally:
                            calls.append({'binary': Path(str(command[0])).name,
                                'seconds': time.monotonic()-started,
                                'video_encode': '-c:v' in command and 'libx264' in command})
                    start_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    started = time.monotonic()
                    with patch.object(FFmpegRunner, 'run_capture', tracked), \
                         patch('website.external_media.source_proxies.SharedSourceProxyService.resolve', return_value=shared), \
                         patch('website.external_media.thumbnails.TimelineThumbnailService.request'):
                        ProjectProxyService.prepare(self.project)
                    elapsed = time.monotonic()-started
                    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
                    master = self.project.source_proxies.filter(source_id=REVIEW_MASTER_PROXY_ID).first()
                    results.append({'scenario': label, 'source_duration_s': duration, 'resolution': size, 'sample': sample,
                        'wall_s': elapsed, 'child_cpu_s': (usage.ru_utime+usage.ru_stime)-(start_usage.ru_utime+start_usage.ru_stime),
                        'children_maxrss_kib_cumulative': usage.ru_maxrss, 'ffmpeg_calls': sum(x['binary']=='ffmpeg' for x in calls),
                        'ffprobe_calls': sum(x['binary']=='ffprobe' for x in calls),
                        'video_encodes': sum(x['video_encode'] for x in calls),
                        'subprocess_wall_s': sum(x['seconds'] for x in calls),
                        'master_proxy_bytes': master.proxy_file.size if master and master.proxy_file else 0})
        Path(output_path).write_text(json.dumps(results, indent=2))
