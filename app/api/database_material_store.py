"""将大作业附件永久存入 PostgreSQL，并按块读取与下载。"""

from __future__ import annotations

from typing import BinaryIO, Callable, Iterator
from urllib.parse import quote
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.engine import Engine

from app.api.materials import Assignment, FileType, MaterialDownload, UploadRequest, UploadTicket

SCHEMA = 'service_storage'
CHUNK_SIZE = 1024 * 1024


class DatabaseMaterialStore:
    """把材料元数据和原始字节写入项目管理的 PostgreSQL 表。"""

    supports_authenticated_streaming = True

    def __init__(self, engine_provider: Callable[[], Engine | None]):
        self._engine_provider = engine_provider

    def _engine(self) -> Engine:
        engine = self._engine_provider()
        if engine is None:
            raise HTTPException(503, '文件数据库暂不可用')
        return engine

    def issue(self, owner: Assignment, upload: UploadRequest) -> UploadTicket:
        """保存与账号、课程、作业绑定的待上传记录。"""
        key = str(uuid4())
        content_type = upload.contentType or 'application/octet-stream'
        try:
            with self._engine().begin() as connection:
                connection.execute(sa.text(f'''
                    insert into {SCHEMA}.homework_material
                        (object_key, owner_account_id, course_id, assignment_id, file_type,
                         original_name, content_type, expected_size, status)
                    values (:key, :account, :course, :assignment, :kind, :name, :content_type, :size, 'pending')
                '''), {
                    'key': key, 'account': owner.account, 'course': owner.course,
                    'assignment': owner.assignment, 'kind': upload.fileType,
                    'name': upload.fileName, 'content_type': content_type, 'size': upload.size,
                })
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '无法准备材料上传') from None
        return UploadTicket(
            uploadUrl=f'/api/v1/me/uploads/{key}',
            method='PUT',
            headers={'Content-Type': content_type},
            objectKey=key,
        )

    def expected_upload_size(self, account: str, key: str) -> int:
        """读取本人仍有效的一次性上传凭证，避免无效键先接收大请求体。"""
        try:
            with self._engine().connect() as connection:
                expected_size = connection.execute(sa.text(f'''
                    select expected_size from {SCHEMA}.homework_material
                    where object_key = :key and owner_account_id = :account and status = 'pending'
                '''), {'key': key, 'account': account}).scalar_one_or_none()
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '无法核对材料上传凭证') from None
        if expected_size is None:
            raise HTTPException(409, '上传凭证不存在、已使用或不属于当前账号')
        return expected_size

    def upload(self, account: str, key: str, source: BinaryIO) -> int:
        """在单个事务中分块写入原件，失败时不留下半份已完成文件。"""
        total = 0
        try:
            with self._engine().begin() as connection:
                expected_size = connection.execute(sa.text(f'''
                    select expected_size from {SCHEMA}.homework_material
                    where object_key = :key and owner_account_id = :account and status = 'pending'
                    for update
                '''), {'key': key, 'account': account}).scalar_one_or_none()
                if expected_size is None:
                    raise HTTPException(409, '上传凭证不存在、已使用或不属于当前账号')
                chunk_index = 0
                while chunk := source.read(CHUNK_SIZE):
                    if total + len(chunk) > expected_size:
                        raise HTTPException(400, '上传内容超过申报字节数')
                    connection.execute(sa.text(f'''
                        insert into {SCHEMA}.homework_material_chunk (object_key, chunk_index, payload)
                        values (:key, :chunk_index, :payload)
                    '''), {'key': key, 'chunk_index': chunk_index, 'payload': chunk})
                    total += len(chunk)
                    chunk_index += 1
                if total == 0:
                    raise HTTPException(400, '不能上传空文件')
                if total != expected_size:
                    raise HTTPException(400, '上传内容与申报字节数不一致')
                connection.execute(sa.text(f'''
                    update {SCHEMA}.homework_material
                    set byte_size = :size, status = 'uploaded', uploaded_at = clock_timestamp()
                    where object_key = :key and owner_account_id = :account and status = 'pending'
                '''), {'size': total, 'key': key, 'account': account})
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '材料保存失败，请重新上传') from None
        return total

    def uploaded_name(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """仅返回归属一致且完整提交的原始文件名。"""
        try:
            with self._engine().connect() as connection:
                return connection.execute(sa.text(f'''
                    select original_name from {SCHEMA}.homework_material
                    where object_key = :key and owner_account_id = :account and course_id = :course
                      and assignment_id = :assignment and file_type = :kind and status = 'uploaded'
                '''), {**vars(owner), 'key': key, 'kind': kind}).scalar_one_or_none()
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '无法核对材料文件') from None

    def download_url(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """返回由服务端再次鉴权的稳定本人下载路由。"""
        if self.uploaded_name(owner, kind, key) is None:
            return None
        return f'/api/v1/me/homework-materials/{quote(key, safe="")}'

    def open_for_account(self, account: str, key: str) -> MaterialDownload | None:
        """仅打开属于当前登录账号的完整原件。"""
        try:
            with self._engine().connect() as connection:
                row = connection.execute(sa.text(f'''
                    select owner_account_id, course_id, assignment_id, file_type
                    from {SCHEMA}.homework_material
                    where object_key = :key and owner_account_id = :account and status = 'uploaded'
                '''), {'key': key, 'account': account}).mappings().one_or_none()
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '材料读取暂不可用') from None
        if row is None:
            return None
        owner = Assignment(row['owner_account_id'], row['course_id'], row['assignment_id'])
        return self.open(owner, row['file_type'], key)

    def open(self, owner: Assignment, kind: FileType, key: str) -> MaterialDownload | None:
        """返回已核验原件的惰性数据库分块迭代器。"""
        try:
            with self._engine().connect() as connection:
                row = connection.execute(sa.text(f'''
                    select original_name, byte_size from {SCHEMA}.homework_material
                    where object_key = :key and owner_account_id = :account and course_id = :course
                      and assignment_id = :assignment and file_type = :kind and status = 'uploaded'
                '''), {**vars(owner), 'key': key, 'kind': kind}).mappings().one_or_none()
        except sa.exc.SQLAlchemyError:
            raise HTTPException(503, '材料读取暂不可用') from None
        if row is None:
            return None
        return MaterialDownload(
            file_name=row['original_name'], size=row['byte_size'], body=self._chunks(key)
        )

    def _chunks(self, key: str) -> Iterator[bytes]:
        """保持游标打开时逐块读取，不把整份附件装入应用内存。"""
        with self._engine().connect() as connection:
            rows = connection.execution_options(stream_results=True).execute(sa.text(f'''
                select payload from {SCHEMA}.homework_material_chunk
                where object_key = :key order by chunk_index
            '''), {'key': key}).yield_per(1)
            for row in rows:
                yield bytes(row.payload)
