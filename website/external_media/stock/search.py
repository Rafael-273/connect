"""Shared validation, moderation and fair, resumable stock search."""
import hashlib
import json
import re
import time
import unicodedata
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from django.core import signing

from ...models.external_media import StockBlockedTerm
from .cache import stock_cache
from .providers import InvalidCredentials, ProviderNotConfigured, ProviderUnavailable, StockError, configured

BATCH_SIZE = 15
CURSOR_TTL = 1800
CURSOR_PAGES = 30
IDENTIFIER = re.compile(r'[a-zA-Z0-9_-]{1,100}\Z')


def words(value):
    text = unicodedata.normalize('NFKD', str(value).casefold())
    text = ''.join(character for character in text if not unicodedata.category(character).startswith('M')
                   and unicodedata.category(character) != 'Cf')
    tokens = re.findall(r'[^\W_]+', text, flags=re.UNICODE)
    normalized = ' '.join(token.translate(str.maketrans('013457', 'oieast')) if any(char.isalpha() for char in token) else token
                          for token in tokens)
    return re.sub(r'(?<!\S)(?:[a-z0-9] ){2,}[a-z0-9](?!\S)',
                  lambda match: match[0].replace(' ', '').translate(str.maketrans('013457', 'oieast')), normalized)


def metadata_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from metadata_strings(part)
    elif isinstance(value, dict):
        for part in value.values():
            yield from metadata_strings(part)


class Moderation:
    def __init__(self):
        terms = {words(term) for term in StockBlockedTerm.objects.filter(enabled=True).values_list('term', flat=True)}
        terms.discard('')
        self.pattern = re.compile(r'(?:^| )(?:' + '|'.join(map(re.escape, sorted(terms))) + r')(?= |$)') if terms else None

    def blocked(self, *values):
        return bool(self.pattern and any(self.pattern.search(words(value)) for value in metadata_strings(values)))

    def accepts(self, item):
        return (bool(IDENTIFIER.fullmatch(item.identifier)) and bool(item.source)
                and not self.blocked(item.title, item.author, item.metadata))


def integer(value, low, high, fallback=0):
    if value in ('', None):
        return fallback
    try:
        value = int(value)
    except (ValueError, TypeError, OverflowError):
        raise StockError('Filtro de mídia inválido.') from None
    if not low <= value <= high:
        raise StockError('Filtro de mídia fora do intervalo.')
    return value


@dataclass(frozen=True)
class Search:
    query: str
    provider: str
    kind: str
    orientation: str
    min_seconds: int
    max_seconds: int
    resolution: int

    @classmethod
    def parse(cls, params):
        query = ' '.join(str(params.get('q', '')).split())
        if len(query) > 100:
            raise StockError('Use até 100 caracteres na busca.')
        provider = params.get('provider', '')
        kind = params.get('kind', 'video')
        orientation = params.get('orientation', '')
        if kind not in ('video', 'image') or orientation not in ('', 'horizontal', 'vertical', 'square'):
            raise StockError('Filtro de mídia inválido.')
        minimum = integer(params.get('min_seconds'), 0, 3600)
        maximum = integer(params.get('max_seconds'), 0, 3600)
        resolution = integer(params.get('resolution'), 0, 2160)
        if maximum and minimum > maximum or resolution not in (0, 720, 1080, 2160):
            raise StockError('Filtro de mídia inválido.')
        return cls(query, provider, kind, orientation, minimum if kind == 'video' else 0,
                   maximum if kind == 'video' else 0, resolution)

    def filters(self):
        return {'orientation': self.orientation, 'min_seconds': self.min_seconds,
                'max_seconds': self.max_seconds, 'resolution': self.resolution}

    def matches(self, item):
        if self.orientation:
            if not item.width or not item.height:
                return False
            ratio = item.width / item.height
            orientation = 'square' if .95 <= ratio <= 1.05 else 'horizontal' if ratio > 1 else 'vertical'
            if orientation != self.orientation:
                return False
        return ((not self.resolution or min(item.width, item.height) >= self.resolution)
                and (not self.min_seconds or item.duration >= self.min_seconds)
                and (not self.max_seconds or 0 < item.duration <= self.max_seconds))


def _page(adapter, search, page):
    canonical = json.dumps([search.query.casefold(), search.kind, search.filters(), page], sort_keys=True)
    cache = stock_cache()
    key = adapter.state_key('page:' + hashlib.sha256(canonical.encode()).hexdigest())
    result = cache.get(key)
    if result is not None:
        return result
    pending = key + ':request'
    if not cache.add(pending, True, 12):
        # Concurrent searches share the result. Keep the adapter's time budget
        # and let other suppliers fill this page if the first call is slow.
        for _ in range(5):
            time.sleep(.1)
            result = cache.get(key)
            if result is not None:
                return result
        raise ProviderUnavailable('A consulta ao fornecedor está em andamento.')
    try:
        result = adapter.search(search.query, search.kind, search.filters(), page)
        cache.set(key, result, adapter.cache_seconds)
        return result
    finally:
        cache.delete(pending)


def _ticket(item):
    return signing.dumps([item.provider, item.kind, item.identifier], salt='stock-asset-v1')


def read_ticket(token):
    try:
        provider, kind, identifier = signing.loads(token, salt='stock-asset-v1', max_age=86400)
        if kind not in ('video', 'image') or not IDENTIFIER.fullmatch(identifier):
            raise ValueError
    except (signing.BadSignature, TypeError, ValueError):
        raise StockError('Este resultado expirou. Pesquise novamente.') from None
    return provider, kind, identifier


