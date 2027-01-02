"""Adapters for the documented Pixabay, Coverr and Pexels APIs."""
import hashlib
import math
import re
import time
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

import requests
from django.conf import settings

from .cache import stock_cache

PAGE_SIZE = 20
TIMEOUT = (2, 4)


class StockError(ValueError):
    pass


class ProviderUnavailable(StockError):
    pass


class InvalidCredentials(ProviderUnavailable):
    pass


class ProviderNotConfigured(ProviderUnavailable):
    pass


def number(value, default=0):
    try:
        value = float(value)
    except (ValueError, TypeError):
        return default
    return max(0, value) if math.isfinite(value) else default


def positive_int(value):
    return int(min(number(value), 2 ** 32 - 1))


def safe_url(value, hosts):
    if not isinstance(value, str) or not value or len(value) > 3000 or re.search(r'[\x00-\x20\\]', value):
        return ''
    try:
        url = urlsplit(value)
        if (url.scheme != 'https' or url.hostname not in hosts or url.port not in (None, 443)
                or url.username or url.password or url.fragment):
            return ''
    except ValueError:
        return ''
    return value


def label_from_url(url):
    path = unquote(urlsplit(url).path).rstrip('/').split('/')[-1]
    return re.sub(r'-?\d+$', '', path).replace('-', ' ').strip()


@dataclass(frozen=True)
class Variant:
    url: str
    width: int = 0
    height: int = 0
    size: int = 0


@dataclass(frozen=True)
class Result:
    provider: str
    identifier: str
    kind: str
    title: str
    author: str
    source: str
    thumbnail: str
    preview: str
    width: int
    height: int
    duration: float
    metadata: tuple
    variants: tuple
    author_url: str = ''


class Provider:
    cache_seconds = 900
    kinds = ('video', 'image')

    def __init__(self, key):
        self.key = key
        self.fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]

    def state_key(self, name):
        return f'stock:{self.code}:{self.fingerprint}:{name}'

    def get(self, path, params=None):
        return self._request('GET', path, params)

    def _request(self, method, path, params=None):
        cache = stock_cache()
        if cache.get(self.state_key('unauthorized')):
            raise InvalidCredentials('Credencial indisponível.')
        if cache.get(self.state_key('rate-limit')):
            raise ProviderUnavailable('Limite de pesquisas atingido.')
        headers, params = self.auth(dict(params or {}))
        try:
            send = requests.get if method == 'GET' else requests.patch
            response = send(self.host + path, params=params, headers=headers, timeout=TIMEOUT, allow_redirects=False)
            if response.status_code == 204 and method == 'PATCH':
                return {}

            invalid = response.status_code == 400 and bool(
                re.search(r'(invalid|missing).{0,25}api key|api key.{0,25}(invalid|missing)', response.text[:500], re.I)
            )
            if response.status_code in (401, 403) or invalid:
                cache.set(self.state_key('unauthorized'), True, 900)
                raise InvalidCredentials('Credencial indisponível.')
            if response.status_code == 429:
                retry = positive_int(response.headers.get('Retry-After') or response.headers.get('X-RateLimit-Reset') or 60)
                # Some APIs advertise an epoch, others a relative duration.
                if retry > 1_000_000_000:
                    retry = max(1, retry - int(time.time()))
                cache.set(self.state_key('rate-limit'), True, max(5, min(86400, retry)))
                raise ProviderUnavailable('Limite de pesquisas atingido.')
            if response.status_code == 404 and method == 'GET':
                return {}
            if response.status_code != 200:
                raise ProviderUnavailable('Fornecedor temporariamente indisponível.')
            data = response.json()
            if not isinstance(data, dict):
                raise ProviderUnavailable('Resposta inválida do fornecedor.')
            return data
        except (requests.RequestException, ValueError) as error:
            if isinstance(error, StockError):
                raise
            # Exceptions from HTTP clients can contain the Pixabay API key.
            raise ProviderUnavailable('Fornecedor temporariamente indisponível.') from None

    def track_import(self, item):
        return None

    def download_variant(self, url, width=0, height=0, size=0):
        return Variant(safe_url(url, self.media_hosts), positive_int(width), positive_int(height), positive_int(size))

    def normalize_list(self, hits, kind):
        normalized = []
        for item in hits if isinstance(hits, list) else []:
            try:
                result = self.normalize(item, kind)
            except (ValueError, AttributeError, TypeError, KeyError):
                continue
            if result and result.identifier:
                normalized.append(result)
        return normalized


