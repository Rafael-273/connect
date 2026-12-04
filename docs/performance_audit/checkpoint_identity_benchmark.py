"""Compare repeated checkpoint identification within one concat group.

Run with Django configured and a writable temporary directory. No production data
or S3 access; this measures local hashing and page-cache effects, not encoding.
"""
import json
import os
import resource
import statistics
import tempfile
import time
from pathlib import Path

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'website.editor_browser_test_settings')
import django
django.setup()

from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.render_cache import RenderCheckpointCache

with tempfile.TemporaryDirectory(prefix='checkpoint-benchmark-') as tmp:
    source = Path(tmp) / 'sample.bin'
    with source.open('wb') as stream:
        block = os.urandom(1024 * 1024)
        for _ in range(64):
            stream.write(block)
    cache = RenderCheckpointCache(FFmpegRunner())
    sources = [source] * 8
    for name, method in [('before', lambda: [cache.identity(item) for item in sources]),
                         ('after', lambda: cache.identities_for_batch(sources))]:
        samples, cpu = [], []
        for _ in range(5):
            started, cpu_start = time.perf_counter(), time.process_time()
            result = method()
            samples.append(time.perf_counter() - started)
            cpu.append(time.process_time() - cpu_start)
            assert all(item == result[0] for item in result)
        print(json.dumps({'case': name, 'file_bytes': source.stat().st_size,
                          'references': len(sources), 'runs': len(samples),
                          'wall_median_s': statistics.median(samples),
                          'cpu_median_s': statistics.median(cpu),
                          'process_peak_rss_platform_units': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
