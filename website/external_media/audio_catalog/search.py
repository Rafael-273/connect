"""Concurrent, cached search shared by editor and future clients."""
import hashlib
import json
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing

from .cache import CatalogCache
from .providers import AudioResult, Freesound, Jamendo, Openverse, ProviderError


class SearchError(ValueError):
    pass


def configured():
    providers = {}
    if settings.JAMENDO_AUDIO_ENABLED and settings.JAMENDO_CLIENT_ID:
        providers['jamendo'] = Jamendo(settings.JAMENDO_CLIENT_ID)
    if settings.OPENVERSE_AUDIO_ENABLED:
        providers['openverse'] = Openverse()
    if settings.FREESOUND_AUDIO_ENABLED and settings.FREESOUND_API_KEY:
        providers['freesound'] = Freesound(settings.FREESOUND_API_KEY)
    return providers


def search(query, provider, kind, *, member_id, cursor=''):
    from .imports import canonical, supports_import
    from website.models.external_media import AudioCatalogAuthorization

    query = ' '.join(str(query or '').split())
    if len(query) > 100 or kind not in ('', 'music', 'sfx'):
        raise SearchError('Filtro de áudio inválido.')
    providers = configured()
    freesound_authorized = bool(settings.FREESOUND_CLIENT_ID and 'freesound' in providers
                                and AudioCatalogAuthorization.objects.filter(pk='freesound').exists())
    if provider and provider not in providers:
        raise SearchError('O fornecedor selecionado está indisponível.')
    providers = {key: value for key, value in providers.items()
                 if (not provider or key == provider) and (not kind or kind in value.kinds)}
    cache = CatalogCache()
    fingerprint = hashlib.sha256(json.dumps([query, provider, kind, member_id]).encode()).hexdigest()
    if cursor:
        if len(cursor) != 32 or not all(c in '0123456789abcdef' for c in cursor):
            raise SearchError('Paginação inválida.')
        state = cache.get('audio-cursor:' + cursor)
        if not state or state['fingerprint'] != fingerprint:
            raise SearchError('A paginação expirou. Pesquise novamente.')
    else:
        state = {'fingerprint': fingerprint, 'seen': [], 'round': 0, 'providers': {key: {'page': 1, 'more': True, 'buffer': []} for key in providers}}
    items = []
    seen = set(state['seen'])
    errors = set()

    def get_page(key):
        info = state['providers'][key]
        key_hash = hashlib.sha256(json.dumps([key, query, kind, info['page']], sort_keys=True).encode()).hexdigest()
        cache_key = 'audio-page:' + key_hash
        result = cache.get(cache_key)
        if result is not None:
            return result
        lock = cache_key + ':pending'
        if not cache.add(lock, True, 20):
            for _ in range(5):
                time.sleep(.1)
                result = cache.get(cache_key)
                if result is not None:
                    return result
            raise ProviderError('Consulta ao fornecedor em andamento.')
        try:
            result = providers[key].search(query, kind, info['page'], 15)
            cache.set(cache_key, result, 300)
            return result
        finally:
            cache.delete(lock)

    # A provider page may contain only preview-only tracks. Look a little
    # further before returning an empty page, with a bounded search budget.
    for _ in range(min(3, 30 - state['round'])):
        needs = [key for key in providers if key in state['providers'] and len(state['providers'][key]['buffer']) < 15 // max(1, len(providers)) and state['providers'][key]['more']]
        with ThreadPoolExecutor(max_workers=max(1, len(needs))) as pool:
            futures = {key: pool.submit(get_page, key) for key in needs}
            for key, future in futures.items():
                try:
                    values, more = future.result()
                    info = state['providers'][key]
                    info['buffer'].extend(asdict(value) for value in values if value.identifier)
                    info['page'] += 1
                    info['more'] = more
                except (ValueError, TypeError, AttributeError, KeyError):
                    errors.add(key)
                    state['providers'][key]['more'] = False
        buffers = {key: deque(state['providers'][key]['buffer']) for key in providers if key in state['providers']}
        while len(items) < 15 and any(buffers.values()):
            for key, queue in buffers.items():
                if len(items) >= 15:
                    break
                if not queue:
                    continue
                item = queue.popleft()
                result = AudioResult(**item)
                identity = ':'.join(canonical(result))

                if identity in seen or not supports_import(result, freesound_authorized):
                    continue
                seen.add(identity)
                # Original delivery URLs remain server-side, never trusted back from a browser.
                item['can_import'] = True
                item['token'] = signing.dumps([key, result.identifier, member_id], salt='audio-catalog-v1')
                item.pop('original_url', None)
                try:
                    preview = urlsplit(item['preview'])
                    if preview.scheme != 'https' or not preview.hostname or preview.username or preview.password or preview.port not in (None, 443):
                        item['preview'] = ''
                except ValueError:
                    item['preview'] = ''
                items.append(item)
        for key, queue in buffers.items():
            state['providers'][key]['buffer'] = list(queue)
        state['round'] += 1
        if items or not any(info['buffer'] or info['more'] for info in state['providers'].values()):
            break
    state['seen'] = list(seen)
    more = state['round'] < 30 and any(
        info['buffer'] or info['more'] for key, info in state['providers'].items() if key in providers
    )
    next_cursor = uuid.uuid4().hex if more else None
    if next_cursor:
        cache.set('audio-cursor:' + next_cursor, state, 1800)
    return {'items': items, 'unavailable': sorted(errors), 'next_cursor': next_cursor, 'providers': list(providers)}
