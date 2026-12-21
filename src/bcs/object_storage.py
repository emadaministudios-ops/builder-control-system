"""Optional durable artifact storage using Cloudflare R2's S3-compatible API."""
from __future__ import annotations

import os
import re
from typing import Any


class R2ArtifactStore:
    """Upload immutable BCS project archives to a private R2 bucket."""

    def __init__(self, *, client: Any, bucket: str) -> None:
        if client is None or not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("An S3-compatible client and bucket are required.")
        self._client = client
        self._bucket = bucket.strip()

    @classmethod
    def from_environment(cls) -> "R2ArtifactStore | None":
        names = {
            "endpoint": "BCS_R2_ENDPOINT_URL",
            "bucket": "BCS_R2_BUCKET",
            "access_key": "BCS_R2_ACCESS_KEY_ID",
            "secret_key": "BCS_R2_SECRET_ACCESS_KEY",
        }
        values = {key: os.environ.get(name, "").strip() for key, name in names.items()}
        if not any(values.values()):
            return None
        missing = [names[key] for key, value in values.items() if not value]
        if missing:
            raise RuntimeError("Cloudflare R2 configuration is incomplete: " + ", ".join(missing))
        if not values["endpoint"].startswith("https://"):
            raise RuntimeError("BCS_R2_ENDPOINT_URL must use HTTPS.")
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise RuntimeError("Cloudflare R2 support requires boto3.") from exc
        client = boto3.client(
            "s3",
            endpoint_url=values["endpoint"],
            aws_access_key_id=values["access_key"],
            aws_secret_access_key=values["secret_key"],
            region_name=os.environ.get("BCS_R2_REGION", "auto").strip() or "auto",
            config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
        )
        return cls(client=client, bucket=values["bucket"])

    def put_bytes(
        self, *, key: str, content: bytes, content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> str:
        if not isinstance(key, str) or not key or key.startswith("/"):
            raise ValueError("Artifact key must be a non-empty relative object key.")
        if any(part in {"", ".", ".."} for part in key.split("/")):
            raise ValueError("Artifact key contains an unsafe path segment.")
        if not isinstance(content, bytes) or not isinstance(content_type, str) or not content_type:
            raise TypeError("Artifact content must be bytes and content type must be text.")
        safe_metadata = {}
        for name, value in (metadata or {}).items():
            if not re.fullmatch(r"[a-z0-9-]{1,64}", name) or not isinstance(value, str):
                raise ValueError("Artifact metadata is invalid.")
            safe_metadata[name] = value[:512]
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            Metadata=safe_metadata,
        )
        return key

    def get_bytes(self, *, key: str) -> bytes | None:
        if not isinstance(key, str) or not key or key.startswith("/"):
            raise ValueError("Artifact key must be a non-empty relative object key.")
        if any(part in {"", ".", ".."} for part in key.split("/")):
            raise ValueError("Artifact key contains an unsafe path segment.")
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            response_metadata = getattr(exc, "response", {})
            error = response_metadata.get("Error", {}) if isinstance(response_metadata, dict) else {}
            code = str(error.get("Code", "")) if isinstance(error, dict) else ""
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        body = response.get("Body")
        if body is None:
            raise RuntimeError("Object storage returned an empty artifact response.")
        try:
            content = body.read()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if not isinstance(content, bytes):
            raise RuntimeError("Object storage returned invalid artifact content.")
        return content