def resolve(provider, kind, identifier, *, preview_only=False):
    adapter = configured().get(provider)
    if not adapter or kind not in adapter.kinds:
        raise ProviderNotConfigured('O fornecedor selecionado está indisponível.')
    cache = stock_cache()
    if cache.get(adapter.state_key('unauthorized')):
        raise InvalidCredentials('Credencial indisponível.')
    key = adapter.state_key(f'asset:{kind}:{identifier}')
    item = cache.get(adapter.state_key(f'preview:{kind}:{identifier}')) if preview_only else None
    item = item or cache.get(key)
    if item is None:
        item = adapter.details(identifier, kind)
        if item and item.identifier == identifier:
            # Search pages are retained per provider. Individual media URLs
            # have a separate lifetime, especially signed Coverr delivery URLs.
            cache.set(key, item, 900)
    if not item or item.identifier != identifier or not Moderation().accepts(item):
        raise StockError('Mídia indisponível para importação.')
    return adapter, item


def public_result(adapter, item):
    return {
        'id': item.identifier, 'token': _ticket(item), 'provider': item.provider, 'provider_name': adapter.name,
        'kind': item.kind, 'title': item.title, 'author': item.author, 'author_url': item.author_url, 'source': item.source,
        'license_url': adapter.license_url, 'thumbnail': item.thumbnail,
        'width': item.width, 'height': item.height, 'duration': item.duration,
    }


def catalog(adapters):
    cache = stock_cache()
    return [{'code': adapter.code, 'name': adapter.name, 'kinds': adapter.kinds}
            for adapter in adapters.values() if not cache.get(adapter.state_key('unauthorized'))]


def search_media(search, *, member_id, cursor=''):
    moderator = Moderation()
    if moderator.blocked(search.query):
        raise StockError('Esta busca contém termos bloqueados.')
    adapters = configured()
    if search.provider and search.provider not in adapters:
        raise StockError('O fornecedor selecionado está indisponível.')
    cache = stock_cache()
    active = {code: adapter for code, adapter in adapters.items()
              if search.kind in adapter.kinds and (not search.provider or search.provider == code)
              and not cache.get(adapter.state_key('unauthorized'))}
    signature = hashlib.sha256(repr(search).encode()).hexdigest()
    state = None
    if cursor:
        if not re.fullmatch(r'[a-f0-9]{32}', cursor):
            raise StockError('Paginação inválida.')
        state = cache.get('stock-cursor:' + cursor)
        if not state or state['member'] != member_id or state['signature'] != signature:
            raise StockError('A paginação expirou. Pesquise novamente.')
    state = state or {
        'member': member_id, 'signature': signature, 'round': 0, 'seen': set(),
        'providers': {code: {'page': 1, 'buffer': [], 'more': True} for code in active},
    }
    providers = {code: state['providers'][code] for code in active if code in state['providers']}
    errors = {}
    found = []
    seen = set(state['seen'])
    buffers = {code: deque(item for item in info['buffer'] if moderator.accepts(item)
                           and (code, item.identifier) not in seen)
               for code, info in providers.items()}
    quota = {}
    for index, code in enumerate(providers):
        quotient, remainder = divmod(BATCH_SIZE, len(providers))
        quota[code] = quotient + (index < remainder)

    def fetch(codes):
        if not codes:
            return
        with ThreadPoolExecutor(max_workers=len(codes)) as pool:
            futures = {code: pool.submit(_page, active[code], search, providers[code]['page']) for code in codes}
            for code, future in futures.items():
                info = providers[code]
                try:
                    items, more = future.result()
                except InvalidCredentials:
                    info.update(more=False, buffer=[])
                    buffers[code].clear()
                except ProviderUnavailable:
                    errors[code] = active[code].name
                    continue
                else:
                    info.update(page=info['page'] + 1, more=more)
                    known = seen | {(code, item.identifier) for item in buffers[code]}
                    for item in items:
                        identity = code, item.identifier
                        if identity not in known and moderator.accepts(item) and search.matches(item):
                            buffers[code].append(item)
                            known.add(identity)

    fetch([code for code, info in providers.items() if info['more'] and len(buffers[code]) < quota[code]])
    if sum(map(len, buffers.values())) < BATCH_SIZE:
        fetch([code for code, info in providers.items() if info['more'] and code not in errors])
    for cycle in range(BATCH_SIZE):
        if len(found) >= BATCH_SIZE:
            break
        for code, buffer in buffers.items():
            if buffer and cycle < quota[code]:
                found.append(buffer.popleft())
    while len(found) < BATCH_SIZE and any(buffers.values()):
        for buffer in buffers.values():
            if buffer and len(found) < BATCH_SIZE:
                found.append(buffer.popleft())

    for code, info in providers.items():
        info['buffer'] = list(buffers[code])
    seen.update((item.provider, item.identifier) for item in found)
    state.update(seen=seen, round=state['round'] + 1)
    next_cursor = ''
    if state['round'] < CURSOR_PAGES and any(info['more'] or info['buffer'] for info in providers.values()):
        next_cursor = uuid.uuid4().hex
        cache.set('stock-cursor:' + next_cursor, state, CURSOR_TTL)
    preview_items = {active[item.provider].state_key(f'preview:{item.kind}:{item.identifier}'): item
                     for item in found if item.preview}
    if preview_items:
        cache.set_many(preview_items, 900)
    return {
        'items': [public_result(active[item.provider], item) for item in found],
        'next_cursor': next_cursor, 'providers': catalog(adapters), 'unavailable': list(errors.values()),
    }
