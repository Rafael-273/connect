# A versão fixa 3.10.5 usava Debian Bullseye, cujos pacotes de segurança já
# não estão mais disponíveis de forma consistente. Bookworm mantém o FFmpeg
# instalável também em imagens ARM64.
FROM python:3.10-slim-bookworm AS base

# Unbuffered stdout/stderr is required so log lines reach the platform's log
# collector as they happen. Without this, Python block-buffers stdout when it
# isn't attached to a TTY (e.g. inside a container), so `logger.info(...)` /
# `print(...)` calls can sit in memory for hours and never appear in the
# Render Workflow log viewer if the process gets killed by a timeout before
# the buffer flushes.
ENV PYTHONUNBUFFERED=1

EXPOSE 8000
WORKDIR /usr/src/platform

# HTTPS avoids corrupted/stale package responses from HTTP intermediary caches.
# Bound retries and timeouts so network failures do not stall a build indefinitely.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    rm -rf /var/lib/apt/lists/* && \
    timeout 600 apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=1 -o Acquire::https::Timeout=15 -o Acquire::https::No-Cache=true update && \
    timeout 600 apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=1 -o Acquire::https::Timeout=15 -o Acquire::https::No-Cache=true install -y --no-install-recommends ffmpeg fontconfig && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# yt-dlp's YouTube extractor requires a supported JavaScript runtime.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node

COPY requirements.txt /usr/src/platform/
    
RUN python -m pip install --no-cache-dir --retries 10 --timeout 120 \
    --index-url https://pypi.org/simple -r requirements.txt

# Criar diretório de mídia e garantir permissões
RUN mkdir -p /usr/src/platform/media && \
    chmod -R 755 /usr/src/platform/media

FROM base AS web

CMD gunicorn --bind 0.0.0.0:8000 --reload --timeout 1800 --graceful-timeout 30 connect.wsgi:application

FROM base AS media-worker

COPY requirements-diarization.txt /usr/src/platform/

RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --timeout 30 --retries 3 \
    --index-url https://pypi.org/simple -r requirements-diarization.txt

# Local Compose worker only. The Render target above retains its existing image.
FROM media-worker AS local-segmentation-worker
ADD --checksum=sha256:191ac9529ae506ee0beefa6b2c945a172dab9d07d1e802a290a4e4038226658b https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_segmenter/float16/1/selfie_segmenter.tflite /opt/models/selfie_segmenter.tflite
RUN python -m pip install --no-cache-dir --timeout 30 --retries 3 ai-edge-litert==1.4.0

# Default target for Render Workflows. Docker Compose continues to select the
# explicit ``web`` and ``media-worker`` targets above for local development.
FROM media-worker AS render-workflow

# Render Workflows currently expose about 2 GB of ephemeral scratch. Keep a
# safety reserve while allowing the streaming estimate to pass the disk guard.
ENV MEDIA_ROOT=/tmp/media \
    EXTERNAL_MEDIA_WORKSPACE_ROOT=/tmp/media-jobs \
    EXTERNAL_MEDIA_WORKSPACE_MIN_FREE_GB=0.25

COPY . /usr/src/platform/

# The model is immutable and installed once per image build.
ADD --checksum=sha256:191ac9529ae506ee0beefa6b2c945a172dab9d07d1e802a290a4e4038226658b https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_segmenter/float16/1/selfie_segmenter.tflite /opt/models/selfie_segmenter.tflite
RUN python -m pip install --no-cache-dir --timeout 30 --retries 3 ai-edge-litert==1.4.0


# FSRCNN x2 (Apache-2.0). Reuse OpenCV DNN, with super-resolution graph support.
ADD --checksum=sha256:366b33f0084c7b3f2bf6724f0a2c77bca94fcec9d7b6d72389d330073b380d5c https://raw.githubusercontent.com/Saafke/FSRCNN_Tensorflow/6a4812c4ef1c4f5947d79beafa32a05a6eb4a94d/models/FSRCNN_x2.pb /opt/models/FSRCNN_x2.pb
ADD --checksum=sha256:c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4 https://raw.githubusercontent.com/Saafke/FSRCNN_Tensorflow/6a4812c4ef1c4f5947d79beafa32a05a6eb4a94d/LICENSE /opt/models/FSRCNN-LICENSE
RUN python -m pip uninstall -y opencv-python-headless && \
    python -m pip install --no-cache-dir --timeout 30 --retries 3 opencv-contrib-python-headless==4.10.0.84
