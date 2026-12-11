import io
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

PNG = b"\x89PNG\r\n\x1a\n" + b"payload"


def upload(client: TestClient, data: bytes = PNG, headers: dict | None = None):
    return client.post(
        "/api/v1/attachments",
        files={"file": ("picture.png", data, "image/png")},
        headers=headers or {},
    )


def test_upload_download_and_delete(client: TestClient) -> None:
    response = upload(client)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["original_name"] == "picture.png"
    assert body["content_type"] == "image/png"
    assert body["size_bytes"] == len(PNG)
    assert body["download_url"].startswith("/api/v1/attachments/by-key/")

    download = client.get(f"/api/v1/attachments/{body['id']}")
    assert download.status_code == 200
    assert download.content == PNG
    assert "picture.png" in download.headers["content-disposition"]
    assert download.headers["x-content-type-options"] == "nosniff"

    deleted = client.delete(f"/api/v1/attachments/{body['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/attachments/{body['id']}").status_code == 404


def test_upload_rejects_mismatched_magic_bytes(client: TestClient) -> None:
    response = upload(client, data=b"not a png at all")
    assert response.status_code == 400, response.text


def test_upload_enforces_size_limit(client: TestClient) -> None:
    app = cast(FastAPI, client.app)
    original = app.state.settings
    app.state.settings = original.model_copy(update={"max_upload_bytes": 10})
    try:
        response = upload(client)
    finally:
        app.state.settings = original
    assert response.status_code == 413, response.text


def test_attachment_is_scoped_to_its_owner(
    client: TestClient, member_token: dict
) -> None:
    created = upload(client)
    assert created.status_code == 201
    attachment_id = created.json()["id"]

    forbidden = client.get(
        f"/api/v1/attachments/{attachment_id}", headers=member_token["headers"]
    )
    assert forbidden.status_code == 404


class FakeS3Client:
    def __init__(self, content: bytes = PNG, content_type: str = "image/png") -> None:
        self.content = content
        self.content_type = content_type
        self.deleted: list[str] = []

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://s3.example/{Params['Key']}?op={operation}"

    def head_object(self, Bucket, Key):
        return {
            "ContentLength": len(self.content),
            "ContentType": self.content_type,
        }

    def get_object(self, Bucket, Key, Range=None):
        return {"Body": io.BytesIO(self.content)}

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)


def _with_fake_s3(client: TestClient, fake: FakeS3Client):
    from app.services.storage import S3Storage

    app = cast(FastAPI, client.app)
    storage = object.__new__(S3Storage)
    storage.bucket = "bucket"
    storage.client = fake
    return app, storage


def _presign(client: TestClient, size: int = len(PNG)):
    return client.post(
        "/api/v1/attachments/presign",
        json={"filename": "photo.png", "content_type": "image/png", "size_bytes": size},
    )


def test_presign_and_complete_with_s3_storage(client: TestClient) -> None:
    app = cast(FastAPI, client.app)
    original = app.state.storage
    app, storage = _with_fake_s3(client, FakeS3Client())
    app.state.storage = storage
    try:
        presigned = _presign(client)
        assert presigned.status_code == 201, presigned.text
        assert presigned.json()["upload_url"].startswith("https://s3.example/")

        completed = client.post(
            f"/api/v1/attachments/{presigned.json()['attachment_id']}/complete"
        )
        assert completed.status_code == 200, completed.text
        assert completed.json()["status"] == "ready"
        assert completed.json()["size_bytes"] == len(PNG)

        again = client.post(
            f"/api/v1/attachments/{presigned.json()['attachment_id']}/complete"
        )
        assert again.status_code == 200
        assert again.json()["status"] == "ready"
    finally:
        app.state.storage = original


def test_complete_rejects_invalid_magic_and_deletes_object(client: TestClient) -> None:
    app = cast(FastAPI, client.app)
    original = app.state.storage
    fake = FakeS3Client(content=b"not a png at all")
    app, storage = _with_fake_s3(client, fake)
    app.state.storage = storage
    try:
        presigned = _presign(client, size=len(fake.content))
        assert presigned.status_code == 201
        attachment_id = presigned.json()["attachment_id"]

        rejected = client.post(f"/api/v1/attachments/{attachment_id}/complete")
        assert rejected.status_code == 400, rejected.text
        assert fake.deleted == [presigned.json()["key"]]

        metadata = client.get(f"/api/v1/attachments/{attachment_id}/metadata")
        assert metadata.json()["status"] == "rejected"
    finally:
        app.state.storage = original


def test_complete_rejects_size_mismatch(client: TestClient) -> None:
    app = cast(FastAPI, client.app)
    original = app.state.storage
    app, storage = _with_fake_s3(client, FakeS3Client())
    app.state.storage = storage
    try:
        presigned = _presign(client, size=len(PNG) + 1)
        rejected = client.post(
            f"/api/v1/attachments/{presigned.json()['attachment_id']}/complete"
        )
        assert rejected.status_code == 400
        assert "size" in rejected.text.lower()
    finally:
        app.state.storage = original
