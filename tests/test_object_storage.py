"""Cloud object-storage adapter tests."""
import os
from io import BytesIO
import unittest
from unittest.mock import patch

from bcs.object_storage import R2ArtifactStore


class FakeS3Client:
    def __init__(self):
        self.calls = []

    def put_object(self, **kwargs):
        self.calls.append(kwargs)

    def get_object(self, **kwargs):
        self.get_call = kwargs
        return {"Body": BytesIO(b"stored-zip")}


class R2ArtifactStoreTests(unittest.TestCase):
    def test_uploads_immutable_archive_with_metadata(self):
        client = FakeS3Client()
        store = R2ArtifactStore(client=client, bucket="bcs-artifacts")
        key = store.put_bytes(
            key="integrations/demo/abc123.zip",
            content=b"zip-bytes",
            content_type="application/zip",
            metadata={"commit-sha": "abc123"},
        )
        self.assertEqual(key, "integrations/demo/abc123.zip")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]["Bucket"], "bcs-artifacts")
        self.assertEqual(client.calls[0]["Body"], b"zip-bytes")
        self.assertEqual(client.calls[0]["Metadata"], {"commit-sha": "abc123"})

    def test_reads_existing_archive_bytes(self):
        client = FakeS3Client()
        store = R2ArtifactStore(client=client, bucket="bcs-artifacts")
        self.assertEqual(store.get_bytes(key="integrations/demo/rev.zip"), b"stored-zip")
        self.assertEqual(client.get_call["Key"], "integrations/demo/rev.zip")

    def test_rejects_unsafe_object_keys(self):
        store = R2ArtifactStore(client=FakeS3Client(), bucket="bcs-artifacts")
        for key in ("../secret", "/absolute", "a//b", "a/./b"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    store.put_bytes(key=key, content=b"x", content_type="application/zip")

    def test_rejects_invalid_metadata(self):
        store = R2ArtifactStore(client=FakeS3Client(), bucket="bcs-artifacts")
        with self.assertRaises(ValueError):
            store.put_bytes(
                key="artifact.zip", content=b"x", content_type="application/zip",
                metadata={"Bad Header": "value"},
            )

    def test_no_environment_configuration_disables_optional_storage(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(R2ArtifactStore.from_environment())

    def test_partial_environment_configuration_fails_closed(self):
        with patch.dict(os.environ, {"BCS_R2_BUCKET": "bcs-artifacts"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "configuration is incomplete"):
                R2ArtifactStore.from_environment()


if __name__ == "__main__":
    unittest.main()
