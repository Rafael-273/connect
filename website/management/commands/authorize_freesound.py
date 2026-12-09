import base64
import hashlib
import secrets
from getpass import getpass
from urllib.parse import urlencode

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from website.external_media.audio_catalog.oauth import CALLBACK, exchange, seal
from website.external_media.audio_catalog.providers import ProviderError
from website.models.external_media import AudioCatalogAuthorization


class Command(BaseCommand):
    help = 'Autoriza a conta Freesound compartilhada para baixar os arquivos originais.'

    def handle(self, *args, **options):
        if not settings.FREESOUND_CLIENT_ID or not settings.FREESOUND_API_KEY:
            raise CommandError('Configure FREESOUND_CLIENT_ID e FREESOUND_API_KEY.')
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        url = 'https://freesound.org/apiv2/oauth2/authorize/?' + urlencode({
            'client_id': settings.FREESOUND_CLIENT_ID, 'redirect_uri': CALLBACK,
            'response_type': 'code', 'code_challenge': challenge, 'code_challenge_method': 'S256',
            'state': secrets.token_urlsafe(32),
        })
        self.stdout.write('Abra o endereço abaixo e autorize a conta da equipe.\n' + url)
        code = getpass('Código exibido pelo Freesound: ').strip()
        try:
            tokens = exchange(grant_type='authorization_code', code=code,
                              code_verifier=verifier, redirect_uri=CALLBACK)
        except ProviderError as error:
            raise CommandError(str(error)) from error
        AudioCatalogAuthorization.objects.update_or_create(pk='freesound', defaults={'credentials': seal(tokens)})
        self.stdout.write(self.style.SUCCESS('Conta Freesound autorizada.'))
