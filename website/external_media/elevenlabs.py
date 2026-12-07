"""ElevenLabs account catalog and bounded, single-attempt speech synthesis."""
import asyncio
import base64
import json
import hashlib
import math
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache

API_URL = 'https://api.elevenlabs.io'
CATALOG_TTL = 600
MAX_AUDIO_BYTES = 12 * 1024 * 1024
SPEECH_TIMEOUT = 40


class ElevenLabsError(Exception):
    def __init__(self, message, status=502, *, may_have_charged=False):
        super().__init__(message)
        self.status = status
        self.may_have_charged = may_have_charged


@dataclass(frozen=True)
class Speech:
    audio: bytes
    request_id: str
    credits: int | None
    alignment: dict = field(default_factory=dict)


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and 0 < value <= 1000 else None


def _voice(data):
    labels = data.get('labels') or {}
    variants = data.get('verified_languages') or []
    languages = list(dict.fromkeys(filter(None, [
        labels.get('language'), *(variant.get('language') for variant in variants),
    ])))
    accents = list(dict.fromkeys(filter(None, [
        labels.get('accent'), *(variant.get('accent') for variant in variants),
    ])))
    preview = data.get('preview_url') or ''
    portuguese_preview = next((variant.get('preview_url') for variant in variants
                               if variant.get('language') == 'pt' and variant.get('preview_url')
                               and urlsplit(variant['preview_url']).scheme == 'https'), '')
    return {
        'id': data['voice_id'], 'name': (data.get('name') or 'Voz sem nome')[:200],
        'description': data.get('description') or '', 'gender': labels.get('gender') or '',
        'languages': languages, 'accents': accents,
        'characteristics': list(dict.fromkeys(filter(None, [
            labels.get('descriptive'), labels.get('description'), labels.get('use_case'), labels.get('age'),
        ]))),
        'preview_url': preview if urlsplit(preview).scheme == 'https' else '',
        'portuguese_preview_url': portuguese_preview,
    }


def _model(data):
    model_id = data['model_id']
    rates = data.get('model_rates') or {}
    multiplier = _number(rates.get('character_cost_multiplier'))
    discount = _number(rates.get('cost_discount_multiplier'))
    factor = multiplier * (discount or 1) if multiplier else _number(data.get('token_cost_factor'))
    # The catalog declares style support. These model families have separate
    # voice-setting semantics in the provider documentation.
    expressive = model_id == 'eleven_v3'
    is_v4 = model_id.startswith('eleven_v4')
    fields = {'stability': [0, 1, .5]}
    if not is_v4 and not expressive:
        fields.update({'speed': [.7, 1.2, 1], 'similarity_boost': [0, 1, .75]})
    if data.get('can_use_style') and not expressive and not is_v4:
        fields['style'] = [0, 1, 0]
    return {
        'id': model_id, 'name': data.get('name') or model_id,
        'max_characters': data.get('maximum_text_length_per_request') or 0,
        'languages': [item['language_id'] for item in (data.get('languages') or [])],
        'credit_factor': factor, 'fields': fields,
        'expressive': expressive,
    }


