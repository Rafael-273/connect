import hashlib
import uuid
from unittest.mock import patch
from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone
from website.models.external_media import ProjectPreviewArtifact
from website.processing_costs.artifact_recovery import write_receipt, recover_artifact
from website.test_editor_persistence import EditorFixture


class ArtifactReceiptTests(EditorFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.artifact = ProjectPreviewArtifact.objects.create(project=self.project, key=uuid.uuid4().hex*2,
            kind='waveform', source={'name':'fixture'}, status='PROCESSING', lease=uuid.uuid4().hex,
            requested_at=timezone.now())
        self.storage = self.artifact.file.storage
        self.name = self.storage.save(f'external_media/preview_artifacts/{self.project.pk}/{self.artifact.key}.json', ContentFile(b'fixture'))
        write_receipt(self.artifact, self.storage, self.name, hashlib.sha256(b'fixture').hexdigest(), 7)

    def test_recover_once_without_processing(self):
        with patch('website.external_media.preview_artifacts.render_artifact') as render:
            self.assertTrue(recover_artifact(self.artifact))
            self.artifact.refresh_from_db()
            self.assertEqual(self.artifact.status, 'READY')
            self.assertEqual(self.artifact.file.name, self.name)
            self.assertFalse(recover_artifact(self.artifact))
        render.assert_not_called()

    def test_obsolete_token_does_not_publish(self):
        ProjectPreviewArtifact.objects.filter(pk=self.artifact.pk).update(lease='c'*32)
        self.assertFalse(recover_artifact(self.artifact))
        self.artifact.refresh_from_db()
        self.assertNotEqual(self.artifact.status, 'READY')

    def test_changed_bytes_do_not_publish(self):
        self.storage.delete(self.name)
        self.storage.save(self.name, ContentFile(b'altered'))
        self.assertFalse(recover_artifact(self.artifact))
        self.artifact.refresh_from_db()
        self.assertEqual(self.artifact.status, 'PROCESSING')
