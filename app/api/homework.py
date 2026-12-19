"""为本人课程已配置的作业申请直传、维护草稿并按已保存版本发起首次审核。"""

from datetime import datetime
import tempfile
from typing import Literal
from uuid import uuid4

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, field_validator
from starlette.requests import ClientDisconnect
from starlette.concurrency import run_in_threadpool

from app.api import account_homework_drafts as service_drafts
from app.api.auth import check_origin
from app.api.learning import SCHEMA, _lock_progress, current_account
from app.api.learning_models import InvalidProgress, ProgressError
from app.api.materials import (
    Assignment, Attachment, FileType, MaterialStore, UploadRequest, UploadTicket, material_response,
)
from app.core import accounts

router = APIRouter(
    prefix='/api/v1/me', tags=['homework'],
    responses={**{code: {'model': ProgressError} for code in (401, 404, 409, 503)},
               422: {'model': InvalidProgress}},
)


class DraftIdentity(BaseModel):
    """只接受本人打开的作业与分区，保存时间使用服务端返回的带时区原值。"""

    model_config = ConfigDict(extra='forbid')
    assignmentId: str = Field(min_length=1)
    draftScope: str = Field(min_length=1, description='打开表单时学习进度返回的分区，仅用于核对账号是否变化')

    @field_validator('expectedUpdatedAt', mode='before', check_fields=False)
    @classmethod
    def check_time(cls, value):
        """拒绝没有时区和精度语义的数字时间戳。"""
        if value is not None and (not isinstance(value, str) or 'T' not in value):
            raise ValueError('请原样传入草稿保存时间')
        return value


class SaveDraft(DraftIdentity):
    """链接字段必须显式提供，传空值才能清除原链接。"""

    expectedUpdatedAt: AwareDatetime | None = Field(default=None, description='省略不比较，显式空值仅允许首次保存')
    repoUrl: str | None
    pptKey: str | None = Field(default=None, min_length=1, description='已完成上传的汇报文件键，空值保留原件')
    videoKey: str | None = Field(default=None, min_length=1, description='已完成上传的视频键，空值保留原件')

    @field_validator('repoUrl')
    @classmethod
    def validate_repository(cls, value: str | None) -> str | None:
        """仅检查网址格式，保存时不访问用户仓库。"""
        if value is None:
            return None
        address = value.strip()
        if not address.lower().startswith(('http://', 'https://')) or any(char.isspace() for char in address):
            raise ValueError('请填写完整的 HTTP 或 HTTPS 仓库链接')
        parsed = HttpUrl(address)
        if parsed.username or parsed.password:
            raise ValueError('仓库链接不能带账号或密码')
        return address


class Draft(BaseModel):
    courseId: str
    assignmentId: str
    repoUrl: str | None
    ppt: Attachment | None
    video: Attachment | None
    updatedAt: datetime


class DraftResult(BaseModel):
    draftScope: str = Field(min_length=1)
    uploadsEnabled: bool
    draft: Draft | None


class SubmitHomework(DraftIdentity):
    """按已保存的草稿版本提交，不再从客户端接收材料链接。"""

    courseId: str = Field(min_length=1)
    expectedUpdatedAt: AwareDatetime = Field(description='HW-02 返回的草稿更新时间，须保留时区和精度')


class SubmissionReceipt(BaseModel):
    """首次提交的回执；当前审核状态由学习进度另行回读。"""

    id: str
    courseId: str
    assignmentId: str
    submittedAt: datetime
    status: Literal['review']
    round: Literal[1]


def _attachment(store: MaterialStore | None, owner: Assignment, kind: FileType, row) -> Attachment | None:
    """只为本次回读取得下载地址，文件暂不可用时仍展示原名。"""
    key = row[f'{kind}_oss_key']
    if not key:
        return None
    url = store.download_url(owner, kind, key) if store else None
    return Attachment(objectKey=key, fileName=row[f'{kind}_original_name'] or '原文件', downloadUrl=url)


