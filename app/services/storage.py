import codecs
import hashlib
import os
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

import anyio

from app.core.config import Settings
from app.core.exceptions import BadRequestError, PayloadTooLargeError

MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "application/pdf": (b"%PDF-",),
    "image/webp": (b"RIFF",),
}


def has_magic(content_type: str | None) -> bool:
    return content_type in MAGIC


def matches_magic(content_type: str | None, head: bytes) -> bool:
    prefixes = MAGIC.get(content_type or "")
    if prefixes is None:
        return False
    if not any(head.startswith(prefix) for prefix in prefixes):
        return False
    if content_type == "image/webp":
        return head[8:12] == b"WEBP"
    return True


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    checksum: str
    head: bytes


class Storage(Protocol):
    async def save(
        self, upload: AsyncIterator[bytes], key: str, max_bytes: int
    ) -> StoredObject: ...

    def open(self, key: str) -> AsyncIterator[bytes]: ...

    def iter_lines(self, key: str) -> AsyncIterator[str]: ...

    async def delete(self, key: str) -> None: ...

    async def read_prefix(self, key: str, size: int) -> bytes: ...

    async def checksum(self, key: str) -> str: ...

    async def list_keys(self, prefix: str = "") -> list[str]: ...

    async def modified_at(self, key: str) -> "datetime": ...

    def download_url(self, key: str, expires_in: int) -> str: ...

    def path_for(self, key: str) -> Path: ...


def _decode_lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    return _line_iterator(chunks)


