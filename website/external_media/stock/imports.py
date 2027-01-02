"""Download a vetted result and hand it to the existing editor services."""
import hashlib
import http.client
import ipaddress
import json
import logging
import shutil
import socket
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.core.files import File
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.text import slugify
from PIL import Image

from ...models.external_media import ExternalMediaProject, ProjectBlockMedia, ProjectBrollAsset, StockImport, StockMedia, get_external_media_storage
from ...models.ministry_membership import MinistryMembership
from ..exceptions import ExternalMediaError
from ..ffmpeg_runner import FFmpegRunner
from ..preview import TimelineRevisionService
from ..workspace import JobWorkspace
from .providers import PROVIDERS, InvalidCredentials, ProviderNotConfigured, StockError, safe_url
from .search import Moderation, resolve

logger = logging.getLogger(__name__)
MAX_VIDEO = 200 * 1024 * 1024
MAX_IMAGE = 24 * 1024 * 1024
MAX_PIXELS = 40_000_000
STOCK_PREFIX = 'external_media/shared-stock/'
EDITABLE = {ExternalMediaProject.Status.AWAITING_REVIEW, ExternalMediaProject.Status.FINISHED}


def public_address(hostname):
    records = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise StockError('Endereço de mídia indisponível.')
    return str(next((address for address in addresses if address.version == 4), addresses[0]))


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to the validated IP while verifying TLS against the CDN hostname."""

    def __init__(self, hostname, address):
        super().__init__(hostname, timeout=12)
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def download(url, allowed_hosts, kind, destination, limit, *, authorization=None, allow_mislabeled_flac=False):
    visited = set()
    deadline = time.monotonic() + 150
    try:
        for _ in range(4):
            if not safe_url(url, allowed_hosts) or url in visited:
                raise StockError('Redirecionamento de mídia inválido.')
            visited.add(url)
            parsed = urlsplit(url)
            connection = PinnedHTTPSConnection(parsed.hostname, public_address(parsed.hostname))
            try:
                request_target = parsed.path or '/'
                if parsed.query:
                    request_target += '?' + parsed.query
                headers = {'Accept-Encoding': 'identity', 'User-Agent': 'Filadelfia-Editor/1.0'}
                if authorization and parsed.hostname == authorization[0]:
                    headers['Authorization'] = authorization[1]
                connection.request('GET', request_target, headers=headers)
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.getheader('Location') or '')
                    continue
                if response.status != 200:
                    raise StockError('O fornecedor não entregou o arquivo.')
                content_type = response.getheader('Content-Type') or ''
                media_types = [part.split(';', 1)[0].strip().lower() for part in content_type.split(',')]
                mime = media_types[0] if media_types and all(part == media_types[0] for part in media_types) else ''
                accepted = ('video/mp4', 'application/octet-stream') if kind == 'video' else (
                    'image/jpeg', 'image/png', 'image/webp', 'application/octet-stream',
                )
                if kind == 'audio':
                    accepted = (mime,) if mime.startswith('audio/') else ('application/octet-stream', 'application/ogg', 'application/x-flac', 'video/mp4')
                mislabeled_flac = kind == 'audio' and allow_mislabeled_flac and mime == 'text/html'
                generic_audio = kind == 'audio' and mime in {
                    'application/force-download', 'application/download', 'application/x-download',
                    'application/binary', 'binary/octet-stream',
                }
                if (mime not in accepted and not mislabeled_flac and not generic_audio) or (response.getheader('Content-Encoding') or 'identity').lower() != 'identity':
                    logger.warning('stock_download_rejected_type host=%s type=%s encoding=%s', parsed.hostname, content_type[:160], response.getheader('Content-Encoding') or 'identity')
                    raise StockError('O fornecedor entregou um formato de mídia incompatível.')
                length = response.getheader('Content-Length')
                if length and (not length.isdecimal() or int(length) > limit):
                    raise StockError('A mídia ultrapassa o limite de tamanho.')
                # Jamendo's download CDN can return FLAC with an HTML Content-Type.
                # Accept those responses only when the bytes identify a FLAC file.
                prefix = response.read(16) if generic_audio else response.read(4) if mislabeled_flac else b''
                if mislabeled_flac and prefix != b'fLaC':
                    raise StockError('O fornecedor não entregou o arquivo de áudio original. Tente outra faixa.')
                if generic_audio and not (
                    prefix.startswith((b'RIFF', b'RF64', b'fLaC', b'OggS', b'ID3', b'FORM', b'\x1aE\xdf\xa3', b'.snd'))
                    or prefix[4:8] == b'ftyp'
                    or len(prefix) >= 2 and prefix[0] == 0xff and prefix[1] & 0xe0 == 0xe0
                ):
                    logger.warning('stock_download_rejected_signature host=%s type=%s', parsed.hostname, mime)
                    raise StockError('O fornecedor não entregou um arquivo de áudio reconhecido.')
                total = len(prefix)
                with destination.open('wb') as handle:
                    handle.write(prefix)
                    while chunk := response.read1(256 * 1024):
                        total += len(chunk)
                        if total > limit or time.monotonic() > deadline:
                            raise StockError('O arquivo excedeu o limite de tamanho ou tempo de download.')
                        handle.write(chunk)
                if not total or length and total != int(length):
                    raise StockError('O arquivo recebido está incompleto.')
                return total
            finally:
                connection.close()
    except (OSError, http.client.HTTPException, UnicodeError):
        raise StockError('Não foi possível baixar a mídia do fornecedor.') from None
    raise StockError('O fornecedor redirecionou a mídia muitas vezes.')


@dataclass(frozen=True)
class MediaInfo:
    extension: str
    width: int
    height: int
    duration_ms: int = 0


def inspect_media(path, kind):
    if kind == 'image':
        try:
            with Image.open(path, formats=['JPEG', 'PNG', 'WEBP']) as image:
                if image.width * image.height > MAX_PIXELS or getattr(image, 'is_animated', False):
                    raise StockError('A imagem é muito grande ou é animada.')
                result = MediaInfo({'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}[image.format], *image.size)
                image.verify()
            with Image.open(path) as image:
                image.load()
        except (OSError, SyntaxError, Image.DecompressionBombError):
            raise StockError('A imagem recebida é inválida.') from None
        return result
    with path.open('rb') as handle:
        signature = handle.read(12)
    if signature[4:8] != b'ftyp':
        raise StockError('O arquivo recebido não é um vídeo MP4.')
    try:
        data = json.loads(FFmpegRunner().run([
            settings.FFPROBE_BINARY, '-v', 'error', '-protocol_whitelist', 'file,pipe', '-f', 'mov',
            '-show_entries', 'format=duration:stream=codec_type,width,height:stream_disposition=attached_pic',
            '-of', 'json', str(path),
        ], timeout=20))
        video = next(stream for stream in data['streams'] if stream['codec_type'] == 'video'
                     and not stream.get('disposition', {}).get('attached_pic'))
        width, height = int(video['width']), int(video['height'])
        duration = round(float(data['format']['duration']) * 1000)
        if not (1 <= width <= 7680 and 1 <= height <= 7680 and width * height <= MAX_PIXELS and 33 <= duration <= 3_600_000):
            raise ValueError
        return MediaInfo('.mp4', width, height, duration)
    except (ExternalMediaError, ValueError, KeyError, StopIteration, OverflowError):
        raise StockError('O vídeo recebido é inválido ou incompatível.') from None


def choose_variants(item, limit):
    variants = {variant.url: variant for variant in item.variants if variant.url and variant.size <= limit}
    if item.kind == 'image':
        return list(variants.values())

    def quality(variant):
        edge = max(variant.width, variant.height)
        if not edge or edge <= 1920:
            return 0, -(variant.width * variant.height), variant.size
        return 1, edge, variant.size

    return sorted(variants.values(), key=quality)


def storage_key(item):
    digest = hashlib.sha256(f'{item.provider}/{item.kind}/{item.identifier}'.encode()).hexdigest()
    return f'{STOCK_PREFIX}{item.provider}/{digest}'


def save_file(storage, key, path):
    if storage.exists(key):
        return key
    with path.open('rb') as handle:
        return storage.save(key, File(handle))


def materialize(adapter, item, workspace, target):
    storage = get_external_media_storage()
    asset, _ = StockMedia.objects.get_or_create(provider=item.provider, external_id=item.identifier, kind=item.kind)
    original = workspace.file('source', 'original')
    if not asset.storage_name or not storage.exists(asset.storage_name):
        limit = MAX_VIDEO if item.kind == 'video' else MAX_IMAGE
        variants = choose_variants(item, limit)
        error = StockError('O fornecedor não oferece uma versão disponível para importação.')
        for variant in variants[:3]:
            try:
                size = download(variant.url, adapter.media_hosts, item.kind, original, limit)
                info = inspect_media(original, item.kind)
            except StockError as exc:
                error = exc
            else:
                break
        else:
            raise error
        with transaction.atomic():
            asset = StockMedia.objects.select_for_update().get(pk=asset.pk)
            if not asset.storage_name or not storage.exists(asset.storage_name):
                asset.storage_name = save_file(storage, storage_key(item) + info.extension, original)
                asset.width, asset.height, asset.duration_ms, asset.size = info.width, info.height, info.duration_ms, size
                asset.metadata = {'author': item.author[:255], 'title': item.title, 'source': item.source,
                                  'license_url': adapter.license_url, 'attribution': adapter.name, 'author_url': item.author_url}
                asset.save(update_fields=['storage_name', 'width', 'height', 'duration_ms', 'size', 'metadata'])
            else:
                # Another import won the storage commit. Derivatives must use
                # the exact version this record now owns.
                original.unlink(missing_ok=True)
    if target == 'main' and item.kind == 'image' and (
        not asset.still_video_name or not storage.exists(asset.still_video_name)
    ):
        if not original.exists():
            with storage.open(asset.storage_name, 'rb') as handle, original.open('wb') as output:
                shutil.copyfileobj(handle, output, 256 * 1024)
        # Decode through Pillow so FFmpeg never auto-probes downloaded data.
        still = workspace.file('source', 'still.png')
        with Image.open(original) as image:
            from PIL import ImageOps
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((1920, 1920))
            image.save(still)
        video = workspace.file('output', 'still.mp4')
        FFmpegRunner().run([
            settings.FFMPEG_BINARY, '-v', 'error', '-y', '-loop', '1', '-framerate', '30', '-i', str(still),
            '-t', '5', '-an', '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2', '-c:v', 'libx264', '-threads', '2',
            '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', str(video),
        ], timeout=60)
        with transaction.atomic():
            asset = StockMedia.objects.select_for_update().get(pk=asset.pk)
            if not asset.still_video_name or not storage.exists(asset.still_video_name):
                asset.still_video_name = save_file(storage, storage_key(item) + '-still.mp4', video)
                asset.still_video_size = video.stat().st_size
                asset.save(update_fields=['still_video_name', 'still_video_size'])
    return asset


def progress(job, stage, percent):
    StockImport.objects.filter(pk=job.pk).update(stage=stage, progress=percent, updated_at=timezone.now())


def register(job, stock):
    with transaction.atomic():
        project = ExternalMediaProject.objects.select_for_update().get(pk=job.project_id)
        if project.status not in EDITABLE:
            raise StockError('O projeto não está disponível para edição.')
        if job.media_id == stock.pk and (job.video_id or job.layer_id):
            return
        name = slugify(stock.metadata.get('title') or '')[:96] or f'{job.provider}-{job.external_id}'
        if job.target == 'main':
            is_still = stock.kind == 'image'
            position = (ProjectBlockMedia.all_objects.filter(project=project, editor_only=True)
                        .aggregate(value=Max('position'))['value'] or 0) + 1
            job.video = ProjectBlockMedia.objects.create(
                project=project, editor_only=True, position=position, original_filename=name + '.mp4',
                file=stock.still_video_name if is_still else stock.storage_name,
                file_size=stock.still_video_size if is_still else stock.size,
                duration_ms=5000 if is_still else stock.duration_ms, camera_label='Vídeo principal',
            )
        else:
            position = (ProjectBrollAsset.objects.filter(project=project).aggregate(value=Max('position'))['value'] or 0) + 1
            job.layer = ProjectBrollAsset.objects.create(
                project=project, file=stock.storage_name, original_filename=name + '.' + stock.storage_name.rsplit('.', 1)[-1],
                file_size=stock.size, media_type=stock.kind.upper(), position=position,
                duration_ms=stock.duration_ms or 5000,
                preview_status=ProjectBrollAsset.PreviewStatus.READY if stock.kind == 'image' else ProjectBrollAsset.PreviewStatus.PENDING,
            )
        job.media = stock
        job.save(update_fields=['video', 'layer', 'media'])


def _place(job):
    with transaction.atomic():
        project = ExternalMediaProject.objects.select_for_update().get(pk=job.project_id)
        if project.status not in EDITABLE:
            raise StockError('A mídia foi salva na biblioteca. Reabra a edição para inseri-la.')
        current = project.current_timeline_revision
        if job.target == 'main':
            active = {clip['asset_id'] for clip in current.timeline.get('clips', [])} if current else set()
            references = (current.source_manifest.get('sources') or []) if current else []
            placed = any(source.get('id') in active and str(source.get('source_reference')) == str(job.video_id)
                         for source in references)
            revision = current if placed else TimelineRevisionService.insert_video(project, job.member, job.video_id)
        else:
            placed = current and any(str(item['asset_id']) == str(job.layer.public_id) for item in current.timeline.get('brolls', []))
            revision = current if placed else TimelineRevisionService.add_broll(project, job.member, job.layer, job.position_ms)
        StockImport.objects.filter(pk=job.pk).update(
            revision=revision, status=StockImport.State.READY, stage='ready', progress=100, updated_at=timezone.now(),
        )


def run_import(job_id, attempt=1):
    started = StockImport.objects.filter(pk=job_id, attempt=attempt, status=StockImport.State.QUEUED).update(
        status=StockImport.State.RUNNING, stage='validating', progress=5, updated_at=timezone.now(),
    )
    if not started:
        return
    try:
        job = StockImport.objects.select_related('project', 'member').get(pk=job_id)
        if job.project.status not in EDITABLE or not MinistryMembership.objects.filter(
            member_id=job.member_id, ministry__code='midia_externa', ministry__is_active=True, is_active=True,
        ).exists():
            raise StockError('O projeto não está disponível para edição.')
        if job.kind == 'audio':
            from ..audio_catalog.imports import import_audio
            return import_audio(job)
        adapter, item = resolve(job.provider, job.kind, job.external_id)
        progress(job, 'download', 15)
        limit = MAX_VIDEO if job.kind == 'video' else MAX_IMAGE
        estimated = max((variant.size or limit for variant in choose_variants(item, limit)[:3]), default=0)
        if job.kind == 'image' and job.target == 'main':
            estimated += 2 * MAX_IMAGE
        with JobWorkspace(job.pk, 'stock-import', estimated_bytes=estimated) as workspace:
            stock = materialize(adapter, item, workspace, job.target)
        if not Moderation().accepts(item):
            raise StockError('Mídia indisponível para importação.')
        register(job, stock)
        progress(job, 'proxy', 60)
        from ..tasks import create_project_broll_preview, create_project_preview
        if job.video_id:
            if job.video.preview_status != ProjectBlockMedia.PreviewStatus.READY or not job.video.preview_file:
                create_project_preview.run(job.video_id)
            if job.project.editor_settings.subtitles_enabled:
                from ..take_suggestions import analyze_source
                progress(job, 'captions', 80)
                try:
                    analyze_source(job.video_id)
                except Exception:
                    logger.warning('stock_caption_analysis_failed job=%s', job_id, exc_info=True)
        elif stock.kind == 'video' and (
            job.layer.preview_status != ProjectBrollAsset.PreviewStatus.READY or not job.layer.preview_file
        ):
            create_project_broll_preview.run(job.layer_id)
        progress(job, 'timeline', 95)
        if not job.provider_notified:
            adapter.track_import(item)
            StockImport.objects.filter(pk=job.pk, attempt=attempt).update(provider_notified=True)
        _place(job)
    except ValueError as error:
        message = str(error)
        if isinstance(error, (ProviderNotConfigured, InvalidCredentials)):
            provider = PROVIDERS.get(job.provider)
            name = provider.name if provider else 'O fornecedor selecionado'
            if isinstance(error, ProviderNotConfigured):
                reason = 'provider_not_configured'
                message = f'{name} está indisponível no serviço de importação. Confira a configuração do worker.'
            else:
                reason = 'provider_credentials_rejected'
                message = f'{name} recusou a credencial usada na importação. Confira a chave do fornecedor.'
            logger.warning('stock_import_provider_error job=%s attempt=%s provider=%s reason=%s',
                           job_id, attempt, job.provider, reason)
        StockImport.objects.filter(pk=job_id, attempt=attempt).update(
            status=StockImport.State.ERROR, error=message[:255], updated_at=timezone.now(),
        )
    except Exception:
        logger.exception('stock_import_failed job=%s', job_id)
        StockImport.objects.filter(pk=job_id, attempt=attempt).update(
            status=StockImport.State.ERROR,
            error='Não foi possível preparar a mídia. Tente novamente ou confira a biblioteca do projeto.',
            updated_at=timezone.now(),
        )
