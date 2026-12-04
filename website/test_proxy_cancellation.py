import os
import subprocess
import sys
import threading
import time
from unittest.mock import patch
from django.test import SimpleTestCase
from website.external_media.exceptions import ExternalMediaError
from website.external_media.ffmpeg_runner import FFmpegRunner
from website.external_media.source_proxies import SharedSourceProxyService


class ProxyCancellationTests(SimpleTestCase):
    def test_running_process_is_cancelled_promptly(self):
        cancelled = threading.Event()
        timer = threading.Timer(.2, cancelled.set)
        timer.start()
        start = time.monotonic()
        try:
            with self.assertRaisesMessage(ExternalMediaError, 'reserva do proxy'):
                FFmpegRunner._run_cancellable([sys.executable, '-c', 'import time; time.sleep(20)'], 30, cancelled)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic()-start, 4)

    def test_child_process_is_terminated_with_parent(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            marker = str(Path(directory) / 'child-finished')
            child = "import time,pathlib;time.sleep(1.5);pathlib.Path(%r).write_text('alive')" % marker
            parent = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',%r]);time.sleep(20)" % child
            cancelled = threading.Event()
            timer = threading.Timer(.25, cancelled.set); timer.start()
            try:
                with self.assertRaises(ExternalMediaError):
                    FFmpegRunner._run_cancellable([sys.executable, '-c', parent], 30, cancelled)
                time.sleep(1.6)
                self.assertFalse(Path(marker).exists())
            finally:
                timer.cancel()

    def test_cancelled_process_never_starts(self):
        cancelled = threading.Event(); cancelled.set()
        with patch('website.external_media.ffmpeg_runner.subprocess.Popen') as spawn:
            with self.assertRaises(ExternalMediaError):
                FFmpegRunner._run_cancellable([sys.executable, '-c', 'pass'], 5, cancelled)
        spawn.assert_not_called()

    def test_transient_heartbeat_failure_recovers(self):
        values = [OSError('database unavailable'), 1]
        called = threading.Event()
        class Query:
            def filter(self, **kwargs): return self
            def update(self, **kwargs):
                value = values.pop(0)
                if isinstance(value, Exception): raise value
                called.set(); return value
        with patch.object(SharedSourceProxyService, 'HEARTBEAT_SECONDS', .01), \
             patch.object(SharedSourceProxyService, 'LEASE_SECONDS', 20), \
             patch('website.external_media.source_proxies.SharedSourceProxy.objects', Query()), \
             patch('website.external_media.source_proxies.close_old_connections'):
            with SharedSourceProxyService._heartbeat(1, 'token') as lost:
                self.assertTrue(called.wait(1))
                self.assertFalse(lost.is_set())

    def test_lost_ownership_signals_cancellation(self):
        class Query:
            def filter(self, **kwargs): return self
            def update(self, **kwargs): return 0
        with patch.object(SharedSourceProxyService, 'HEARTBEAT_SECONDS', .01), \
             patch('website.external_media.source_proxies.SharedSourceProxy.objects', Query()), \
             patch('website.external_media.source_proxies.close_old_connections'):
            with SharedSourceProxyService._heartbeat(1, 'token') as lost:
                self.assertTrue(lost.wait(1))

    def test_real_ffmpeg_is_interrupted(self):
        import shutil
        if not shutil.which('ffmpeg'):
            self.skipTest('FFmpeg indisponível')
        event = threading.Event()
        runner = FFmpegRunner(); runner.cancel_event = event
        timer = threading.Timer(.5, event.set); timer.start()
        started = time.monotonic()
        try:
            with self.assertRaisesMessage(ExternalMediaError, 'reserva do proxy'):
                runner.run(['ffmpeg', '-v', 'error', '-re', '-f', 'lavfi', '-i',
                            'testsrc2=size=160x90:rate=30:duration=20', '-f', 'null', '-'], timeout=30)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic()-started, 4)

    def test_hung_database_cannot_extend_unverified_execution(self):
        entered = threading.Event(); release = threading.Event()
        class Query:
            def filter(self, **kwargs): return self
            def update(self, **kwargs):
                entered.set(); release.wait(2); return 1
        with patch.object(SharedSourceProxyService, 'HEARTBEAT_SECONDS', .01), \
             patch.object(SharedSourceProxyService, 'LEASE_SECONDS', 10.2), \
             patch('website.external_media.source_proxies.SharedSourceProxy.objects', Query()), \
             patch('website.external_media.source_proxies.close_old_connections'):
            try:
                with SharedSourceProxyService._heartbeat(1, 'token') as lost:
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(lost.wait(1))
            finally:
                release.set()
