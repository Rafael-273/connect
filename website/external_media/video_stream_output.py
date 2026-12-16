"""Pipe MP4 output to private S3 with bounded multipart buffers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import logging
import subprocess
from tempfile import TemporaryFile
from threading import Event, Timer

from django.conf import settings

from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .s3_upload import S3MultipartUploadWriter

logger = logging.getLogger(__name__)
FRAGMENTED_MP4 = '+delay_moov+default_base_moof+frag_keyframe'


@contextmanager
def media_process(command, *, stdin=None, stdout=None):
    with TemporaryFile() as stderr:
        expired = Event()
        try:
            process = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr)
        except OSError as exc:
            raise ExternalMediaError('Não foi possível iniciar o FFmpeg.') from exc

        def expire():
            if process.poll() is None:
                expired.set()
                process.kill()

        timer = Timer(settings.EXTERNAL_MEDIA_FFMPEG_TIMEOUT, expire)
        timer.daemon = True
        timer.start()
        try:
            yield process
            process.wait()
            if expired.is_set():
                raise ExternalMediaError('O processamento de vídeo excedeu o tempo limite.')
            if process.returncode:
                stderr.seek(max(0, stderr.tell() - 4096))
                details = FFmpegRunner.redact_sensitive_urls(stderr.read().decode(errors='replace'))
                logger.error('video_stream_ffmpeg_failed code=%s detail=%s', process.returncode, details)
                raise ExternalMediaError(f'O FFmpeg não conseguiu processar o vídeo. {FFmpegRunner._failure_detail(details)}')
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()
            process.wait()
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    pipe.close()


def _upload_parts(process, upload):
    try:
        for chunk in iter(lambda: process.stdout.read(1024 * 1024), b''):
            upload.write(chunk)
    except BaseException:
        if process.poll() is None:
            process.kill()
        raise


def encode_mp4(command, *, storage=None, name=None, frames=None, finish_encoding=None, finish_upload=None):
    """Run an existing MP4 command, optionally feeding frames and streaming the output."""
    command = [command[0], '-nostdin', '-loglevel', 'error', *command[1:]]
    upload = None
    try:
        if storage is not None:
            upload = S3MultipartUploadWriter(storage, name, content_type='video/mp4')
            # Scope the streaming muxer options to this output only.
            command = [
                *command[:-1], '-movflags', FRAGMENTED_MP4, '-use_editlist', '1',
                '-avoid_negative_ts', 'disabled', '-frag_duration', '2000000',
                '-f', 'mp4', 'pipe:1',
            ]
        with ThreadPoolExecutor(max_workers=1) as executor:
            with media_process(
                command, stdin=subprocess.PIPE if frames is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE if upload else subprocess.DEVNULL,
            ) as process:
                future = executor.submit(_upload_parts, process, upload) if upload else None
                input_closed_early = False
                if frames is not None:
                    try:
                        with process.stdin:
                            for frame in frames:
                                process.stdin.write(frame)
                    except BrokenPipeError:
                        # Prefer the upload or FFmpeg diagnostic if present.
                        input_closed_early = True
                if finish_encoding:
                    finish_encoding()
                if future:
                    future.result()
            if input_closed_early:
                raise ExternalMediaError('O FFmpeg encerrou antes de receber todos os quadros.')
        if upload:
            if finish_upload:
                finish_upload()
            upload.complete()
            return upload.tell()
        return None
    except ExternalMediaError:
        raise
    except Exception as exc:
        logger.exception('video_stream_output_failed')
        raise ExternalMediaError('Não foi possível gravar ou enviar o vídeo ao armazenamento.') from exc
    finally:
        if upload:
            upload.abort()
