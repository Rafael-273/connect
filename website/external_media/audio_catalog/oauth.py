"""Central Freesound account authorization and serialized token rotation."""
import base64
import hashlib
import json
import time

import requests
from cryptography.fernet import Fernet
from django.conf import settings
from django.db import transaction

from website.models.external_media import AudioCatalogAuthorization
from .providers import ProviderError

CALLBACK = 'https://freesound.org/home/app_permissions/permission_granted/'


def cipher():
    key = settings.AUDIO_CATALOG_TOKEN_KEY or settings.SECRET_KEY
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def exchange(**data):
    if not settings.FREESOUND_CLIENT_ID:
        raise ProviderError('Configure o Client ID do Freesound.')
    try:
        response = requests.post('https://freesound.org/apiv2/oauth2/access_token/',
            data={'client_id': settings.FREESOUND_CLIENT_ID, 'client_secret': settings.FREESOUND_API_KEY, **data},
            timeout=(3, 8), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError
        tokens = response.json()
        return {'access_token': tokens['access_token'], 'refresh_token': tokens['refresh_token'],
                'expires_at': time.time() + int(tokens['expires_in'])}
    except (requests.RequestException, KeyError, ValueError) as error:
        raise ProviderError('Não foi possível autorizar o Freesound. Confira o código ou autorize a conta novamente.') from error


def seal(tokens):
    return cipher().encrypt(json.dumps(tokens).encode()).decode()


@transaction.atomic
def access_token():
    row = AudioCatalogAuthorization.objects.select_for_update().filter(pk='freesound').first()
    if not row:
        raise ProviderError('Autorize a conta Freesound para baixar o arquivo original.')
    tokens = json.loads(cipher().decrypt(row.credentials.encode()))
    if tokens['expires_at'] <= time.time() + 60:
        tokens = exchange(grant_type='refresh_token', refresh_token=tokens['refresh_token'])
        row.credentials = seal(tokens)
        row.save(update_fields=['credentials'])
    return tokens['access_token']
