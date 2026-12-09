"""Validate and minimize extractor metadata before it reaches the editor."""

import math

from .youtube_urls import InvalidYouTubeURL


class InvalidYouTubeMedia(ValueError):
    pass


def validate_metadata(info, video_id, max_duration_seconds):
    if not isinstance(info, dict) or info.get('id') != video_id:
        raise InvalidYouTubeMedia('Não foi possível consultar este vídeo.')
    if info.get('_type') in {'playlist', 'multi_video'} or info.get('entries') is not None:
        raise InvalidYouTubeMedia('Playlists não são aceitas.')
    if info.get('is_live') or info.get('live_status') in {'is_live', 'is_upcoming', 'post_live'}:
        raise InvalidYouTubeMedia('Transmissões ao vivo não podem ser importadas.')
    if info.get('availability') in {'private', 'premium_only', 'subscriber_only', 'needs_auth'}:
        raise InvalidYouTubeMedia('Este vídeo está privado ou tem acesso restrito.')
    try:
        duration = float(info.get('duration'))
    except (TypeError, ValueError) as exc:
        raise InvalidYouTubeMedia('A duração deste vídeo não está disponível.') from exc
    if not math.isfinite(duration) or duration <= 0 or duration > max_duration_seconds:
        raise InvalidYouTubeMedia('A duração do vídeo excede o limite permitido ou é inválida.')
    # Never forward provider-controlled URLs to the browser or a download
    # endpoint. The thumbnail host and path are derived solely from the ID.
    if not isinstance(video_id, str) or len(video_id) != 11 or any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-' for c in video_id):
        raise InvalidYouTubeURL('Identificador de vídeo inválido.')
    return {
        'id': video_id,
        'title': str(info.get('title') or 'Vídeo sem título')[:200],
        'channel': str(info.get('channel') or info.get('uploader') or '')[:200],
        'duration_seconds': duration,
        'thumbnail': f'https://i.ytimg.com/vi/{video_id}/mqdefault.jpg',
    }
