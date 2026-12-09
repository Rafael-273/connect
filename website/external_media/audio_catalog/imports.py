"""Resolve authorised provider originals and insert them as existing music clips."""
import hashlib
import json
import math
import re
from contextlib import contextmanager
from urllib.parse import urlsplit

from django.conf import settings
from django.core.files import File
from django.db import connection, transaction
from django.utils import timezone

from website.models.external_media import BackgroundMusicTrack, ExternalMediaProject, StockImport, StockMedia
from ..ffmpeg_runner import FFmpegRunner
from ..preview import TimelineRevisionService
from ..services import MusicService
from ..stock.imports import EDITABLE, download, progress
from ..stock.providers import StockError, safe_url
from ..workspace import JobWorkspace
from .oauth import access_token
from .search import configured

LIMIT = 100 * 1024 * 1024
AUDIO_DEMUXERS = 'aac,aiff,flac,matroska,webm,mov,mp4,m4a,mp3,ogg,wav,w64,opus,au'
WIKIMEDIA = {'upload.wikimedia.org'}
FREESOUND = {'freesound.org', 'cdn.freesound.org'}
JAMENDO = {'api.jamendo.com', 'storage.jamendo.com', 'prod-1.storage.jamendo.com',
           'prod-2.storage.jamendo.com', 'mp3d.jamendo.com', 'mp3l.jamendo.com'}


def canonical(item):
    parts = urlsplit(item.source)
    if item.provider == 'openverse' and parts.hostname in {'freesound.org', 'www.freesound.org'}:
        match = re.search(r'/sounds/(\d+)/?$', parts.path)
        if match:
            return 'freesound', match[1]
    if item.provider == 'openverse' and parts.hostname in {'jamendo.com', 'www.jamendo.com'}:
        match = re.search(r'/track/(\d+)(?:/|$)', parts.path)
        if match:
            return 'jamendo', match[1]
    return item.provider, item.identifier


def delivery(item):
    if item.provider == 'jamendo' and item.download_allowed and safe_url(item.original_url, JAMENDO):
        return item.original_url, JAMENDO, None
    if item.provider == 'freesound':
        url = f'https://freesound.org/apiv2/sounds/{int(item.identifier)}/download/'
        return url, FREESOUND, ('freesound.org', 'Bearer ' + access_token())
    if item.provider == 'openverse' and item.indexed_source in {'wikimedia', 'wikimedia_audio'} and safe_url(item.original_url, WIKIMEDIA):
        return item.original_url, WIKIMEDIA, None
    raise StockError('O original está indisponível para importação. Consulte a página da faixa.')


def supports_import(item, freesound_authorized):
    try:
        validate_license(item)
    except StockError:
        return False
    provider, _ = canonical(item)
    if provider == 'jamendo':
        return bool(configured().get(provider) and (item.provider != provider or item.download_allowed))
    if provider == 'freesound':
        return bool(configured().get(provider) and freesound_authorized)
    return item.indexed_source in {'wikimedia', 'wikimedia_audio'} and bool(safe_url(item.original_url, WIKIMEDIA))


def validate_license(item):
    license_id = item.license.casefold()
    path = urlsplit(item.license_url).path.lower()
    if not item.license_url:
        raise StockError('A licença desta faixa não foi informada.')
    if 'nd' in license_id.split('-') or re.search(r'/licenses/[^/]*-nd/', path):
        raise StockError('A licença desta faixa não permite sincronização com vídeo.')


@contextmanager
def asset_lock(provider, identifier):
    if connection.vendor != 'postgresql':
        yield
        return
    key = int.from_bytes(hashlib.sha256(f'audio:{provider}:{identifier}'.encode()).digest()[:8], 'big', signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [key])
        if not cursor.fetchone()[0]:
            raise StockError('Esta faixa já está sendo baixada. Tente novamente em instantes.')
        try:
            yield
        finally:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [key])


def prepare_audio(source, workspace):
    runner = FFmpegRunner()
    info = json.loads(runner.run([settings.FFPROBE_BINARY, '-v', 'error', '-protocol_whitelist', 'file',
                                 '-format_whitelist', AUDIO_DEMUXERS, '-show_streams', '-show_format', '-of', 'json', str(source)], timeout=30))
    streams = info.get('streams', [])
    duration = float(info.get('format', {}).get('duration') or 0)
    if not math.isfinite(duration) or not 0 < duration <= 3600 or not any(s.get('codec_type') == 'audio' for s in streams):
        raise StockError('O fornecedor entregou um áudio inválido ou com mais de uma hora.')
    formats = info['format'].get('format_name', '').split(',')
    preserved = next((ext for ext in ('mp3', 'wav', 'flac', 'ogg') if ext in formats), '')
    if preserved and len(streams) == 1:
        return source, preserved, round(duration * 1000)
    output = workspace.file('output', 'audio.flac')
    runner.run([settings.FFMPEG_BINARY, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file',
                '-format_whitelist', AUDIO_DEMUXERS, '-i', str(source), '-map', '0:a:0', '-c:a', 'flac', '-fs', str(LIMIT + 1), str(output)], timeout=120)
    return output, 'flac', round(duration * 1000)