async def _line_iterator(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    buffer = ""
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            yield line.rstrip("\r")
    buffer += decoder.decode(b"", final=True)
    if buffer:
        yield buffer.rstrip("\r")


class LocalStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    async def save(
        self, upload: AsyncIterator[bytes], key: str, max_bytes: int
    ) -> StoredObject:
        target = self.root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        digest = hashlib.sha256()
        size = 0
        head = b""
        try:
            with tmp.open("wb") as out:
                async for chunk in upload:
                    if not head:
                        head = chunk[:16]
                    size += len(chunk)
                    if size > max_bytes:
                        raise PayloadTooLargeError(f"File exceeds {max_bytes} bytes")
                    digest.update(chunk)
                    await anyio.to_thread.run_sync(out.write, chunk)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return StoredObject(key=key, size=size, checksum=digest.hexdigest(), head=head)

    async def open(self, key: str) -> AsyncIterator[bytes]:
        path = self.root / key
        if not path.is_file():
            raise FileNotFoundError(key)
        with path.open("rb") as handle:
            while chunk := await anyio.to_thread.run_sync(handle.read, 64 * 1024):
                yield chunk

    async def iter_lines(self, key: str) -> AsyncIterator[str]:
        async for line in _line_iterator(self.open(key)):
            yield line

    async def delete(self, key: str) -> None:
        await anyio.to_thread.run_sync((self.root / key).unlink, True)

    async def read_prefix(self, key: str, size: int) -> bytes:
        path = self.root / key
        if not path.is_file():
            raise FileNotFoundError(key)
        with path.open("rb") as handle:
            return await anyio.to_thread.run_sync(handle.read, size)

    async def checksum(self, key: str) -> str:
        digest = hashlib.sha256()
        async for chunk in self.open(key):
            digest.update(chunk)
        return digest.hexdigest()

    async def modified_at(self, key: str) -> datetime:
        path = self.root / key
        stat = await anyio.to_thread.run_sync(path.stat)
        return datetime.fromtimestamp(stat.st_mtime, UTC)

    async def list_keys(self, prefix: str = "") -> list[str]:
        def scan() -> list[str]:
            base = self.root / prefix
            if not base.exists():
                return []
            return sorted(
                str(path.relative_to(self.root)).replace(os.sep, "/")
                for path in base.rglob("*")
                if path.is_file()
            )

        return await anyio.to_thread.run_sync(scan)

    def download_url(self, key: str, expires_in: int) -> str:
        return f"/api/v1/attachments/by-key/{key}"

    def path_for(self, key: str) -> Path:
        return self.root / key


class S3Storage:
    def __init__(self, settings: Settings) -> None:
        if not settings.s3_bucket:
            raise ValueError("S3_BUCKET is required when STORAGE_BACKEND=s3")
        import boto3  # type: ignore[import-untyped]
        from botocore.config import Config  # type: ignore[import-untyped]

        self.bucket = settings.s3_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=(
                settings.s3_secret_key.get_secret_value()
                if settings.s3_secret_key
                else None
            ),
            config=Config(signature_version="s3v4"),
        )

    async def save(
        self, upload: AsyncIterator[bytes], key: str, max_bytes: int
    ) -> StoredObject:
        digest = hashlib.sha256()
        size = 0
        head = b""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                async for chunk in upload:
                    if not head:
                        head = chunk[:16]
                    size += len(chunk)
                    if size > max_bytes:
                        raise PayloadTooLargeError(f"File exceeds {max_bytes} bytes")
                    digest.update(chunk)
                    await anyio.to_thread.run_sync(tmp.write, chunk)
                await anyio.to_thread.run_sync(
                    self.client.upload_file, str(tmp_path), self.bucket, key
                )
            finally:
                tmp_path.unlink(missing_ok=True)
        return StoredObject(key=key, size=size, checksum=digest.hexdigest(), head=head)

    async def open(self, key: str) -> AsyncIterator[bytes]:
        response = await anyio.to_thread.run_sync(
            lambda: self.client.get_object(Bucket=self.bucket, Key=key)
        )
        body = response["Body"]
        while True:
            chunk = await anyio.to_thread.run_sync(body.read, 64 * 1024)
            if not chunk:
                break
            yield cast(bytes, chunk)

    async def iter_lines(self, key: str) -> AsyncIterator[str]:
        async for line in _line_iterator(self.open(key)):
            yield line

    async def delete(self, key: str) -> None:
        await anyio.to_thread.run_sync(
            lambda: self.client.delete_object(Bucket=self.bucket, Key=key)
        )

    async def read_prefix(self, key: str, size: int) -> bytes:
        def read() -> bytes:
            response = self.client.get_object(
                Bucket=self.bucket, Key=key, Range=f"bytes=0-{size - 1}"
            )
            return cast(bytes, response["Body"].read())

        return await anyio.to_thread.run_sync(read)

    async def checksum(self, key: str) -> str:
        digest = hashlib.sha256()
        async for chunk in self.open(key):
            digest.update(chunk)
        return digest.hexdigest()

    async def modified_at(self, key: str) -> datetime:
        info = await anyio.to_thread.run_sync(
            lambda: self.client.head_object(Bucket=self.bucket, Key=key)
        )
        return cast(datetime, info["LastModified"])

    async def list_keys(self, prefix: str = "") -> list[str]:
        def scan() -> list[str]:
            keys: list[str] = []
            token: str | None = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                response = self.client.list_objects_v2(**kwargs)
                keys.extend(item["Key"] for item in response.get("Contents", []))
                if not response.get("IsTruncated"):
                    return keys
                token = response.get("NextContinuationToken")

        return await anyio.to_thread.run_sync(scan)

    def upload_url(self, key: str, content_type: str, expires_in: int) -> str:
        return self.client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=expires_in,
        )

    def download_url(self, key: str, expires_in: int) -> str:
        return self.client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_in,
        )

    def head(self, key: str) -> dict:
        return self.client.head_object(Bucket=self.bucket, Key=key)

    def path_for(self, key: str) -> Path:
        raise NotImplementedError("S3 objects do not have a local path")


def build_storage(settings: Settings) -> Storage:
    if settings.storage_backend == "s3":
        return S3Storage(settings)
    return LocalStorage(Path(settings.storage_dir))


def safe_download_name(name: str) -> str:
    cleaned = "".join(ch for ch in name if ch not in '\\/:*?"<>|' and ord(ch) >= 32)
    cleaned = cleaned.strip().replace("..", "_")
    if not cleaned:
        return "download"
    return cleaned[:120]


def ensure_upload_type(content_type: str | None, allowed: list[str]) -> None:
    if content_type not in allowed:
        raise BadRequestError("Unsupported file type")
