"""Detect transparent video and preserve its alpha in the editor proxy."""
import json

from django.conf import settings

from .ffmpeg_runner import FFmpegRunner


def video_alpha(runner, source):
    raw = runner.run([
        settings.FFPROBE_BINARY, '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=codec_name,pix_fmt:stream_tags=alpha_mode',
        '-of', 'json', FFmpegRunner.input_arg(source),
    ])
    stream = next(iter(json.loads(raw).get('streams', [])), {})
    pixel_format = stream.get('pix_fmt') or ''
    tagged = any(key.lower() == 'alpha_mode' and str(value) == '1' for key, value in stream.get('tags', {}).items())
    decoder = {'vp8': 'libvpx', 'vp9': 'libvpx-vp9'}.get(stream.get('codec_name')) if tagged else None
    return tagged or pixel_format.startswith(('yuva', 'gbrap', 'ya', 'rgba', 'bgra', 'argb', 'abgr')) or pixel_format == 'pal8', decoder


def encode_alpha_preview(runner, source, output, width, decoder=None):
    runner.run([
        settings.FFMPEG_BINARY, '-y', *(['-c:v', decoder] if decoder else []),
        '-i', FFmpegRunner.input_arg(source), '-map', '0:v:0', '-map', '0:a?',
        '-vf', f"scale=w='min(iw,{int(width)})':h=-2,setsar=1,fps=30", '-pix_fmt', 'yuva420p',
        '-c:v', 'libvpx-vp9', '-b:v', '0', '-crf', '28', '-deadline', 'realtime', '-cpu-used', '6',
        '-c:a', 'libopus', str(output),
    ])
