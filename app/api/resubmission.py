"""复核本人被退回的申请，在同一条提交记录上更新材料并恢复待审。"""

from contextlib import contextmanager
from typing import Literal, Protocol

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app.api.auth import AuthRoute, check_origin
from app.api.homework import Draft, DraftResult, SaveDraft, SubmitHomework, _attachment, check_submission_ready
from app.api.homework import rejected_submission
from app.api.learning import _lock_progress, current_account
from app.api.learning_models import ProgressError
from app.api.materials import Assignment, MaterialStore
from app.core import accounts

router = APIRouter(
    prefix='/api/v1/me/homework-submissions', tags=['homework'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 409, 422, 503)},
)


class Resubmission(SubmitHomework):
    """提交本人确认的完整材料选择，复用旧件也须指明原对象键。"""

    draftScope: str = Field(pattern=r'\S')
    courseId: str = Field(pattern=r'\S')
    assignmentId: str = Field(pattern=r'\S')
    requestKey: str = Field(pattern=r'\S')
    pptKey: str = Field(pattern=r'\S')
    videoKey: str = Field(pattern=r'\S')
    repoUrl: str

    @field_validator('repoUrl')
    @classmethod
    def validate_repo(cls, value: str) -> str:
        """与首次提交共用仓库地址校验，重提不允许清空。"""
        return SaveDraft.validate_repository(value)


class RoundDraft(SaveDraft):
    """保存重提草稿必须回传打开时的版本，避免旧窗口覆盖新选择。"""

    expectedUpdatedAt: AwareDatetime


class RoundReceipt(BaseModel):
    """同记录重新送审的原始回执，编号与原申请相同，当前状态另行回读。"""

    id: str = Field(pattern=r'\S')
    previousId: str = Field(pattern=r'\S')
    submittedAt: AwareDatetime
    status: Literal['review']


class RoundStore(Protocol):
    """同一事务连接上的重提存储；真实账号库原地更新原提交记录。"""

    def draft(self, connection, owner: Assignment, previous: str):
        """读取独立草稿，未保存时由调用方回退到原申请。"""
        ...

    def save(self, connection, owner: Assignment, previous: str, materials: dict):
        """只保存本人当次重提的材料选择，返回新版本。"""
        ...

    def find(self, connection, account: str, key: str) -> tuple[Resubmission, RoundReceipt] | None:
        """按账号及操作键查首次请求和回执，未办理时返回空。"""
        ...

    def history(self, connection, owner: Assignment, submissions: set[str]) -> list[str] | None:
        """只在完整且唯一的本人同作业单链可验证时返回从旧到新的申请编号。"""
        ...

    def create(self, connection, owner: Assignment, previous: str, body: Resubmission,
               materials: dict) -> RoundReceipt:
        """更新原申请为待审并记录首次回执，不得新建提交编号或版本历史。"""
        ...


def _selection(connection, owner: Assignment, previous: str, rounds: RoundStore, version=None):
    """读取本人草稿或原轮材料，保存和送审都复核同一版本。"""
    original = rejected_submission(connection, owner, previous)
    row = rounds.draft(connection, owner, previous) or original
    if version is not None and row['saved_at'] != version:
        raise HTTPException(409, '重提草稿已更新，请重新打开')
    return row


def _draft(connection, owner: Assignment, previous: str, rounds: RoundStore,
           store: MaterialStore, changes: RoundDraft | None = None) -> DraftResult:
    """单独保存替换项，重开时重新为当前可用文件签发下载地址。"""
    _lock_progress(connection, owner.account)
    row = _selection(connection, owner, previous, rounds, changes.expectedUpdatedAt if changes else None)
    if changes:
        materials = {'repository_url': changes.repoUrl}
        for kind, key in [('ppt', changes.pptKey), ('video', changes.videoKey)]:
            if key is not None:
                name = store.uploaded_name(owner, kind, key)
                if not name:
                    raise HTTPException(409, '文件尚未上传完成或与当前作业不符')
            else:
                key = row[f'{kind}_oss_key']
                name = row[f'{kind}_original_name']
            materials[f'{kind}_oss_key'] = key
            materials[f'{kind}_original_name'] = name
        row = rounds.save(connection, owner, previous, materials)
    draft = Draft(courseId=owner.course, assignmentId=owner.assignment, updatedAt=row['saved_at'],
                  repoUrl=row['repository_url'], ppt=_attachment(store, owner, 'ppt', row),
                  video=_attachment(store, owner, 'video', row))
    return DraftResult(draftScope=owner.account, uploadsEnabled=True, draft=draft)