class Pixabay(Provider):
    code, name = 'pixabay', 'Pixabay'
    host = 'https://pixabay.com'
    media_hosts = frozenset({'pixabay.com', 'cdn.pixabay.com', 'images.pixabay.com'})
    source_hosts = frozenset({'pixabay.com', 'www.pixabay.com'})
    license_url = 'https://pixabay.com/service/license-summary/'
    cache_seconds = 86400

    def auth(self, params):
        return {}, {**params, 'key': self.key, 'safesearch': 'true'}

    @staticmethod
    def path(kind):
        return '/api/videos/' if kind == 'video' else '/api/'

    def search(self, query, kind, filters, page):
        params = {'q': query, 'lang': 'pt', 'page': page, 'per_page': PAGE_SIZE}
        if kind == 'image':
            if filters['orientation'] in ('horizontal', 'vertical'):
                params['orientation'] = filters['orientation']
            minimum = filters['resolution']
            if minimum:
                params['min_width'] = minimum
                params['min_height'] = minimum
        data = self.get(self.path(kind), params)
        return self.normalize_list(data.get('hits'), kind), page * PAGE_SIZE < positive_int(data.get('totalHits'))

    def details(self, identifier, kind):
        return next(iter(self.normalize_list(self.get(self.path(kind), {'id': identifier}).get('hits'), kind)), None)

    def normalize(self, hit, kind):
        source = safe_url(hit.get('pageURL'), self.source_hosts)
        tags = str(hit.get('tags') or '')
        author = str(hit.get('user') or '')
        if kind == 'video':
            versions = hit.get('videos') or {}
            variants = tuple(self.download_variant(item.get('url'), item.get('width'), item.get('height'), item.get('size'))
                             for item in versions.values() if isinstance(item, dict) and item.get('url'))
            best = max(variants, key=lambda version: version.width * version.height, default=Variant(''))
            preview = min((variant for variant in variants if variant.url), key=lambda version: version.width, default=Variant('')).url
            thumbnail = next((item['thumbnail'] for item in versions.values() if isinstance(item, dict) and item.get('thumbnail')), '')
            width, height = best.width, best.height
        else:
            width, height = positive_int(hit.get('imageWidth')), positive_int(hit.get('imageHeight'))
            variants = tuple(self.download_variant(hit.get(key)) for key in ('largeImageURL', 'webformatURL') if hit.get(key))
            thumbnail, preview = hit.get('previewURL'), ''
        return Result(self.code, str(hit['id']), kind, (tags or label_from_url(source) or 'Pixabay')[:160], author,
                      source, safe_url(thumbnail, self.media_hosts), preview, width, height,
                      number(hit.get('duration')), (tags, label_from_url(source)), variants)


class Coverr(Provider):
    code, name = 'coverr', 'Coverr'
    host = 'https://api.coverr.co'
    kinds = ('video',)
    media_hosts = frozenset({'storage.coverr.co', 'cdn.coverr.co', 'assets.coverr.co'})
    source_hosts = frozenset({'coverr.co', 'www.coverr.co'})
    license_url = 'https://coverr.co/license'

    def auth(self, params):
        return {'x-api-key': self.key}, params

    def search(self, query, kind, filters, page):
        terms = ['is_premium:false', 'is_ai_generated:false']
        if filters['orientation'] in ('vertical', 'horizontal'):
            terms.append('is_vertical:' + ('true' if filters['orientation'] == 'vertical' else 'false'))
        data = self.get('/videos', {'query': query, 'page': page - 1, 'page_size': PAGE_SIZE, 'filter': ','.join(terms)})
        return self.normalize_list(data.get('hits'), kind), page < positive_int(data.get('pages'))

    def details(self, identifier, kind):
        return next(iter(self.normalize_list([self.get('/videos/' + quote(identifier, safe=''))], kind)), None)

    def track_import(self, item):
        self._request('PATCH', '/videos/' + quote(item.identifier, safe='') + '/stats/downloads')

    def normalize(self, hit, kind):
        if hit.get('is_premium') or hit.get('is_ai_generated'):
            return None
        identifier = str(hit['id'])
        source = safe_url(hit.get('url'), self.source_hosts) or 'https://coverr.co/videos/' + quote(str(hit.get('slug') or identifier), safe='')
        title = str(hit.get('title') or 'Coverr')
        owner = hit.get('author') or hit.get('creator') or ''
        profile = ''
        if isinstance(owner, dict):
            profile = safe_url(owner.get('profile_url') or owner.get('url'), self.source_hosts)
            owner = owner.get('name') or owner.get('username') or ''
        width, height = positive_int(hit.get('max_width')), positive_int(hit.get('max_height'))
        urls = hit.get('urls') or {}
        variants = tuple(self.download_variant(urls.get(key), width, height) for key in ('mp4_download', 'mp4') if urls.get(key))
        return Result(self.code, identifier, kind, title[:160], str(owner), source,
                      safe_url(hit.get('thumbnail') or hit.get('poster'), self.media_hosts),
                      safe_url(urls.get('mp4_preview'), self.media_hosts), width, height,
                      number(hit.get('duration')), (title, hit.get('description'), hit.get('tags'), hit.get('categories'),
                                                      label_from_url(source)), variants, profile)


