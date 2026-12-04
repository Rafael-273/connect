"""Fenced receipts for small preview artifacts, never for arbitrary S3 objects."""
import hashlib
import json
from django.core.files.base import ContentFile
from django.db import transaction

MAX_BYTES = 32 * 1024 * 1024


def manifest_name(artifact):
    return f'external_media/artifact-receipts/{artifact.project_id}/{artifact.pk}/{artifact.lease}.json'


def digest_fileobj(stream):
    digest = hashlib.sha256()
    total = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        total += len(chunk)
        if total > MAX_BYTES:
            raise ValueError('Artifact exceeds recovery limit')
        digest.update(chunk)
    return digest.hexdigest(), total


def write_receipt(artifact, storage, name, digest, size):
    data = {'schema': 1, 'project': artifact.project_id, 'id': artifact.pk, 'key': artifact.key,
            'lease': artifact.lease, 'kind': artifact.kind, 'name': name, 'sha256': digest, 'size': size}
    target = manifest_name(artifact)
    saved = storage.save(target, ContentFile(json.dumps(data, sort_keys=True).encode()))
    if saved != target:
        raise ValueError('Receipt path conflict')


def recover_artifact(artifact):
    from website.models.external_media import ProjectPreviewArtifact
    if not artifact.lease or artifact.status not in {'PENDING', 'PROCESSING', 'ERROR'}:
        return False
    storage = artifact.file.storage
    path = manifest_name(artifact)
    if not storage.exists(path):
        return False
    with storage.open(path, 'rb') as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        return False
    data = json.loads(raw)
    expected = {'schema': 1, 'project': artifact.project_id, 'id': artifact.pk, 'key': artifact.key,
                'lease': artifact.lease, 'kind': artifact.kind}
    if any(data.get(k) != v for k, v in expected.items()):
        return False
    name = data.get('name', '')
    prefix = f'external_media/preview_artifacts/{artifact.project_id}/{artifact.key}'
    if not isinstance(name, str) or not name.startswith(prefix) or '/' in name[len(prefix):]:
        return False
    if type(data.get('size')) is not int or not 0 < data['size'] <= MAX_BYTES:
        return False
    if not storage.exists(name) or storage.size(name) != data['size']:
        return False
    with storage.open(name, 'rb') as stream:
        digest, size = digest_fileobj(stream)
    if digest != data.get('sha256') or size != data['size']:
        return False
    with transaction.atomic():
        changed = ProjectPreviewArtifact.objects.filter(pk=artifact.pk, project_id=artifact.project_id,
            key=artifact.key, lease=artifact.lease, status__in=['PENDING', 'PROCESSING', 'ERROR']).update(
                status='READY', file=name, error='')
    return bool(changed)
