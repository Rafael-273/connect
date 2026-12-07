"""Transport for the church's configured Meta assets."""
import hashlib
import hmac
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests
from django.conf import settings


class MetaError(Exception):
    def __init__(self, message, *, retryable=False, uncertain=False, retry_after=0):
        super().__init__(message)
        self.retryable = retryable
        self.uncertain = uncertain
        self.retry_after = retry_after


class MetaClient:
    def __init__(self, session=None):
        account = settings.PAID_META_ACCOUNT_ID
        version = settings.PAID_META_API_VERSION
        if not (re.fullmatch(r'\d+', account) and re.fullmatch(r'v\d+\.\d+', version)
                and settings.PAID_META_TOKEN):
            raise MetaError('Configure a conta, o token e a versão da API da Meta.')
        self.account = f'act_{account}'
        self.base_url = f'https://graph.facebook.com/{version}'
        self.session = session or requests.Session()
        self.headers = {'Authorization': f'Bearer {settings.PAID_META_TOKEN}'}
        self.proof = {}
        if settings.PAID_META_APP_SECRET:
            self.proof['appsecret_proof'] = hmac.new(
                settings.PAID_META_APP_SECRET.encode(), settings.PAID_META_TOKEN.encode(), hashlib.sha256,
            ).hexdigest()

    def request(self, method, path, params=None, files=None):
        if not re.fullmatch(r'(?:act_)?\d+(?:/[a-z_]+)?|search', path):
            raise MetaError('Operação da Meta inválida.')
        write = method == 'POST'
        if write and not settings.PAID_META_WRITES_ENABLED:
            raise MetaError('Escrita na Meta desabilitada neste ambiente.')
        data = {key: json.dumps(value) if isinstance(value, (dict, list, bool)) else value
                for key, value in {**(params or {}), **self.proof}.items()}
        try:
            response = self.session.request(method, f'{self.base_url}/{path}', headers=self.headers,
                                            data=data if write else None, params=None if write else data,
                                            files=files, timeout=(5, 60 if files else 25), allow_redirects=False)
        except requests.RequestException:
            raise MetaError('Conexão com a Meta indisponível.', retryable=True, uncertain=write) from None
        try:
            result = response.json()
        except ValueError:
            raise MetaError('A Meta retornou uma resposta inválida.', retryable=True, uncertain=write) from None
        if not isinstance(result, dict):
            raise MetaError('Formato inesperado da resposta da Meta.', uncertain=write)
        error = result.get('error') or {}
        if error or not 200 <= response.status_code < 300:
            code = error.get('code')
            subcode = error.get('error_subcode')
            trace = re.sub(r'[^a-zA-Z0-9_-]', '', str(error.get('fbtrace_id', '')))[:60]
            throttled = response.status_code == 429 or code in {4, 17, 32, 613, 80000, 80001, 80004}
            delay = response.headers.get('Retry-After', '')
            retry_after = int(delay) if delay.isdecimal() and len(delay) < 8 else 0
            try:
                usage = json.loads(response.headers.get('X-Business-Use-Case-Usage', '{}'))
                retry_after = max([retry_after] + [
                    int(item.get('estimated_time_to_regain_access', 0)) * 60
                    for entries in usage.values() for item in entries
                ])
            except (ValueError, TypeError, AttributeError):
                pass
            server_error = response.status_code >= 500
            raise MetaError(
                f'Meta HTTP {response.status_code}, código {code or "—"}, detalhe {subcode or "—"}'
                + (f' (referência {trace})' if trace else ''),
                retryable=throttled or server_error or error.get('is_transient', False),
                uncertain=write and (server_error or response.status_code < 400),
                retry_after=retry_after,
            )
        return result

    def get(self, path, **params):
        return self.request('GET', path, params)

    def post(self, path, params=None, files=None):
        return self.request('POST', path, params, files)

    def update(self, path, params):
        if self.post(path, params).get('success') is not True:
            raise MetaError('A Meta não confirmou a alteração. Confira o estado remoto.', uncertain=True)

    def pages(self, path, **params):
        cursor = None
        seen = set()
        for _ in range(250):
            page = self.get(path, **params, **({'after': cursor} if cursor else {}))
            yield from page.get('data', [])
            paging = page.get('paging', {})
            if not paging.get('next'):
                return
            cursor = paging.get('cursors', {}).get('after')
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise MetaError('Paginação incompleta na Meta.')
            seen.add(cursor)
        raise MetaError('A consulta ultrapassou o limite de páginas. Reduza o intervalo.')

    def locations(self, term):
        return [
            {'key': str(row['key']), 'name': row['name'], 'type': row['type']}
            for row in self.get('search', type='adgeolocation', q=term, country_code='BR',
                                location_types=['city', 'region'], limit=15).get('data', [])
            if row.get('key') and row.get('name') and row.get('type') in {'city', 'region'}
            and row.get('country_code') == 'BR'
        ]


def cents(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0:
            return int((number * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        pass
    return None


def minor_units(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0
