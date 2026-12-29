"""Cloudflare R2 / S3-compatible asset storage helper."""
from __future__ import annotations

from pathlib import Path

import boto3

from src.core.config import get_settings


class AssetStorage:
    """Uploads rendered PNG/PDF/MP4 assets to Cloudflare R2 with zero egress fees."""

    def __init__(self) -> None:
        self.settings = get_settings()

    def is_configured(self) -> bool:
        return bool(
            self.settings.r2_endpoint_url
            and self.settings.r2_access_key_id
            and self.settings.r2_secret_access_key
        )

    def upload_file(self, local_path: str | Path, object_key: str, content_type: str) -> str:
        path = Path(local_path)
        if not self.is_configured():
            return str(path.resolve())

        client = boto3.client(
            "s3",
            endpoint_url=self.settings.r2_endpoint_url,
            aws_access_key_id=self.settings.r2_access_key_id,
            aws_secret_access_key=self.settings.r2_secret_access_key,
        )
        client.upload_file(
            str(path),
            self.settings.r2_bucket_name,
            object_key,
            ExtraArgs={"ContentType": content_type},
        )
        base = self.settings.r2_public_base_url.rstrip("/")
        return f"{base}/{object_key}" if base else f"{self.settings.r2_endpoint_url}/{self.settings.r2_bucket_name}/{object_key}"