def _current(connection, params: dict, lock: bool):
    """按选课串行处理同课写入；历史轮次未对齐时不猜测哪一条是本人草稿。"""
    clause = 'for update of enrollment' if lock else ''
    if service_drafts.uses_service_drafts(connection):
        # 真实库按课程配置读取大作业；草稿作业在尚未发布时也要能打开本人的材料草稿。
        assignment_gate = f"""
          and exists (
              select 1 from {SCHEMA}.assignment work
              where work.assignment_id = :assignment and work.course_id = :course
                and work.status in ('published', '已发布', 'draft', '草稿')
          )
        """
    else:
        assignment_gate = f"""
          and exists (
              select 1 from {SCHEMA}.member_homework
              where account_id = :account and course_id = :course and assignment_id = :assignment
                and publication in ('published', '已发布')
          )
        """
    enrollment = connection.execute(sa.text(f"""
        select enrollment.submission_id from {SCHEMA}.enrollment enrollment
        where enrollment.account_id = :account and enrollment.course_id = :course
          {assignment_gate} {clause}
    """), params).first()
    if enrollment is None:
        raise HTTPException(404, '未找到该课程可办理的大作业')
    row_lock = 'for update' if lock else ''
    rows = connection.execute(sa.text(f"""
        select submission_id, assignment_id, status, submitted_at, repository_url, saved_at,
               ppt_oss_key, ppt_original_name, video_oss_key, video_original_name
        from {SCHEMA}.submission
        where student_account_id = :account and course_id = :course
          and (assignment_id = :assignment or status <> 'draft' or submitted_at is not null)
        limit 2 {row_lock}
    """), params).mappings().all()
    if len(rows) > 1 or (rows and str(rows[0]['assignment_id']) != params['assignment']):
        raise HTTPException(409, '已有提交或无法确定唯一草稿，请刷新学习进度')
    return enrollment.submission_id, rows[0] if rows else None


def rejected_submission(connection, owner: Assignment, previous: str):
    """仅锁定本人本课当前的退回记录，并核实退回环节与发布状态。"""
    params = {**vars(owner), 'previous': previous}
    row = connection.execute(sa.text(f'''
        select item.ppt_oss_key, item.ppt_original_name, item.video_oss_key, item.video_original_name,
               item.repository_url, item.submitted_at as saved_at, decision.result as review_result
        from {SCHEMA}.submission item
        join {SCHEMA}.enrollment current_course on current_course.account_id = item.student_account_id
          and current_course.course_id = item.course_id and current_course.submission_id = item.submission_id
        join {SCHEMA}.material_review decision on decision.submission_id = item.submission_id
        where item.submission_id = :previous and item.student_account_id = :account and item.course_id = :course
          and item.assignment_id = :assignment and item.status = 'rejected' and item.submitted_at is not null
          and item.passed_at is null
          and exists (select 1 from {SCHEMA}.member_homework work where work.account_id = :account
                      and work.course_id = :course and work.assignment_id = :assignment
                      and work.submission_id = :previous
                      and work.publication in ('published', '已发布', 'draft', '草稿'))
          and not exists (select 1 from {SCHEMA}.submission other where other.student_account_id = :account
                          and other.course_id = :course and other.submission_id <> :previous
                          and other.status <> 'rejected')
        for update of current_course, item for share of decision
    '''), params).mappings().one_or_none()
    if not row:
        raise HTTPException(409, '当前申请不可重提，请刷新学习进度')
    result = connection.execute(sa.text(f'''
        select result from {SCHEMA}.presentation_result where submission_id = :previous for share
    '''), params).one_or_none()
    material_rejected = row['review_result'] in ('reject', '不通过') and result is None
    onsite_rejected = (row['review_result'] in ('pass', '通过') and result is not None
                       and result.result in ('reject', '不通过'))
    if not material_rejected and not onsite_rejected:
        raise HTTPException(409, '退回记录不一致，请核对申请')
    return row