def resubmit(connection, account: str, previous: str, body: Resubmission,
             store: MaterialStore | None, rounds: RoundStore | None) -> RoundReceipt:
    """在本人当前退回的原申请上重新送审，同键同内容只回读首次办理结果。

    Args:
        connection: 外层已开启事务的连接，调用方负责提交或回滚。
        account: 从登录态读取的账号。
        previous: 打开表单时的原申请编号。
        body: 本次操作标识、作业分区和全部材料选择。
        store: 确认原件已完整上传、归属正确的存储服务。
        rounds: 在同一事务中原地更新原申请并保存首次回执的重提存储。

    Returns:
        首次送审回执，不随此后的审核和排期变化。

    Raises:
        HTTPException: 换号、原申请失效、材料或必做不符、操作键冲突或适配未就绪。
    """
    if body.draftScope != account:
        raise HTTPException(409, '登录账号已变化，请刷新学习进度')
    if rounds is None:
        raise HTTPException(503, '重提记录暂不可用')
    with connection.begin_nested():
        _lock_progress(connection, account)
        existing = rounds.find(connection, account, body.requestKey)
        if existing is not None:
            original, receipt = existing
            if original != body or receipt.previousId != previous:
                raise HTTPException(409, '本次操作与首次提交不一致，请刷新学习进度')
            return receipt
        owner = Assignment(account, body.courseId, body.assignmentId)
        row = _selection(connection, owner, previous, rounds, body.expectedUpdatedAt)
        saved = (row['ppt_oss_key'], row['video_oss_key'], row['repository_url'])
        if (body.pptKey, body.videoKey, body.repoUrl) != saved:
            raise HTTPException(409, '重提材料已变化，请重新核对')
        materials = {key: row[key] for key in ('ppt_oss_key', 'ppt_original_name', 'video_oss_key',
                                               'video_original_name', 'repository_url')}
        check_submission_ready(connection, owner, store, materials)
        return rounds.create(connection, owner, previous, body, materials)


@contextmanager
def _transaction(request: Request, scope: str | None = None):
    """校验本人分区和适配状态，错误时回滚整个操作。"""
    account = current_account(request)
    if scope is not None and scope != account:
        raise HTTPException(409, '登录账号已变化，请刷新学习进度')
    rounds = getattr(request.app.state, 'round_store', None)
    store = getattr(request.app.state, 'material_store', None)
    if rounds is None or store is None:
        raise HTTPException(503, '暂时无法重新汇报')
    try:
        with accounts.engine_for(request.app.state.settings).begin() as connection:
            yield connection, account, rounds, store
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '暂时无法确认重提结果，请刷新学习进度') from None


@router.get('/{id}/resubmit', operation_id='readResubmission')
def read_resubmission(request: Request, id: str, courseId: str, assignmentId: str) -> DraftResult:
    """仅为本人当前退回申请打开独立草稿。"""
    with _transaction(request) as (connection, account, rounds, store):
        return _draft(connection, Assignment(account, courseId, assignmentId), id, rounds, store)


@router.put('/{id}/resubmit', operation_id='saveResubmission')
def save_resubmission(request: Request, id: str, courseId: str, body: RoundDraft) -> DraftResult:
    """将材料保存到本人当前退回的同一条申请，不新增提交记录。"""
    check_origin(request)
    with _transaction(request, body.draftScope) as (connection, account, rounds, store):
        return _draft(connection, Assignment(account, courseId, body.assignmentId), id, rounds, store, body)


@router.post('/{id}/resubmit', operation_id='resubmitHomework')
def resubmit_homework(request: Request, id: str, body: Resubmission) -> RoundReceipt:
    """按已保存的完整选择重提，确认前再次核对必做和文件归属。"""
    check_origin(request)
    with _transaction(request, body.draftScope) as (connection, account, rounds, store):
        return resubmit(connection, account, id, body, store, rounds)
