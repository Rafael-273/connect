"""Local assembly baseline; not a complete project or a Render workload."""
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
from django.test import TransactionTestCase
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.services import VideoAssemblyService


class AssemblyLocalBenchmark(TransactionTestCase):
    def test_assembly_baseline(self):
        output = os.getenv('ASSEMBLY_BENCH_OUTPUT')
        if not output:
            self.skipTest('Set ASSEMBLY_BENCH_OUTPUT explicitly')
        rows = []
        original = FFmpegRunner.run_capture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, count in [('small', 2), ('medium', 4), ('large', 8)]:
                sources = []
                for i in range(count):
                    source = root / f'{label}-{i}.mp4'
                    subprocess.run([settings.FFMPEG_BINARY, '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                        f'testsrc2=size=640x360:rate=30:duration=3', '-f', 'lavfi', '-i',
                        f'sine=frequency={440+i*20}:sample_rate=48000:duration=3', '-c:v', 'libx264',
                        '-preset', 'ultrafast', '-c:a', 'aac', '-shortest', str(source)], check=True)
                    sources.append(source)
                for sample in range(3):
                    work = root / f'{label}-work-{sample}'
                    work.mkdir()
                    calls = []
                    def tracked(runner, command, **kwargs):
                        start = time.monotonic()
                        try:
                            return original(runner, command, **kwargs)
                        finally:
                            calls.append({'binary': Path(str(command[0])).name, 'seconds': time.monotonic()-start,
                                          'encode': '-c:v' in command and 'libx264' in command})
                    before = resource.getrusage(resource.RUSAGE_CHILDREN)
                    start = time.monotonic()
                    with patch.object(FFmpegRunner, 'run_capture', tracked):
                        VideoAssemblyService().assemble(sources, work/'assembled.mp4',
                            SimpleNamespace(width=640, height=360), work)
                    elapsed = time.monotonic()-start
                    after = resource.getrusage(resource.RUSAGE_CHILDREN)
                    rows.append({'scenario': label, 'sources': count, 'sample': sample,
                        'wall_s': elapsed, 'child_cpu_s': (after.ru_utime+after.ru_stime)-(before.ru_utime+before.ru_stime),
                        'child_peak_rss_cumulative_kib': after.ru_maxrss,
                        'ffmpeg_calls': sum(c['binary']=='ffmpeg' for c in calls),
                        'ffprobe_calls': sum(c['binary']=='ffprobe' for c in calls),
                        'encodes': sum(c['encode'] for c in calls), 'calls': calls})
        Path(output).write_text(json.dumps(rows, indent=2))
