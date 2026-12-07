import re
from io import BytesIO
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from gridfs import GridFSBucket
from gridfs.errors import NoFile
from pymongo.database import Database

from app.core.config import settings

_GRIDFS_URL = re.compile(r"^gridfs://[^/]+/([0-9a-fA-F]{24})$")


class DocumentFileStore:
    def __init__(self, database: Database) -> None:
        self.bucket_name = settings.gridfs_bucket_name
        self.bucket = GridFSBucket(database, bucket_name=self.bucket_name)

    def put(
        self,
        data: bytes,
        filename: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> ObjectId:
        return self.bucket.upload_from_stream(
            filename, BytesIO(data), metadata=metadata or {}
        )

    def make_url(self, file_id: ObjectId | str) -> str:
        return f"gridfs://{self.bucket_name}/{ObjectId(str(file_id))}"

    @staticmethod
    def file_id(file_info: dict[str, Any] | None) -> ObjectId | None:
        info = file_info or {}
        value = info.get("gridfs_id") or info.get("gridfsId")
        if value:
            try:
                return ObjectId(str(value))
            except (InvalidId, TypeError, ValueError):
                pass

        file_url = info.get("file_url") or info.get("fileUrl")
        match = _GRIDFS_URL.fullmatch(str(file_url or "").strip())
        return ObjectId(match.group(1)) if match else None

    def read(
        self, file_id: ObjectId | str | None
    ) -> tuple[bytes, dict[str, Any]] | None:
        if file_id is None:
            return None
        try:
            download = self.bucket.open_download_stream(ObjectId(str(file_id)))
        except (NoFile, InvalidId, TypeError, ValueError):
            return None
        try:
            return download.read(), dict(download.metadata or {})
        finally:
            download.close()

    def find_one(self, query: dict[str, Any]) -> ObjectId | None:
        cursor = self.bucket.find(query).sort("uploadDate", -1).limit(1)
        try:
            return next(cursor)._id
        except StopIteration:
            return None

    def delete(self, file_id: ObjectId | str) -> None:
        self.bucket.delete(ObjectId(str(file_id)))

    def delete_many(self, query: dict[str, Any]) -> None:
        for grid_file in self.bucket.find(query):
            try:
                self.bucket.delete(grid_file._id)
            except NoFile:
                continue
