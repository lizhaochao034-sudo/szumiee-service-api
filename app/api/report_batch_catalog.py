"""部长新建、查看和删除应用保存的汇报批次名称。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
import sqlalchemy as sa

from app.api.auth import AuthRoute, Identity, me, unavailable
from app.api.learning import SCHEMA
from app.api.learning_models import ProgressError
from app.api.publish import _read
from app.api.report_actions import _lock, _transaction

router = APIRouter(
    prefix='/api/v1/mgmt', tags=['report-batching'], route_class=AuthRoute,
    responses={code: {'model': ProgressError} for code in (401, 403, 404, 409, 422, 503)},
)

ManagerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
BatchName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class SavedReportBatch(BaseModel):
    """尚未与已发布安排合并展示的应用保存批次。"""

    id: str = Field(pattern=r'\S')
    name: str = Field(pattern=r'\S')
    createdAt: AwareDatetime


class ReportBatchCatalog(BaseModel):
    """当前部长可复用的全部已保存自定义批次。"""

    managerId: str
    items: list[SavedReportBatch]


class CreateReportBatch(BaseModel):
    """只新增全局唯一的批次名称，不创建虚构的汇报安排。"""

    model_config = ConfigDict(extra='forbid')
    managerId: ManagerId
    name: BatchName


class DeletedReportBatch(BaseModel):
    """已删除的应用批次名称回执。"""

    id: str
    name: str


def _store(request: Request):
    """取得仅在账号模式装配的批次目录存储。"""
    store = getattr(request.app.state, 'report_batch_store', None)
    if store is None:
        raise unavailable()
    return store


@router.get('/report-batches/catalog', operation_id='readReportBatchCatalog')
def read_report_batch_catalog(request: Request, user: Identity = Depends(me)) -> ReportBatchCatalog:
    """按最新优先顺序返回所有已保存的自定义批次名称。"""
    store = _store(request)
    if request.query_params:
        raise HTTPException(422, '批次目录不接受查询参数')
    result = _read(request, user, """
        select coalesce(jsonb_agg(options order by "createdAt" desc, id), '[]'::jsonb) as items
        from (
            select batch_id as id, name, created_at as "createdAt"
            from service_storage.report_batch_catalog
        ) options
    """)
    return ReportBatchCatalog(managerId=user.id, items=result['items'] or [])


@router.post('/report-batches/catalog', operation_id='createReportBatchCatalogEntry', status_code=201)
def create_report_batch_catalog_entry(
        body: CreateReportBatch, request: Request, user: Identity = Depends(me)) -> SavedReportBatch:
    """新建即保存名称；与已发布或已保存批次同名时拒绝重复记录。"""
    store = _store(request)
    with _transaction(request, user, body.managerId) as (connection, _):
        _lock(connection, f'name:{body.name}')
        exists = connection.execute(sa.text(f"""
            select exists (
                select 1 from {SCHEMA}.presentation_schedule where batch = :name
            ) or exists (
                select 1 from service_storage.report_batch_catalog where name = :name
            )
        """), {'name': body.name}).scalar()
        if exists:
            raise HTTPException(409, '已存在同名批次，请直接选择历史批次')
        row = store.create(connection, name=body.name, manager_id=user.id)
    return SavedReportBatch.model_validate(row)


@router.delete('/report-batches/catalog/{id}', operation_id='deleteReportBatchCatalogEntry')
def delete_report_batch_catalog_entry(
        id: str, request: Request, user: Identity = Depends(me)) -> DeletedReportBatch:
    """仅删除未用于任何真实发布安排的自定义批次。"""
    store = _store(request)
    with _transaction(request, user, user.id) as (connection, _):
        row = store.find_by_id(connection, id)
        if row is None:
            raise HTTPException(404, '未找到已保存的批次')
        _lock(connection, f'name:{row["name"]}')
        row = store.find_by_id(connection, id)
        if row is None:
            raise HTTPException(404, '未找到已保存的批次')
        in_use = connection.execute(sa.text(f"""
            select exists (
                select 1 from {SCHEMA}.presentation_schedule
                where batch_id = :id or batch = :name
            )
        """), {'id': id, 'name': row['name']}).scalar()
        if in_use:
            raise HTTPException(409, '该批次已有发布安排，不能删除')
        if store.delete(connection, id) != 1:
            raise unavailable()
    return DeletedReportBatch(id=id, name=row['name'])
