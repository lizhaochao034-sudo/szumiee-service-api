"""定义大作业直传与存储适配边界，文件字节不经过平台接口。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

FileType = Literal['ppt', 'video']
SLIDE_TYPES = {
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'pdf': 'application/pdf',
}


class UploadRequest(BaseModel):
    """申请单个文件的直传地址；正式视频格式和大小策略待 N52 确认。"""

    model_config = ConfigDict(extra='forbid')
    purpose: Literal['homework-material']
    courseId: str = Field(min_length=1)
    assignmentId: str = Field(min_length=1)
    draftScope: str = Field(min_length=1)
    previousId: str | None = Field(default=None, pattern=r'\S', description='仅重提时传本人当前退回的申请编号')
    fileType: FileType
    fileName: str = Field(min_length=1, max_length=120)
    contentType: str = Field(pattern=r'^[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+$')
    size: int = Field(strict=True, gt=0)

    def check_file(self) -> None:
        """核对原名、扩展名和声明的媒体类型，不替代文件内容校验。"""
        stem, _, suffix = self.fileName.rpartition('.')
        if not stem.strip() or not suffix.strip() or any(char in '/\\' or not char.isprintable()
                                                       for char in self.fileName):
            raise HTTPException(400, '请使用带扩展名的文件名')
        if self.fileType == 'ppt':
            matches = SLIDE_TYPES.get(suffix.lower()) == self.contentType.lower()
        else:
            matches = self.contentType.lower().startswith('video/')
        if not matches:
            raise HTTPException(400, '所选文件与材料类型不符')


class UploadTicket(BaseModel):
    uploadUrl: str
    method: Literal['PUT']
    headers: dict[str, str]
    objectKey: str
    expiresAt: datetime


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
    """由应用注入存储服务，未接入时仍可读写仓库链接。"""

    def issue(self, owner: Assignment, upload: UploadRequest) -> UploadTicket:
        """生成新对象的单次直传地址和所需请求头。"""
        ...

    def uploaded_name(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """仅在已完整上传且归属、用途相符时返回已核实的原名。"""
        ...

    def download_url(self, owner: Assignment, kind: FileType, key: str) -> str | None:
        """对当前可访问的文件生成临时下载地址，不可读时返回空。"""
        ...
