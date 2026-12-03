"""S3/RustFS presigned URL adapter (boto3 executed in a thread)."""

from __future__ import annotations

import asyncio
import re

from tinysaas.infrastructure.s3 import S3Storage

_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f"\\/;]')


def _sanitize_download_name(name: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", name).strip()
    return cleaned[:200] or "download"


class S3ObjectStorage:
    """Adapter implementing :class:`ObjectStorage`."""

    def __init__(self, storage: S3Storage) -> None:
        self._storage = storage

    async def presign_put(
        self,
        *,
        key: str,
        content_type: str,
        expires_in: int,
        content_length: int | None = None,
    ) -> str:
        params: dict[str, object] = {
            "Bucket": self._storage.bucket,
            "Key": key,
            "ContentType": content_type,
        }
        if content_length is not None:
            params["ContentLength"] = content_length
        url = await asyncio.to_thread(
            self._storage.presign_client.generate_presigned_url,
            "put_object",
            Params=params,
            ExpiresIn=expires_in,
        )
        return str(url)

    async def presign_get(
        self, *, key: str, expires_in: int, download_name: str | None = None
    ) -> str:
        params: dict[str, str] = {"Bucket": self._storage.bucket, "Key": key}
        if download_name:
            safe_name = _sanitize_download_name(download_name)
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'
        url = await asyncio.to_thread(
            self._storage.presign_client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
        )
        return str(url)

    async def exists(self, *, key: str) -> bool:
        def _head() -> bool:
            try:
                self._storage.client.head_object(Bucket=self._storage.bucket, Key=key)
            except Exception:
                return False
            return True

        return await asyncio.to_thread(_head)
