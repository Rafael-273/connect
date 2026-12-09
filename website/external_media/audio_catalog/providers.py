"""Official audio search adapters. No provider credentials reach the browser."""
from dataclasses import dataclass
import hashlib
import math
from uuid import UUID

from django.conf import settings
from django.core.cache import caches

import requests


@dataclass(frozen=True)
class AudioResult:
    provider: str
    identifier: str
    title: str
    author: str
    duration: float
    source: str
    preview: str
    license: str
    license_url: str
    attribution: str
    kind: str
    download_allowed: bool | None
    indexed_source: str = ''
    original_url: str = ''


def _duration(value, multiplier=1):
    try:
        number = float(value or 0) * multiplier
        return max(0, number) if math.isfinite(number) else 0
    except (TypeError, ValueError):
        return 0


class ProviderError(ValueError):
    pass


class AudioProvider:
    code = ''
    kinds = ()
    endpoint = ''

    def request(self, params, headers=None):
        try:
            response = requests.get(self.endpoint, params=params, headers=headers, timeout=(3, 8), allow_redirects=False)
            response.raise_for_status()
            if response.status_code != 200:
                raise ProviderError('Fornecedor indisponível')
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError('Formato inesperado')
            return value
        except (requests.RequestException, ValueError) as exc:
            raise ProviderError('Fornecedor indisponível') from exc


class Jamendo(AudioProvider):
    code = 'jamendo'
    kinds = ('music',)
    endpoint = 'https://api.jamendo.com/v3.0/tracks/'

    def __init__(self, client_id):
        self.client_id = client_id

    def details(self, identifier):
        data = self.request({'client_id': self.client_id, 'id': str(int(identifier)), 'audioformat': 'mp32', 'audiodlformat': 'flac'})
        return next(iter(self.normalize(data)[0]), None)

    def search(self, query, kind, page, page_size=15):
        data = self.request({'client_id': self.client_id, 'format': 'json', 'limit': page_size,
                             'offset': (page - 1) * page_size, 'search': query, 'type': 'single albumtrack'})
        return self.normalize(data, page_size)

    def normalize(self, data, page_size=15):
        if data.get('headers', {}).get('status') != 'success':
            raise ProviderError('Fornecedor indisponível')
        values = data.get('results') or []
        return [AudioResult(self.code, str(item.get('id') or ''), str(item.get('name') or ''),
            str(item.get('artist_name') or ''), _duration(item.get('duration')),
            str(item.get('shareurl') or ''), str(item.get('audio') or ''), '',
            str(item.get('license_ccurl') or ''), '', 'music', item.get('audiodownload_allowed') is True,
            original_url=str(item.get('audiodownload') or '')) for item in values], len(values) == page_size


class Openverse(AudioProvider):
    code = 'openverse'
    kinds = ('music', 'sfx')
    endpoint = 'https://api.openverse.org/v1/audio/'

    def headers(self):
        if not settings.OPENVERSE_CLIENT_ID or not settings.OPENVERSE_CLIENT_SECRET:
            return {}
        cache = caches['stock_media']
        identity = f'{settings.OPENVERSE_CLIENT_ID}:{settings.OPENVERSE_CLIENT_SECRET}'
        key = 'openverse-audio-token:' + hashlib.sha256(identity.encode()).hexdigest()
        token = cache.get(key)
        if token is None:
            try:
                response = requests.post('https://api.openverse.org/v1/auth_tokens/token/',
                    data={'grant_type': 'client_credentials', 'client_id': settings.OPENVERSE_CLIENT_ID,
                          'client_secret': settings.OPENVERSE_CLIENT_SECRET}, timeout=(3, 8), allow_redirects=False)
                response.raise_for_status()
                data = response.json()
                token = data['access_token']
                cache.set(key, token, max(1, int(data['expires_in']) - 60))
            except (requests.RequestException, ValueError, KeyError) as error:
                raise ProviderError('Credenciais do Openverse indisponíveis') from error
        return {'Authorization': 'Bearer ' + token}

    def details(self, identifier):
        adapter = Openverse()
        adapter.endpoint += str(UUID(identifier)) + '/'
        return self.normalize(adapter.request({}, self.headers()))

    def search(self, query, kind, page, page_size=15):
        params = {'q': query, 'page': page, 'page_size': page_size}
        if kind:
            params['category'] = 'music' if kind == 'music' else 'sound_effect'
        data = self.request(params, self.headers())
        return [self.normalize(item) for item in data.get('results', [])], bool(data.get('next'))

    def normalize(self, item):
        return AudioResult(self.code, str(item.get('id') or ''), str(item.get('title') or ''),
            str(item.get('creator') or ''), _duration(item.get('duration'), .001),
            str(item.get('foreign_landing_url') or ''), str(item.get('url') or ''),
            str(item.get('license') or ''), str(item.get('license_url') or ''),
            str(item.get('attribution') or ''), 'sfx' if item.get('category') == 'sound_effect' else 'music',
            None, str(item.get('source') or ''), str(item.get('url') or ''))


class Freesound(AudioProvider):
    code = 'freesound'
    kinds = ('sfx',)
    endpoint = 'https://freesound.org/apiv2/search/'
    fields = 'id,name,username,duration,previews,license,url'

    def __init__(self, api_key):
        self.api_key = api_key

    def details(self, identifier):
        adapter = Freesound(self.api_key)
        adapter.endpoint = f'https://freesound.org/apiv2/sounds/{int(identifier)}/'
        return self.normalize(adapter.request({'fields': self.fields}, self.headers()))

    def headers(self):
        return {'Authorization': 'Token ' + self.api_key}

    def search(self, query, kind, page, page_size=15):
        data = self.request({'query': query, 'page': page, 'page_size': page_size,
                             'fields': self.fields}, self.headers())
        return [self.normalize(item) for item in data.get('results', [])], bool(data.get('next'))

    def normalize(self, item):
        return AudioResult(self.code, str(item.get('id') or ''), str(item.get('name') or ''),
            str(item.get('username') or ''), _duration(item.get('duration')),
            str(item.get('url') or ''), str((item.get('previews') or {}).get('preview-hq-mp3') or ''),
            '', str(item.get('license') or ''), '', 'sfx', None)