def _editable(connection, params: dict, lock: bool):
    """只允许未提交的本人作业申请上传、读写草稿。"""
    reference, row = _current(connection, params, lock)
    if reference is not None or (row and (row['submitted_at'] or row['status'] != 'draft')):
        raise HTTPException(409, '当前课程已有提交，请刷新学习进度')
    return row


def _draft(request: Request, response: Response, course_id: str, assignment_id: str,
           changes: SaveDraft | None = None) -> DraftResult:
    """按登录身份读取或原子更新本人草稿，未传的文件独立保留。"""
    account_id = current_account(request)
    response.headers['Cache-Control'] = 'no-store'
    if changes is not None and changes.draftScope != account_id:
        raise HTTPException(409, '登录账号已变化，请刷新学习进度')

    owner = Assignment(account_id, course_id, assignment_id)
    store: MaterialStore | None = getattr(request.app.state, 'material_store', None)
    params = vars(owner).copy()
    try:
        with accounts.engine_for(request.app.state.settings).begin() as connection:
            real_drafts = service_drafts.uses_service_drafts(connection)
            row = _editable(connection, params, changes is not None)
            if real_drafts:
                row = service_drafts.read_draft(connection, account_id, course_id, assignment_id,
                                                lock=changes is not None)
            if changes is not None:
                if 'expectedUpdatedAt' in changes.model_fields_set:
                    if (row is None) != (changes.expectedUpdatedAt is None) or (
                        row is not None and row['saved_at'] != changes.expectedUpdatedAt
                    ):
                        raise HTTPException(409, '材料草稿已更新，请重新确认')
                params['repo'] = changes.repoUrl
                for kind, key in [('ppt', changes.pptKey), ('video', changes.videoKey)]:
                    name = None
                    if key is not None:
                        if store is None:
                            raise HTTPException(503, '文件服务暂不可用')
                        name = store.uploaded_name(owner, kind, key)
                        if not name:
                            raise HTTPException(409, '文件尚未上传完成或与当前作业不符')
                    params[kind] = key
                    params[f'{kind}_name'] = name
                if row is None:
                    params['id'] = str(uuid4())
                if real_drafts:
                    row = service_drafts.save_draft(connection, row, params)
                else:
                    if row is not None:
                        params['id'] = row['submission_id']
                    statement = f"""
                            insert into {SCHEMA}.submission
                                (submission_id, student_account_id, course_id, assignment_id, status, repository_url,
                                 ppt_oss_key, ppt_original_name, video_oss_key, video_original_name, saved_at)
                            values (:id, :account, :course, :assignment, 'draft', :repo,
                                    :ppt, :ppt_name, :video, :video_name, clock_timestamp())
                        """ if row is None else f"""
                            update {SCHEMA}.submission set repository_url = :repo,
                                saved_at = greatest(clock_timestamp(), saved_at + interval '1 microsecond'),
                                ppt_oss_key = coalesce(:ppt, ppt_oss_key),
                                ppt_original_name = coalesce(:ppt_name, ppt_original_name),
                                video_oss_key = coalesce(:video, video_oss_key),
                                video_original_name = coalesce(:video_name, video_original_name)
                            where submission_id = :id and student_account_id = :account and course_id = :course
                              and assignment_id = :assignment and status = 'draft' and submitted_at is null
                        """
                    statement += ''' returning repository_url, saved_at, ppt_oss_key, ppt_original_name,
                                              video_oss_key, video_original_name'''
                    row = connection.execute(sa.text(statement), params).mappings().first()
                if row is None:
                    raise HTTPException(409, '草稿状态已变化，请重新打开')
            if row is None:
                return DraftResult(draftScope=account_id, uploadsEnabled=store is not None, draft=None)
            if row['saved_at'] is None:
                raise HTTPException(409, '原草稿缺少保存时间，请核对材料状态')
            draft = Draft(courseId=course_id, assignmentId=assignment_id,
                          ppt=_attachment(store, owner, 'ppt', row), video=_attachment(store, owner, 'video', row),
                          repoUrl=row['repository_url'], updatedAt=row['saved_at'])
            return DraftResult(draftScope=account_id, uploadsEnabled=store is not None, draft=draft)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '暂时无法访问材料草稿') from None