class ElevenLabs:
    def __init__(self):
        if not settings.ELEVENLABS_API_KEY:
            raise ElevenLabsError('A ElevenLabs ainda não foi configurada.', 503)
        self.headers = {'xi-api-key': settings.ELEVENLABS_API_KEY}

    @staticmethod
    def _check(response, *, synthesis=False):
        status = response.status_code
        if status == 429:
            raise ElevenLabsError('A ElevenLabs atingiu o limite de uso. Aguarde antes de solicitar novamente.', 429)
        if status in (401, 403):
            raise ElevenLabsError('A conta ElevenLabs não tem acesso à operação solicitada.', 503)
        if status in (400, 404, 422):
            raise ElevenLabsError('A ElevenLabs recusou a solicitação. Verifique a voz, o modelo e o plano.', 422)
        if status != 200:
            raise ElevenLabsError('A ElevenLabs está indisponível.', may_have_charged=synthesis)

    def _get(self, path, params=None):
        key_material = repr((self.headers['xi-api-key'], path, params)).encode()
        key = f'elevenlabs:{hashlib.sha256(key_material).hexdigest()}'
        data = cache.get(key)
        if data is not None:
            return data
        try:
            response = httpx.get(f'{API_URL}{path}', headers=self.headers, params=params,
                                 timeout=httpx.Timeout(8, connect=3))
            self._check(response)
            data = response.json()
        except (httpx.RequestError, ValueError) as exc:
            raise ElevenLabsError('Não foi possível consultar o catálogo da ElevenLabs.', 503) from exc
        cache.set(key, data, CATALOG_TTL)
        return data

    def voices(self, *, search='', language='', gender='', accent='', page=''):
        params = {'page_size': 40, 'include_total_count': 'false', 'sort': 'name'}
        params.update({key: value for key, value in {
            'search': search, 'language': language, 'gender': gender, 'accent': accent, 'next_page_token': page,
        }.items() if value})
        data = self._get('/v2/voices', params)
        voices = [_voice(item) for item in data['voices']]
        if language == 'pt':
            voices.sort(key=lambda voice: not any(
                'bra' in accent.casefold() for accent in voice['accents']
            ))
        return {
            'voices': voices,
            'next_page': data.get('next_page_token') if data.get('has_more') else None,
        }

    def voices_by_id(self, ids):
        if not ids:
            return []
        data = self._get('/v2/voices', {'voice_ids': ids, 'page_size': len(ids), 'include_total_count': 'false'})
        available = {item['voice_id']: _voice(item) for item in data['voices']}
        return [available[voice_id] for voice_id in ids if voice_id in available]

    def voice(self, voice_id):
        voices = self.voices_by_id([voice_id])
        if voices:
            return voices[0]
        raise ElevenLabsError('A voz selecionada não está disponível na conta.', 422)

    def models(self):
        return [_model(item) for item in self._get('/v1/models')
                if item.get('can_do_text_to_speech') and not item.get('requires_alpha_access')]

    def synthesize(self, voice_id, payload):
        try:
            return async_to_sync(asyncio.wait_for)(self._speech(voice_id, payload), SPEECH_TIMEOUT)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise ElevenLabsError(
                'A ElevenLabs demorou para responder. Confira o histórico antes de gerar novamente.',
                504, may_have_charged=True,
            ) from exc
        except httpx.RequestError as exc:
            raise ElevenLabsError('A conexão com a ElevenLabs foi interrompida.', may_have_charged=True) from exc

    async def _speech(self, voice_id, payload):
        # Use the timing endpoint for the established model families. Newer
        # families still work through the standard single-voice MP3 endpoint.
        timing = payload['model_id'].startswith(('eleven_multilingual_', 'eleven_flash_', 'eleven_turbo_'))
        endpoint = f'/v1/text-to-speech/{voice_id}' + ('/with-timestamps' if timing else '')
        maximum = MAX_AUDIO_BYTES * 4 // 3 + 1024 * 1024 if timing else MAX_AUDIO_BYTES
        async with httpx.AsyncClient(base_url=API_URL, headers=self.headers,
                                     timeout=httpx.Timeout(30, connect=4)) as client:
            async with client.stream(
                'POST', endpoint, params={'output_format': 'mp3_44100_128'}, json=payload,
            ) as response:
                self._check(response, synthesis=True)
                content_type = response.headers.get('content-type', '')
                expected = 'application/json' if timing else 'audio/'
                if not content_type.startswith(expected):
                    raise ElevenLabsError('A ElevenLabs retornou um formato inesperado.', may_have_charged=True)
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    data.extend(chunk)
                    if len(data) > maximum:
                        raise ElevenLabsError('O áudio excedeu o tamanho permitido.', may_have_charged=True)
                cost = response.headers.get('character-cost', '')
                credits = int(cost) if cost.isascii() and cost.isdigit() and len(cost) <= 9 else None
                audio, alignment = _speech_body(data, timing)
                return Speech(audio, response.headers.get('request-id', '')[:160], credits, alignment)


def _speech_body(data, timing):
    if not timing:
        return bytes(data), {}
    try:
        decoded = json.loads(data)
        audio = base64.b64decode(decoded['audio_base64'], validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise ElevenLabsError('A ElevenLabs retornou um áudio inválido.', may_have_charged=True) from exc
    if not audio or len(audio) > MAX_AUDIO_BYTES:
        raise ElevenLabsError('O áudio está vazio ou excedeu o tamanho permitido.', may_have_charged=True)
    alignment = {}
    for key in ('alignment', 'normalized_alignment'):
        value = decoded.get(key)
        if not isinstance(value, dict):
            continue
        chars, starts, ends = (value.get(field) for field in (
            'characters', 'character_start_times_seconds', 'character_end_times_seconds',
        ))
        if (all(isinstance(items, list) for items in (chars, starts, ends))
                and 0 < len(chars) == len(starts) == len(ends) <= 20000
                and all(isinstance(char, str) and len(char) <= 10 for char in chars)
                and all(type(start) in (float, int) and type(end) in (float, int)
                        and 0 <= start <= end <= 3600 for start, end in zip(starts, ends))):
            alignment[key] = {
                'characters': chars, 'character_start_times_seconds': starts, 'character_end_times_seconds': ends,
            }
    return audio, alignment