class Pexels(Provider):
    code, name = 'pexels', 'Pexels'
    host = 'https://api.pexels.com'
    media_hosts = frozenset({'images.pexels.com', 'videos.pexels.com', 'static-videos.pexels.com', 'player.vimeo.com'})
    source_hosts = frozenset({'pexels.com', 'www.pexels.com'})
    license_url = 'https://www.pexels.com/license/'
    cache_seconds = 86400

    def auth(self, params):
        return {'Authorization': self.key}, params

    def search(self, query, kind, filters, page):
        video = kind == 'video'
        path = ('/v1/videos/search' if video else '/v1/search') if query else ('/v1/videos/popular' if video else '/v1/curated')
        params = {'page': page, 'per_page': PAGE_SIZE}
        if query:
            params['query'] = query
            if filters['orientation']:
                params['orientation'] = {'horizontal': 'landscape', 'vertical': 'portrait', 'square': 'square'}[filters['orientation']]
        data = self.get(path, params)
        return self.normalize_list(data.get('videos' if video else 'photos'), kind), bool(data.get('next_page'))

    def details(self, identifier, kind):
        path = '/v1/videos/videos/' if kind == 'video' else '/v1/photos/'
        return next(iter(self.normalize_list([self.get(path + quote(identifier, safe=''))], kind)), None)

    def normalize(self, hit, kind):
        source = safe_url(hit.get('url'), self.source_hosts)
        title = str(hit.get('alt') or label_from_url(source) or 'Pexels')
        if kind == 'video':
            variants = tuple(self.download_variant(item.get('link'), item.get('width'), item.get('height'), item.get('file_size'))
                             for item in hit.get('video_files', []) if item.get('file_type') == 'video/mp4')
            preview = min((item for item in variants if item.url and item.width), key=lambda item: item.width, default=Variant('')).url
            thumbnail, author = hit.get('image'), (hit.get('user') or {}).get('name')
        else:
            urls = hit.get('src') or {}
            variants = tuple(self.download_variant(urls.get(key), 0 if key == 'large2x' else hit['width'],
                                                    0 if key == 'large2x' else hit['height'])
                             for key in ('large2x', 'original') if urls.get(key))
            preview, thumbnail, author = '', urls.get('medium'), hit.get('photographer')
        return Result(self.code, str(hit['id']), kind, title[:160], str(author or ''), source,
                      safe_url(thumbnail, self.media_hosts), preview, positive_int(hit.get('width')),
                      positive_int(hit.get('height')), number(hit.get('duration')),
                      (title, hit.get('description'), hit.get('tags'), label_from_url(source)), variants)


PROVIDERS = {provider.code: provider for provider in (Pixabay, Coverr, Pexels)}


def configured():
    result = {}
    for code, adapter in PROVIDERS.items():
        key = getattr(settings, f'{code.upper()}_API_KEY', '').strip()
        if key and getattr(settings, f'{code.upper()}_ENABLED', True):
            result[code] = adapter(key)
    return result
