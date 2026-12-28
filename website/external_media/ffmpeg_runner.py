from __future__ import annotations

import logging
import os
import signal
import re
import subprocess
import time
from tempfile import TemporaryFile
from threading import Event, Thread
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

from .exceptions import ExternalMediaError
from .media_input import RemoteMediaSource

logger = logging.getLogger(__name__)


class FFmpegRunner:
    def write_frames(self, command, frames):
        """Stream generated raw video to FFmpeg with the workflow's cancel and timeout rules."""
        deadline = time.monotonic() + settings.EXTERNAL_MEDIA_FFMPEG_TIMEOUT
        cancel_event = getattr(self, 'cancel_event', None)
        if cancel_event is not None and cancel_event.is_set():
            raise ExternalMediaError('Processamento interrompido: reserva do proxy indisponível.')
        done = Event()
        with TemporaryFile() as stderr:
            try:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr)
            except FileNotFoundError as exc:
                raise ExternalMediaError('FFmpeg não está instalado no worker.') from exc

            def watch():
                while not done.wait(.25):
                    if time.monotonic() >= deadline or cancel_event is not None and cancel_event.is_set():
                        process.kill()
                        return

            watcher = Thread(target=watch, daemon=True)
            watcher.start()
            try:
                try:
                    with process.stdin:
                        for frame in frames:
                            process.stdin.write(frame)
                except BrokenPipeError:
                    pass
                if process.wait():
                    if cancel_event is not None and cancel_event.is_set():
                        raise ExternalMediaError('Processamento interrompido: reserva do proxy indisponível.')
                    if time.monotonic() >= deadline:
                        raise ExternalMediaError('Tempo limite ao gerar a camada transparente de texto.')
                    stderr.seek(0)
                    details = self._failure_detail(stderr.read().decode(errors='replace'))
                    raise ExternalMediaError(f'Falha ao gerar a camada transparente de texto. {details}')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                done.set()
                watcher.join()

    @staticmethod
    def filter_graph_args(filters, script_path):
        graph = ';'.join(filters)
        # Keep large graphs below the process argument size limit.
        if len(graph.encode()) > 60_000:
            script_path.write_text(graph, encoding='utf-8')
            return ['-filter_complex_script', str(script_path)]
        return ['-filter_complex', graph]

    @staticmethod
    def input_arg(value):
        """Keep remote-input metadata while preserving legacy local command strings."""
        return value if isinstance(value, RemoteMediaSource) else str(value)

    @staticmethod
    def _conditional_input_args(command):
        result = []
        is_probe = 'ffprobe' in Path(str(command[0])).name.lower()
        for index, arg in enumerate(command):
            if isinstance(arg, RemoteMediaSource) and arg.if_match:
                header = ['-headers', f'If-Match: {arg.if_match}\r\n']
                if result and result[-1] == '-i':
                    result[-1:-1] = header
                elif is_probe and index == len(command) - 1:
                    result.extend(header)
                else:
                    raise ExternalMediaError('Não foi possível aplicar a condição de leitura do vídeo no S3.')
            result.append(arg)
        return result

    def run(self, command: list[str], *, timeout: int | None = None) -> str:
        return self.run_capture(command, timeout=timeout).stdout

    def run_capture(self, command: list[str], *, timeout: int | None = None) -> subprocess.CompletedProcess:
        """Runs ffmpeg/ffprobe and returns the full completed process (stdout + stderr).

        Analysis-only filters (loudnorm, volumedetect, ebur128, ...) print their
        measurements to stderr even on success, so callers that need those values
        should use this instead of `run`.

        ``timeout`` overrides the default ``EXTERNAL_MEDIA_FFMPEG_TIMEOUT``
        (which matches the Render Workflow's own 6-hour ceiling and is meant
        for the heavy transcode/extraction steps). Compositing passes that
        loop an input indefinitely (``-stream_loop -1``) should pass a much
        tighter timeout so a malformed source fails fast with a clear error
        instead of silently consuming the whole task budget.
        """
        command = self._conditional_input_args(command)
        started = time.perf_counter()
        remote_inputs = [
            item for item in command
            if isinstance(item, RemoteMediaSource) or self._is_signed_remote_url(item)
        ]
        from website.processing_costs.instrumentation import measure
        try:
            with measure('ffprobe_subprocess' if 'ffprobe' in Path(str(command[0])).name.lower() else 'ffmpeg_subprocess', scope='subprocess_wall'):
                effective_timeout = timeout if timeout is not None else settings.EXTERNAL_MEDIA_FFMPEG_TIMEOUT
                cancel_event = getattr(self, 'cancel_event', None)
                if cancel_event is None:
                    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=effective_timeout)
                else:
                    result = self._run_cancellable(command, effective_timeout, cancel_event)
            self._log_io_metrics(command, remote_inputs, started)
            return result
        except FileNotFoundError as exc:
            raise ExternalMediaError('FFmpeg/FFprobe não está instalado no worker.') from exc
        except subprocess.TimeoutExpired:
            # TimeoutExpired includes the full command in its repr. Do not chain
            # it because the command may contain a short-lived signed URL.
            raise ExternalMediaError('O processamento de vídeo excedeu o tempo limite.') from None
        except subprocess.CalledProcessError as exc:
            stderr = self.redact_sensitive_urls(exc.stderr or '')
            logger.error('FFmpeg falhou (código %s): %s', exc.returncode, stderr[-4000:])
            if re.search(r'no space left on device|disk quota exceeded', stderr, re.IGNORECASE):
                raise ExternalMediaError(
                    'O armazenamento temporário do processamento ficou sem espaço. '
                    'Aumente o espaço disponível no worker antes de tentar novamente.'
                ) from None
            # CalledProcessError also embeds the command; keeping it as __cause__
            # would leak the presigned query in an outer exception traceback.
            detail = self._failure_detail(stderr)
            message = 'O FFmpeg não conseguiu processar este vídeo.'
            if detail:
                # The workflow surface only shows the exception text, while the
                # actual FFmpeg stderr used to remain exclusively in worker logs.
                # Return a compact, URL-redacted diagnostic so a bad filter or
                # unsupported codec can be fixed without guessing.
                message = f'{message} Detalhe do FFmpeg: {detail}'
            raise ExternalMediaError(message) from None

    @staticmethod
    def _run_cancellable(command, timeout, cancelled):
        if cancelled.is_set():
            raise ExternalMediaError('Processamento interrompido: reserva do proxy indisponível.')
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
        deadline = time.monotonic() + timeout
        try:
            while True:
                if cancelled.is_set():
                    logger.warning('shared_proxy_subprocess_cancelled reason=lease_lost_or_unverifiable')
                    raise ExternalMediaError('Processamento interrompido: reserva do proxy indisponível.')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()

    @staticmethod
    def _failure_detail(stderr):
        """Return the useful tail of FFmpeg stderr without URLs or control chars."""
        lines = [
            re.sub(
                r"(expression\s+)'[^']{200,}'",
                r"\1'[expressão omitida]'",
                re.sub(r'\s+', ' ', line).strip(),
            )
            for line in str(stderr or '').splitlines()
            if line.strip()
        ]
        # FFmpeg reports the actionable cause at the end (usually one or two
        # lines such as "No such filter" and "Invalid argument").  Do not put
        # an unbounded stderr payload into the workflow's user-facing error.
        return ' | '.join(lines[-4:])[:1000]

    @staticmethod
    def redact_sensitive_urls(value):
        """Remove signed query strings before subprocess diagnostics reach logs."""
        def redact(match):
            raw = match.group(0)
            parsed = urlsplit(raw)
            query = parsed.query.lower()
            if not any(token in query for token in ('x-amz-', 'signature=', 'awsaccesskeyid=')):
                return raw
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '[REDACTED]', ''))

        return re.sub(r'https?://[^\s\'\"]+', redact, str(value or ''))

    @staticmethod
    def _log_io_metrics(command, remote_inputs, started):
        elapsed = time.perf_counter() - started
        output_bytes = 0
        if command:
            candidate = Path(str(command[-1]))
            try:
                if candidate.is_file():
                    output_bytes = candidate.stat().st_size
            except OSError:
                pass
        logger.info(
            'ffmpeg_io input_mode=%s remote_inputs=%s source_size_hint_bytes=%s '
            'seek_arguments=%s local_output_size_bytes=%s '
            'subprocess_wall_seconds=%.3f',
            'S3_STREAM' if remote_inputs else 'LOCAL',
            len(remote_inputs),
            sum(getattr(item, 'size_bytes', 0) for item in remote_inputs),
            sum(1 for item in command if str(item) == '-ss') if remote_inputs else 0,
            output_bytes,
            elapsed,
        )

    @staticmethod
    def _is_signed_remote_url(value):
        raw = str(value)
        if not raw.startswith(('http://', 'https://')):
            return False
        query = urlsplit(raw).query.lower()
        return any(token in query for token in ('x-amz-', 'signature=', 'awsaccesskeyid='))

    @staticmethod
    def _workspace_usage():
        root = Path(settings.EXTERNAL_MEDIA_WORKSPACE_ROOT)
        if not root.exists():
            return 0
        try:
            return sum(item.stat().st_size for item in root.rglob('*') if item.is_file())
        except OSError:
            return 0
