"""Background import of a single explicitly authorised YouTube audio track."""
import ipaddress
import importlib.util
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.utils import timezone

from website.models.external_media import BackgroundMusicTrack, YouTubeAudioImport
from .stock.imports import PinnedHTTPSConnection, public_address
from .workspace import JobWorkspace
from .youtube_metadata import InvalidYouTubeMedia, validate_metadata

logger = logging.getLogger(__name__)


def _extractor_diagnostic(stderr):
    """Keep extractor errors useful without logging signed URLs or terminal controls."""
    text = stderr.decode('utf-8', errors='replace') if isinstance(stderr, bytes) else (stderr or '')
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    text = re.sub(r'https?://\S+', '[URL removida]', text, flags=re.IGNORECASE)
    text = ''.join(char if char.isprintable() else ' ' for char in text)
    return text[:2000] or 'sem detalhes no stderr'


def max_bytes():
    return settings.YOUTUBE_AUDIO_MAX_MB * 1024 * 1024


def extract(video_id):
    if importlib.util.find_spec('yt_dlp') is None or shutil.which('node') is None:
        raise RuntimeError('As dependências do importador não estão instaladas no worker.')
    url = 'https://www.youtube.com/watch?v=' + video_id
    command = [sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-playlist', '--skip-download',
               '--dump-single-json', '--no-warnings', '--socket-timeout', '15', '--no-cache-dir', '--js-runtimes', 'node', url]
    try:
        result = subprocess.run(command, capture_output=True, timeout=90, check=True)
    except subprocess.CalledProcessError as error:
        logger.error('youtube_metadata_extractor_failed exit_code=%s diagnostic=%s',
                     error.returncode, _extractor_diagnostic(error.stderr))
        raise
    if len(result.stdout) > 5 * 1024 * 1024:
        raise ValueError('Metadados excessivos')
    info = json.loads(result.stdout)
    return validate_metadata(info, video_id, settings.YOUTUBE_AUDIO_MAX_SECONDS), info


def download_audio(url, destination):
    """Allow only Google video CDN redirects and pin each public resolved IP."""
    deadline = time.monotonic() + 300
    for _ in range(4):
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not host.endswith('.googlevideo.com') or not host[:-len('.googlevideo.com')]):
            raise ValueError('Endereço de áudio inválido')
        address = public_address(host)
        if not ipaddress.ip_address(address).is_global:
            raise ValueError('Endereço de áudio inválido')
        connection = PinnedHTTPSConnection(host, address)
        try:
            target = parsed.path or '/'
            if parsed.query:
                target += '?' + parsed.query
            connection.request('GET', target, headers={'Accept-Encoding': 'identity'})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader('Location') or '')
                continue
            if response.status != 200:
                raise ValueError('Áudio indisponível')
            size = response.getheader('Content-Length')
            if size and (not size.isdecimal() or int(size) > max_bytes()):
                raise ValueError('Áudio muito grande')
            count = 0
            with open(destination, 'wb') as output:
                while chunk := response.read1(262144):
                    count += len(chunk)
                    if count > max_bytes() or time.monotonic() > deadline:
                        raise ValueError('Limite de download excedido')
                    output.write(chunk)
            if not count or size and count != int(size):
                raise ValueError('Áudio incompleto')
            return count
        finally:
            connection.close()
    raise ValueError('Redirecionamentos excessivos')


def run(job_id, phase):
    expected = 'queued_info' if phase == 'info' else 'queued_import'
    running = 'consulting' if phase == 'info' else 'downloading'
    if not YouTubeAudioImport.objects.filter(pk=job_id, status=expected).update(status=running, updated_at=timezone.now()):
        return
    job = YouTubeAudioImport.objects.get(pk=job_id)
    try:
        metadata, info = extract(job.video_id)
        if phase == 'info':
            job.metadata, job.status = metadata, 'awaiting_confirmation'
            job.save(update_fields=['metadata', 'status', 'updated_at'])
            return
        existing = YouTubeAudioImport.objects.filter(video_id=job.video_id, status='ready', track__isnull=False).exclude(pk=job.pk).select_related('track').first()
        if existing and existing.track.audio_file:
            job.track, job.metadata, job.status = existing.track, metadata, 'ready'
            job.save(update_fields=['track', 'metadata', 'status', 'updated_at'])
            return
        formats = [f for f in info.get('formats', []) if f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none') and f.get('protocol') == 'https' and f.get('url')]
        if not formats:
            raise ValueError('Áudio indisponível')
        formats.sort(key=lambda f: float(f.get('abr') or 0), reverse=True)
        with JobWorkspace(job.pk, 'youtube-audio', estimated_bytes=max_bytes() * 2) as workspace:
            source = workspace.file('source', 'audio.input')
            size = download_audio(formats[0]['url'], source)
            YouTubeAudioImport.objects.filter(pk=job.pk).update(status='processing', updated_at=timezone.now())
            output = workspace.file('output', 'audio.mp3')
            subprocess.run([settings.FFMPEG_BINARY, '-nostdin', '-v', 'error', '-i', str(source), '-vn', '-map', '0:a:0', '-codec:a', 'libmp3lame', '-q:a', '3', '-y', str(output)], timeout=300, check=True, capture_output=True)
            if not output.exists() or not 0 < output.stat().st_size <= max_bytes():
                raise ValueError('Áudio processado inválido')
            YouTubeAudioImport.objects.filter(pk=job.pk).update(status='saving', updated_at=timezone.now())
            track = BackgroundMusicTrack.objects.create(name=metadata['title'], category=BackgroundMusicTrack.Category.OTHER)
            try:
                with output.open('rb') as handle:
                    track.audio_file.save('youtube.mp3', File(handle), save=True)
                metadata.update({'source': 'youtube', 'source_url': 'https://www.youtube.com/watch?v=' + job.video_id,
                                 'format': 'mp3', 'size': output.stat().st_size, 'original_size': size})
                job.track, job.metadata, job.status = track, metadata, 'ready'
                job.save(update_fields=['track', 'metadata', 'status', 'updated_at'])
            except Exception:
                if track.audio_file:
                    track.audio_file.delete(save=False)
                track.delete()
                raise
    except Exception as error:
        logger.exception('youtube_audio_import_failed job=%s phase=%s', job_id, phase)
        if isinstance(error, InvalidYouTubeMedia):
            message = str(error)
        elif (isinstance(error, subprocess.CalledProcessError) and phase in ('info', 'import')
              and 'sign in to confirm' in _extractor_diagnostic(error.stderr).lower()
              and 'bot' in _extractor_diagnostic(error.stderr).lower()):
            message = 'O YouTube exigiu uma verificação de acesso para este servidor. Tente novamente mais tarde.'
        elif isinstance(error, RuntimeError) and str(error) == 'As dependências do importador não estão instaladas no worker.':
            message = 'O importador está indisponível. Atualize a imagem do worker e tente novamente.'
        elif isinstance(error, subprocess.TimeoutExpired):
            message = 'O processamento demorou mais do que o permitido. Tente novamente.'
        else:
            message = 'Não foi possível importar este áudio. Verifique a disponibilidade e tente novamente.'
        YouTubeAudioImport.objects.filter(pk=job_id).update(status='error', error=message, updated_at=timezone.now())