def get_asset(job, item):
    asset = StockMedia.objects.filter(provider=item.provider, external_id=item.identifier, kind='audio').first()
    track = BackgroundMusicTrack.objects.filter(pk=(asset.metadata.get('track_id') if asset else None)).exclude(audio_file='').first()
    if track and track.audio_file.storage.exists(track.audio_file.name):
        return asset, track
    url, hosts, auth = delivery(item)
    with JobWorkspace(job.pk, 'catalog-audio', estimated_bytes=LIMIT * 2) as workspace:
        source = workspace.file('source', 'original')
        progress(job, 'download', 0)
        download(url, hosts, 'audio', source, LIMIT, authorization=auth,
                 allow_mislabeled_flac=item.provider == 'jamendo')
        progress(job, 'processing', 0)
        output, extension, duration = prepare_audio(source, workspace)
        if not 0 < output.stat().st_size <= LIMIT:
            raise StockError('O áudio ultrapassa o limite de tamanho.')
        progress(job, 'saving', 0)
        file_name = ''
        try:
            with transaction.atomic():
                track = BackgroundMusicTrack.objects.create(name=item.title[:200] or 'Áudio externo',
                    category=BackgroundMusicTrack.Category.OTHER)
                with output.open('rb') as handle:
                    track.audio_file.save('audio.' + extension, File(handle), save=True)
                file_name = track.audio_file.name
                asset, _ = StockMedia.objects.update_or_create(provider=item.provider, external_id=item.identifier,
                    kind='audio', defaults={'storage_name': file_name, 'duration_ms': duration, 'size': output.stat().st_size,
                        'metadata': {'track_id': track.pk, 'title': item.title, 'author': item.author,
                                     'license': item.license, 'license_url': item.license_url,
                                     'attribution': item.attribution, 'source': item.source,
                                     'format': extension, 'imported_by': job.member_id}})
        except Exception:
            if file_name:
                track.audio_file.storage.delete(file_name)
            raise
    return asset, track


@transaction.atomic
def insert(job, asset, track):
    project = ExternalMediaProject.objects.select_for_update().get(pk=job.project_id)
    current_job = StockImport.objects.select_for_update().get(pk=job.pk)
    if current_job.status != StockImport.State.RUNNING or current_job.attempt != job.attempt:
        return
    if project.status not in EDITABLE:
        raise StockError('O projeto não está disponível para edição.')
    revision = project.current_timeline_revision or TimelineRevisionService.ensure_initial(project, job.member)
    timeline = revision.timeline
    duration = int(timeline.get('sequence', {}).get('duration_ms') or 0)
    if duration <= 0:
        raise StockError('Adicione um vídeo à timeline antes de inserir áudio.')
    tracks = timeline.get('music_tracks')
    if tracks is None:
        tracks = []
        for legacy in MusicService.selected_tracks(project.editor_settings, timeline, project.configuration):
            track_id = legacy['id']
            if track_id is None:
                template, _ = BackgroundMusicTrack.objects.get_or_create(audio_file=legacy['file'].name,
                    defaults={'name': 'Trilha do modelo', 'category': BackgroundMusicTrack.Category.OTHER})
                track_id = template.pk
            tracks.append({'track_id': track_id, 'transition': 'NONE', 'start_ms': 0, 'end_ms': duration})
    start = min(job.position_ms, duration - 1)
    clip_id = str(job.request_id)
    if not any(row.get('clip_id') == clip_id for row in tracks):
        revision = TimelineRevisionService.update_music_tracks(project, job.member, [*tracks, {
            'clip_id': clip_id, 'track_id': track.pk, 'start_ms': start,
            'end_ms': min(duration, start + max(1, asset.duration_ms)), 'source_in_ms': 0,
            'transition': 'NONE', 'volume': 1,
        }])
    StockImport.objects.filter(pk=job.pk).update(media=asset, revision=revision, status=StockImport.State.READY,
        stage='ready', updated_at=timezone.now())


def import_audio(job):
    providers = configured()
    adapter = providers.get(job.provider)
    if not adapter:
        raise StockError('O fornecedor está indisponível.')
    item = adapter.details(job.external_id)
    if not item or item.identifier != job.external_id:
        raise StockError('Áudio indisponível.')
    provider, identifier = canonical(item)
    if provider != item.provider:
        adapter = providers.get(provider)
        if not adapter:
            names = {'freesound': 'Freesound', 'jamendo': 'Jamendo'}
            raise StockError(
                f'O áudio é do {names.get(provider, provider)}, mas esse fornecedor não está configurado '
                'no processamento. Verifique as credenciais no Render Workflow.'
            )
        item = adapter.details(identifier)
        if not item or item.identifier != identifier:
            raise StockError('O áudio não foi encontrado no fornecedor original.')
    validate_license(item)
    with asset_lock(provider, identifier):
        asset, track = get_asset(job, item)
    progress(job, 'inserting', 0)
    insert(job, asset, track)
