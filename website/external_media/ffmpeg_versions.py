"""Local binary versions, without assuming the web and worker hosts match."""
import subprocess
from functools import lru_cache

from django.conf import settings


@lru_cache(maxsize=8)
def _first_line(binary):
    try:
        result = subprocess.run([binary, '-version'], capture_output=True, text=True, timeout=5, check=True)
        return result.stdout.splitlines()[0][:240]
    except (OSError, subprocess.SubprocessError, IndexError):
        return 'indisponível'


def local_ffmpeg_versions():
    return {'ffmpeg': _first_line(settings.FFMPEG_BINARY), 'ffprobe': _first_line(settings.FFPROBE_BINARY)}