@router.post('/uploads/ticket', operation_id='issueHomeworkUpload',
             responses={code: {'model': ProgressError} for code in (400, 403)})
def issue_upload(request: Request, response: Response, body: UploadRequest) -> UploadTicket:
    """为本人可编辑作业申请一次直传，不写入草稿。"""
    check_origin(request)
    account = current_account(request)
    response.headers['Cache-Control'] = 'no-store'
    if body.draftScope != account:
        raise HTTPException(409, '登录账号已变化，请刷新学习进度')
    body.check_file()
    owner = Assignment(account, body.courseId, body.assignmentId)
    try:
        with accounts.engine_for(request.app.state.settings).connect() as connection:
            if body.previousId is None:
                _editable(connection, vars(owner), False)
            else:
                if getattr(request.app.state, 'round_store', None) is None:
                    raise HTTPException(503, '重提记录暂不可用')
                rejected_submission(connection, owner, body.previousId)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '暂时无法访问材料草稿') from None
    store: MaterialStore | None = getattr(request.app.state, 'material_store', None)
    if store is None:
        raise HTTPException(503, '文件服务暂不可用')
    return store.issue(owner, body)


@router.put(
    '/uploads/{objectKey}', operation_id='uploadHomeworkMaterial', status_code=204,
    responses={
        204: {'description': '原件已完整写入数据库'},
        400: {'model': ProgressError},
        409: {'model': ProgressError},
    },
    openapi_extra={
        'requestBody': {
            'required': True,
            'content': {'*/*': {'schema': {'type': 'string', 'format': 'binary'}}},
        },
    },
)
async def upload_material(request: Request, objectKey: str, response: Response) -> Response:
    """同源接收原始文件流，落盘暂存后由存储适配器分块写入数据库。"""
    check_origin(request)
    account = current_account(request)
    store = getattr(request.app.state, 'material_store', None)
    if store is None or not hasattr(store, 'upload') or not hasattr(store, 'expected_upload_size'):
        raise HTTPException(503, '文件服务暂不可用')
    response.headers['Cache-Control'] = 'no-store'
    expected_size = await run_in_threadpool(store.expected_upload_size, account, objectKey)
    size = 0
    try:
        with tempfile.TemporaryFile(mode='w+b') as temporary:
            async for chunk in request.stream():
                if size + len(chunk) > expected_size:
                    raise HTTPException(400, '上传内容超过申报字节数')
                await run_in_threadpool(temporary.write, chunk)
                size += len(chunk)
            if size != expected_size:
                raise HTTPException(400, '上传内容与申报字节数不一致')
            temporary.seek(0)
            await run_in_threadpool(store.upload, account, objectKey, temporary)
    except ClientDisconnect:
        raise HTTPException(400, '上传未完整接收，请重新上传') from None
    except HTTPException:
        raise
    except OSError:
        raise HTTPException(503, '材料暂存失败，请重试') from None
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})


@router.get(
    '/homework-materials/{objectKey}', operation_id='downloadHomeworkMaterial',
    response_class=Response,
    responses={
        200: {
            'description': '按当前登录账号授权的数据库原件流',
            'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}},
        },
        404: {'model': ProgressError},
    },
)
def download_homework_material(request: Request, objectKey: str) -> Response:
    """仅允许当前登录账号读取本人已完整上传的材料。"""
    account = current_account(request)
    store = getattr(request.app.state, 'material_store', None)
    if store is None or not hasattr(store, 'open_for_account'):
        raise HTTPException(503, '文件服务暂不可用')
    material = store.open_for_account(account, objectKey)
    if material is None:
        raise HTTPException(404, '材料不存在或无权读取')
    return material_response(material)


