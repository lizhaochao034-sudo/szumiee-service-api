"""定义大作业材料上传、数据库存储和授权下载的接口边界。"""

from dataclasses import dataclass
from typing import BinaryIO, Iterator, Literal, Protocol
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

FileType = Literal['ppt', 'video']
SLIDE_TYPES = {
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'pdf': 'application/pdf',
}


class UploadRequest(BaseModel):
    """申请上传单个本人作业材料，不限制演示视频类型或大小。"""

    model_config = ConfigDict(extra='forbid')
    purpose: Literal['homework-material']
    courseId: str = Field(min_length=1)
    assignmentId: str = Field(min_length=1)
    draftScope: str = Field(min_length=1)
    previousId: str | None = Field(default=None, pattern=r'\S', description='仅重提时传本人当前退回的申请编号')
    fileType: FileType
    fileName: str = Field(min_length=1)
    contentType: str | None = Field(default=None, max_length=255)
    size: int = Field(
        gt=0,
        le=9_223_372_036_854_775_807,
        description='文件字节数，仅用于上传完整性校验，不设业务大小上限',
    )

    def check_file(self) -> None:
        """限制路径注入并仅校验汇报文件格式，视频类型不设白名单。"""
        stem, _, suffix = self.fileName.rpartition('.')
        if any(char in '/\\' or not char.isprintable() for char in self.fileName):
            raise HTTPException(400, '文件名包含不支持的字符')
        if self.fileType == 'ppt':
            expected_type = SLIDE_TYPES.get(suffix.lower()) if stem.strip() else None
            matches = expected_type is not None and (
                self.contentType is None or self.contentType.lower() == expected_type
            )
            if not matches:
                raise HTTPException(400, '汇报文件仅支持 PPT、PPTX 或 PDF')


class UploadTicket(BaseModel):
    uploadUrl: str
    method: Literal['PUT']
    headers: dict[str, str]
    objectKey: str


@dataclass(frozen=True)
class MaterialDownload:
    """一次授权读取的原件名称、字节数及惰性分块内容。"""

    file_name: str
    size: int
    body: Iterator[bytes]


class Attachment(BaseModel):
    objectKey: str
    fileName: str
    downloadUrl: str | None


@dataclass(frozen=True)
class Assignment:
    """从当前身份和已核对的课程作业生成文件归属。"""

    account: str
    course: str
    assignment: str


class MaterialStore(Protocol):
    """由应用注入材料存储服务。"""

    def issue(self, owner: Assignment, upload: UploadRequest) -> UploadTicket:
        """持久化待上传元数据并生成本人同源上传地址。"""
        ...

    def expected_upload_size(self, account: str, key: str) -> int:
        """仅为凭证所属账号读取待上传文件的声明字节数。"""
        ...

    def upload(self, account: str, key: str, source: BinaryIO) -> int:
        """校验声明字节数后流式保存完整文件，并返回实测字节数。"""
        ...

    def uploaded_name(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """仅在已完整上传且归属、用途相符时返回已核实的原名。"""
        ...

    def download_url(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """返回需要重新鉴权的稳定下载路由，不可读时返回空。"""
        ...

    def open_for_account(self, account: str, key: str) -> MaterialDownload | None:
        """仅为原件所有者打开文件流。"""
        ...

    def open(self, owner: Assignment, kind: FileType, key: str) -> MaterialDownload | None:
        """按已核验的作业归属打开文件流。"""
        ...


def material_response(material: MaterialDownload) -> StreamingResponse:
    """以附件形式分块响应文件，避免将完整视频读入内存。"""
    encoded_name = quote(material.file_name, safe='')
    return StreamingResponse(
        material.body,
        media_type='application/octet-stream',
        headers={
            'Cache-Control': 'private, no-store',
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_name}",
            'Content-Length': str(material.size),
            'X-Content-Type-Options': 'nosniff',
        },
    )
