"""Canonicalize a single YouTube video before any network access."""

import re
from urllib.parse import parse_qs, urlsplit


class InvalidYouTubeURL(ValueError):
    pass


def canonical_video_url(value):
    """Return (video ID, canonical URL); never follow an untrusted URL."""
    if not isinstance(value, str) or len(value) > 2048:
        raise InvalidYouTubeURL('Informe um link válido do YouTube.')
    try:
        parts = urlsplit(value.strip())
        if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
            raise ValueError
        host = (parts.hostname or '').lower()
        query = parse_qs(parts.query, keep_blank_values=True)
    except ValueError as error:
        raise InvalidYouTubeURL('Informe um link válido do YouTube.') from error
    if 'list' in query:
        raise InvalidYouTubeURL('Links de playlists não são aceitos.')
    path = parts.path.strip('/').split('/')
    video_id = ''
    if host == 'youtu.be' and len(path) == 1:
        video_id = path[0]
    elif host in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}:
        if path == ['watch'] and len(query.get('v', [])) == 1:
            video_id = query['v'][0]
        elif len(path) == 2 and path[0] in {'shorts', 'embed', 'live'}:
            video_id = path[1]
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
        raise InvalidYouTubeURL('Informe um link válido de um vídeo do YouTube.')
    return video_id, f'https://www.youtube.com/watch?v={video_id}'