@router.get('/courses/{courseId}/homework-draft', operation_id='readHomeworkDraft')
def read_draft(request: Request, response: Response, courseId: str,
               assignmentId: str = Query(min_length=1)) -> DraftResult:
    """打开本人草稿，首次读取返回空结果，不创建提交记录。"""
    return _draft(request, response, courseId, assignmentId)


@router.put('/courses/{courseId}/homework-draft', operation_id='saveHomeworkDraft',
            responses={403: {'model': ProgressError}})
def save_draft(request: Request, response: Response, courseId: str, body: SaveDraft) -> DraftResult:
    """保存仓库链接与已直传的文件。准备材料时不要求必做任务全部完成。"""
    check_origin(request)
    return _draft(request, response, courseId, body.assignmentId, body)


def _check_materials(owner: Assignment, store: MaterialStore | None, row) -> None:
    """重新核对已保存的原件及归属，不依赖浏览器上次取得的临时下载地址。"""
    if store is None:
        raise HTTPException(503, '文件服务暂不可用')
    message = '请核对汇报文件、仓库链接和演示视频'
    try:
        address = SaveDraft.validate_repository(row['repository_url'])
    except ValueError:
        raise HTTPException(409, message) from None
    if not address:
        raise HTTPException(409, message)
    for kind in ('ppt', 'video'):
        key = row[f'{kind}_oss_key']
        name = row[f'{kind}_original_name']
        if not key or not name or store.uploaded_name(owner, kind, key) != name:
            raise HTTPException(409, message)


def check_submission_ready(connection, owner: Assignment, store: MaterialStore | None, row) -> None:
    """提交和审核通过共用本课必做与三项材料校验，不读取其他课程的任务。"""
    counts = connection.execute(sa.text(f"""
        select count(*) as required, count(*) filter (where progress.done is not true) as missing
        from {SCHEMA}.task task
        left join {SCHEMA}.task_progress progress on progress.account_id = :account
          and progress.course_id = task.course_id and progress.chapter_id = task.chapter_id
          and progress.task_id = task.task_id
        where task.course_id = :course and task.requirement = 'required'
    """), vars(owner)).one()
    if not counts.required:
        raise HTTPException(409, '暂无法确认本课必做任务，请核对课程配置')
    if counts.missing:
        raise HTTPException(409, '本课程必做任务尚未全部完成')
    _check_materials(owner, store, row)


def _submit_service(connection, owner: Assignment, version: datetime,
                    store: MaterialStore | None) -> SubmissionReceipt:
    """把应用草稿首次写成真实 submission，并保留同版本重试的首次回执。"""
    params = vars(owner).copy()
    row = service_drafts.read_draft(connection, owner.account, owner.course, owner.assignment, lock=True)
    if row is None:
        raise HTTPException(409, '材料草稿已更新，请重新确认')
    if row['submitted_submission_id'] is not None:
        if row['saved_at'] != version:
            raise HTTPException(409, '材料草稿已更新，请重新确认')
        submitted = connection.execute(sa.text(f"""
            select submitted_at from {SCHEMA}.submission
            where submission_id = :id and student_account_id = :account
              and course_id = :course and assignment_id = :assignment and submitted_at is not null
        """), {'id': row['submitted_submission_id'], **params}).scalar_one_or_none()
        if submitted is None:
            raise HTTPException(409, '当前课程已有提交，请刷新学习进度')
        return SubmissionReceipt(id=row['submitted_submission_id'], courseId=owner.course,
                                 assignmentId=owner.assignment, status='review', round=1, submittedAt=submitted)
    _editable(connection, params, True)
    if row['saved_at'] != version:
        raise HTTPException(409, '材料草稿已更新，请重新确认')
    check_submission_ready(connection, owner, store, row)
    params['id'] = str(uuid4())
    submitted = connection.execute(sa.text(f"""
        insert into {SCHEMA}.submission
            (submission_id, student_account_id, course_id, assignment_id, status,
             repository_url, ppt_oss_key, ppt_original_name, video_oss_key, video_original_name,
             saved_at, submitted_at)
        values (:id, :account, :course, :assignment, 'submitted', :repository_url,
                :ppt_oss_key, :ppt_original_name, :video_oss_key, :video_original_name,
                clock_timestamp(), clock_timestamp())
        returning submitted_at
    """), {**params, **{key: row[key] for key in (
        'repository_url', 'ppt_oss_key', 'ppt_original_name', 'video_oss_key', 'video_original_name')}}
    ).scalar_one_or_none()
    if submitted is None:
        raise HTTPException(409, '材料草稿已更新，请重新确认')
    changed = connection.execute(sa.text(f"""
        update {SCHEMA}.enrollment set submission_id = :id
        where account_id = :account and course_id = :course and submission_id is null
    """), params)
    if changed.rowcount != 1:
        raise HTTPException(409, '选课记录已变化，请刷新学习进度')
    if not service_drafts.mark_submitted(connection, row['draft_id'], params['id']):
        raise HTTPException(409, '材料草稿已更新，请重新确认')
    return SubmissionReceipt(id=params['id'], courseId=owner.course, assignmentId=owner.assignment,
                             status='review', round=1, submittedAt=submitted)


