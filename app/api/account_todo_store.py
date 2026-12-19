"""将本人待办持久化，并从正式学习表读取关联任务状态。"""

from datetime import date as CalendarDate
from uuid import uuid4

import sqlalchemy as sa
from fastapi import HTTPException

from app.api.learning import SCHEMA
from app.api.todos import (
    CompleteTodo,
    CreateTodo,
    DeletedTodo,
    EditTodo,
    TaskReference,
    TodoItem,
    TodoTask,
)


class AccountTodoStore:
    """将安排保存在应用表中，关联任务状态始终读取学习业务表。"""

    def read(self, connection, account: str, start: CalendarDate | None,
             end: CalendarDate | None, locked: set[str] | None,
             identifier: str | None = None) -> list[TodoItem]:
        """按本人、日期及顺序读取安排和当前任务状态。"""
        filters = ['item.account_id = :account_id', 'not item.deleted']
        params = {'account_id': account}
        if start is not None:
            filters.append('item.target_date >= :start_date')
            params['start_date'] = start
        if end is not None:
            filters.append('item.target_date <= :end_date')
            params['end_date'] = end
        if identifier is not None:
            filters.append('item.id = :identifier')
            params['identifier'] = identifier

        rows = connection.execute(sa.text(f"""
            select item.id, item.target_date, item.content, item.version, item.done,
                   item.course_id, item.chapter_id, item.task_id,
                   enrollment.account_id as enrolled_account_id,
                   task.name as task_name, task.requirement,
                   coalesce(progress.done, false) as task_done,
                   coalesce(revision.version, 0) as chapter_version
            from service_storage.personal_todo item
            left join {SCHEMA}.enrollment enrollment
                on enrollment.account_id = item.account_id
                and enrollment.course_id = item.course_id
            left join {SCHEMA}.task task
                on task.course_id = item.course_id
                and task.chapter_id = item.chapter_id
                and task.task_id = item.task_id
            left join {SCHEMA}.task_progress progress
                on progress.account_id = item.account_id
                and progress.course_id = item.course_id
                and progress.chapter_id = item.chapter_id
                and progress.task_id = item.task_id
            left join {SCHEMA}.chapter_revision revision
                on revision.account_id = item.account_id
                and revision.course_id = item.course_id
                and revision.chapter_id = item.chapter_id
            where {' and '.join(filters)}
            order by item.position
        """), params).mappings().all()

        identifiers = [str(row['id']) for row in rows]
        if len(identifiers) != len(set(identifiers)):
            raise HTTPException(503, '待办关联数据暂不可用')

        items = []
        for row in rows:
            task = None
            reference = (row['course_id'], row['chapter_id'], row['task_id'])
            if any(value is not None for value in reference):
                if (any(value is None for value in reference)
                        or row['enrolled_account_id'] != account
                        or not row['task_name']
                        or row['requirement'] not in ('required', 'optional')):
                    raise HTTPException(503, '待办关联任务暂不可用')
                course_id, chapter_id, task_id = map(str, reference)
                task = TodoTask(
                    courseId=course_id,
                    chapterId=chapter_id,
                    taskId=task_id,
                    chapterVersion=row['chapter_version'],
                    required=row['requirement'] == 'required',
                    locked=(
                        None if row['requirement'] == 'required' and locked is None
                        else row['requirement'] == 'required' and course_id in locked
                    ),
                )
                content = row['task_name']
                done = row['task_done']
            else:
                if not row['content']:
                    raise HTTPException(503, '待办内容暂不可用')
                content = row['content']
                done = row['done']

            items.append(TodoItem(
                id=str(row['id']),
                date=row['target_date'],
                content=content,
                version=row['version'],
                done=done,
                task=task,
            ))
        return items

    def latest(self, connection, account: str) -> DeletedTodo | None:
        """读取本人唯一的最近删除回执。"""
        row = connection.execute(sa.text("""
            select todo_id as id, version
            from service_storage.personal_todo_deletion
            where account_id = :account_id
        """), {'account_id': account}).mappings().one_or_none()
        return DeletedTodo.model_validate(row) if row else None

    def create(self, connection, account: str, body: CreateTodo) -> str:
        """按请求键幂等创建安排，并合并同日相同的关联任务。"""
        previous = connection.execute(sa.text("""
            select request.todo_id, request.todo_version, request.target_date,
                   request.content, request.course_id, request.chapter_id, request.task_id,
                   item.version as current_version, item.deleted
            from service_storage.personal_todo_request request
            left join service_storage.personal_todo item
                on item.account_id = request.account_id and item.id = request.todo_id
            where request.account_id = :account_id and request.request_key = :request_key
        """), {'account_id': account, 'request_key': body.requestKey}).mappings().one_or_none()
        if previous is not None:
            if not self._same_request(previous, body):
                raise HTTPException(409, '待办请求键已使用，请重新读取')
            if (previous['current_version'] is None or previous['deleted']
                    or previous['current_version'] != previous['todo_version']):
                raise HTTPException(409, '待办已变化，请重新读取')
            return str(previous['todo_id'])

        if body.task:
            self._task(connection, account, body.task)
        identifier = str(uuid4())
        version = 1
        duplicate = None
        if body.task:
            duplicate = connection.execute(sa.text("""
                select id, version
                from service_storage.personal_todo
                where account_id = :account_id and target_date = :target_date
                  and course_id = :course_id and chapter_id = :chapter_id and task_id = :task_id
                  and not deleted
                for update
            """), {
                'account_id': account,
                'target_date': body.date,
                'course_id': body.task.courseId,
                'chapter_id': body.task.chapterId,
                'task_id': body.task.taskId,
            }).mappings().one_or_none()
            if duplicate:
                identifier = str(duplicate['id'])
                version = duplicate['version']

        if body.task is None:
            connection.execute(sa.text("""
                insert into service_storage.personal_todo
                    (id, account_id, target_date, content)
                values (:id, :account_id, :target_date, :content)
            """), {
                'id': identifier,
                'account_id': account,
                'target_date': body.date,
                'content': body.content,
            })
        elif body.task and duplicate is None:
            connection.execute(sa.text("""
                insert into service_storage.personal_todo
                    (id, account_id, target_date, course_id, chapter_id, task_id)
                values (:id, :account_id, :target_date, :course_id, :chapter_id, :task_id)
            """), {
                'id': identifier,
                'account_id': account,
                'target_date': body.date,
                'course_id': body.task.courseId,
                'chapter_id': body.task.chapterId,
                'task_id': body.task.taskId,
            })

        connection.execute(sa.text("""
            insert into service_storage.personal_todo_request
                (account_id, request_key, todo_id, todo_version, target_date,
                 content, course_id, chapter_id, task_id)
            values (:account_id, :request_key, :todo_id, :todo_version, :target_date,
                    :content, :course_id, :chapter_id, :task_id)
        """), {
            'account_id': account,
            'request_key': body.requestKey,
            'todo_id': identifier,
            'todo_version': version,
            'target_date': body.date,
            'content': body.content,
            'course_id': body.task.courseId if body.task else None,
            'chapter_id': body.task.chapterId if body.task else None,
            'task_id': body.task.taskId if body.task else None,
        })
        return identifier

    def change(self, connection, account: str, identifier: str, version: int,
               body: EditTodo | CompleteTodo | None) -> None:
        """按本人和版本更新、完成或软删除安排。"""
        current = connection.execute(sa.text("""
            select id, target_date, content, done, course_id, chapter_id, task_id,
                   deleted, version
            from service_storage.personal_todo
            where account_id = :account_id and id = :id
            for update
        """), {'account_id': account, 'id': identifier}).mappings().one_or_none()
        if current is None or current['deleted']:
            raise HTTPException(404, '待办不存在')
        if current['version'] != version:
            raise HTTPException(409, '待办已变化，请重新读取')

        if body is None:
            next_version = version + 1
            connection.execute(sa.text("""
                update service_storage.personal_todo
                set deleted = true, version = :next_version, updated_at = clock_timestamp()
                where account_id = :account_id and id = :id and version = :version
            """), {
                'next_version': next_version,
                'account_id': account,
                'id': identifier,
                'version': version,
            })
            connection.execute(sa.text("""
                delete from service_storage.personal_todo_deletion
                where account_id = :account_id
            """), {'account_id': account})
            connection.execute(sa.text("""
                insert into service_storage.personal_todo_deletion
                    (account_id, todo_id, version)
                values (:account_id, :todo_id, :version)
            """), {'account_id': account, 'todo_id': identifier, 'version': next_version})
            return

        if isinstance(body, CompleteTodo):
            if current['task_id'] is not None:
                raise HTTPException(422, '关联任务须通过学习进度更新')
            connection.execute(sa.text("""
                update service_storage.personal_todo
                set done = :done, version = version + 1, updated_at = clock_timestamp()
                where account_id = :account_id and id = :id and version = :version
            """), {
                'done': body.completed,
                'account_id': account,
                'id': identifier,
                'version': version,
            })
            return

        if current['task_id'] is not None and body.content is not None:
            raise HTTPException(422, '关联任务不能修改名称')
        connection.execute(sa.text("""
            update service_storage.personal_todo
            set target_date = :target_date,
                content = :content,
                version = version + 1,
                updated_at = clock_timestamp()
            where account_id = :account_id and id = :id and version = :version
        """), {
            'target_date': body.date,
            'content': current['content'] if body.content is None else body.content,
            'account_id': account,
            'id': identifier,
            'version': version,
        })

    def restore(self, connection, account: str, receipt: DeletedTodo) -> None:
        """只恢复本人最近删除项，并保持原位置及重复任务边界。"""
        deletion = connection.execute(sa.text("""
            select todo_id, version
            from service_storage.personal_todo_deletion
            where account_id = :account_id
        """), {'account_id': account}).mappings().one_or_none()
        if (deletion is None or deletion['todo_id'] != receipt.id
                or deletion['version'] != receipt.version):
            raise HTTPException(409, '仅可撤销本人最近一次删除')

        current = connection.execute(sa.text("""
            select id, target_date, course_id, chapter_id, task_id, deleted, version
            from service_storage.personal_todo
            where account_id = :account_id and id = :id
            for update
        """), {'account_id': account, 'id': receipt.id}).mappings().one_or_none()
        if current is None:
            raise HTTPException(404, '待办不存在')
        if not current['deleted'] or current['version'] != receipt.version:
            raise HTTPException(409, '待办已变化，请重新读取')

        if current['task_id'] is not None:
            duplicate = connection.execute(sa.text("""
                select 1
                from service_storage.personal_todo
                where account_id = :account_id and target_date = :target_date
                  and course_id = :course_id and chapter_id = :chapter_id and task_id = :task_id
                  and not deleted and id <> :id
            """), {
                'account_id': account,
                'target_date': current['target_date'],
                'course_id': current['course_id'],
                'chapter_id': current['chapter_id'],
                'task_id': current['task_id'],
                'id': receipt.id,
            }).first()
            if duplicate:
                raise HTTPException(409, '同日已安排该学习任务')

        connection.execute(sa.text("""
            update service_storage.personal_todo
            set deleted = false, version = version + 1, updated_at = clock_timestamp()
            where account_id = :account_id and id = :id and version = :version
        """), {'account_id': account, 'id': receipt.id, 'version': receipt.version})
        connection.execute(sa.text("""
            delete from service_storage.personal_todo_deletion
            where account_id = :account_id and todo_id = :todo_id and version = :version
        """), {'account_id': account, 'todo_id': receipt.id, 'version': receipt.version})

    @staticmethod
    def _same_request(previous, body: CreateTodo) -> bool:
        """判断请求键是否仍与原始安排内容一致。"""
        return (
            previous['target_date'] == body.date
            and previous['content'] == body.content
            and previous['course_id'] == (body.task.courseId if body.task else None)
            and previous['chapter_id'] == (body.task.chapterId if body.task else None)
            and previous['task_id'] == (body.task.taskId if body.task else None)
        )

    @staticmethod
    def _task(connection, account: str, task: TaskReference) -> dict:
        """核对关联任务仍属于本人可见课程，并返回正式任务行。"""
        rows = connection.execute(sa.text(f"""
            select task.name, task.requirement
            from {SCHEMA}.task task
            join {SCHEMA}.chapter chapter
                on chapter.course_id = task.course_id and chapter.chapter_id = task.chapter_id
            join {SCHEMA}.enrollment enrollment on enrollment.course_id = task.course_id
            where enrollment.account_id = :account_id
              and task.course_id = :course_id
              and task.chapter_id = :chapter_id
              and task.task_id = :task_id
            limit 2
        """), {
            'account_id': account,
            'course_id': task.courseId,
            'chapter_id': task.chapterId,
            'task_id': task.taskId,
        }).mappings().all()
        if not rows:
            raise HTTPException(404, '学习任务不存在或不可见')
        if (len(rows) != 1 or not rows[0]['name']
                or rows[0]['requirement'] not in ('required', 'optional')):
            raise HTTPException(503, '学习任务暂不可用')
        return dict(rows[0])