def _submit(connection, owner: Assignment, version: datetime, store: MaterialStore | None) -> SubmissionReceipt:
    """锁顺序与进度写入一致，复核必做和草稿后将同一条记录转入审核。"""
    _lock_progress(connection, owner.account)
    if service_drafts.uses_service_drafts(connection):
        return _submit_service(connection, owner, version, store)
    params = vars(owner).copy()
    reference, row = _current(connection, params, True)
    if not row or row['saved_at'] != version:
        raise HTTPException(409, '材料草稿已更新，请重新确认')
    params['id'] = row['submission_id']
    submitted = row['submitted_at']
    if reference is not None or submitted is not None or row['status'] != 'draft':
        if reference != params['id'] or row['status'] != 'review' or not submitted:
            raise HTTPException(409, '当前课程已有提交，请刷新学习进度')
    else:
        check_submission_ready(connection, owner, store, row)
        submitted = connection.execute(sa.text(f"""
            update {SCHEMA}.submission set status = 'review', submitted_at = clock_timestamp()
            where submission_id = :id and student_account_id = :account and course_id = :course
              and assignment_id = :assignment and status = 'draft' and submitted_at is null
            returning submitted_at
        """), params).scalar_one_or_none()
        if submitted is None:
            raise HTTPException(409, '材料草稿已更新，请重新确认')
        changed = connection.execute(sa.text(f"""
            update {SCHEMA}.enrollment set submission_id = :id
            where account_id = :account and course_id = :course and submission_id is null
        """), params)
        if changed.rowcount != 1:
            raise HTTPException(409, '选课记录已变化，请刷新学习进度')
    return SubmissionReceipt(id=str(params['id']), courseId=owner.course, assignmentId=owner.assignment,
                             status='review', round=1, submittedAt=submitted)


@router.post('/homework-submissions', operation_id='submitHomework', status_code=201,
             responses={403: {'model': ProgressError}})
def submit_homework(request: Request, response: Response, body: SubmitHomework) -> SubmissionReceipt:
    """本人首次正式提交。同一草稿版本在审核中重试时返回原回执。"""
    check_origin(request)
    account = current_account(request)
    response.headers['Cache-Control'] = 'no-store'
    if body.draftScope != account:
        raise HTTPException(409, '登录账号已变化，请刷新学习进度')
    owner = Assignment(account, body.courseId, body.assignmentId)
    store = getattr(request.app.state, 'material_store', None)
    try:
        with accounts.engine_for(request.app.state.settings).begin() as connection:
            return _submit(connection, owner, body.expectedUpdatedAt, store)
    except sa.exc.SQLAlchemyError:
        raise HTTPException(503, '暂时无法提交材料，请刷新学习进度') from None
