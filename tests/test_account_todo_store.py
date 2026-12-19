"""验证正式本人待办适配器的存储隔离及学习数据映射。"""

from datetime import date
from unittest.mock import MagicMock
from uuid import UUID
import unittest

from fastapi import HTTPException

from app.api.account_todo_store import AccountTodoStore
from app.api.todos import CompleteTodo, CreateTodo, DeletedTodo, EditTodo


def result(rows=None, one=None):
    """创建可按 SQLAlchemy 行结果方式读取的脱敏回包。"""
    value = MagicMock()
    value.mappings.return_value.all.return_value = rows or []
    value.mappings.return_value.one_or_none.return_value = one
    value.scalars.return_value.all.return_value = rows or []
    value.first.return_value = one
    return value


class AccountTodoStoreTests(unittest.TestCase):
    """验证待办安排与学习进度分别读写且始终限定本人。"""

    def setUp(self):
        self.connection = MagicMock()
        self.store = AccountTodoStore()
        self.key = UUID('010c851b-b8b9-42f4-bbf2-1552c1fb029a')

    def test_read_maps_current_task_and_uses_account_date_order(self):
        self.connection.execute.return_value = result([{
            'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': None,
            'version': 2, 'done': False, 'course_id': 'course-1',
            'chapter_id': 'chapter-1', 'task_id': 'task-1',
            'enrolled_account_id': 'student-1', 'task_name': '整理笔记',
            'requirement': 'required', 'task_done': True, 'chapter_version': 4,
        }])

        items = self.store.read(
            self.connection, 'student-1', date(2026, 12, 14), date(2026, 12, 20), {'course-1'},
        )

        self.assertEqual((items[0].content, items[0].done), ('整理笔记', True))
        self.assertEqual(items[0].task.chapterVersion, 4)
        self.assertTrue(items[0].task.required)
        self.assertTrue(items[0].task.locked)
        query, params = self.connection.execute.call_args.args
        self.assertIn('item.account_id = :account_id', str(query))
        self.assertIn('progress.task_id = item.task_id', str(query))
        self.assertIn('order by item.position', str(query))
        self.assertEqual(params, {
            'account_id': 'student-1', 'start_date': date(2026, 12, 14),
            'end_date': date(2026, 12, 20),
        })

    def test_read_keeps_unknown_lock_unknown(self):
        self.connection.execute.return_value = result([{
            'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': None,
            'version': 1, 'done': False, 'course_id': 'course-1',
            'chapter_id': 'chapter-1', 'task_id': 'task-1',
            'enrolled_account_id': 'student-1', 'task_name': '整理笔记',
            'requirement': 'required', 'task_done': False, 'chapter_version': 0,
        }])

        item = self.store.read(self.connection, 'student-1', None, None, None)[0]

        self.assertIsNone(item.task.locked)

    def test_optional_task_is_never_locked_by_certification_scope(self):
        self.connection.execute.return_value = result([{
            'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': None,
            'version': 1, 'done': False, 'course_id': 'course-1',
            'chapter_id': 'chapter-1', 'task_id': 'task-1',
            'enrolled_account_id': 'student-1', 'task_name': '拓展阅读',
            'requirement': 'optional', 'task_done': False, 'chapter_version': 0,
        }])

        item = self.store.read(self.connection, 'student-1', None, None, {'course-1'})[0]

        self.assertFalse(item.task.locked)

    def test_read_fails_closed_for_missing_or_ambiguous_task_scope(self):
        row = {
            'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': None,
            'version': 1, 'done': False, 'course_id': 'course-1',
            'chapter_id': 'chapter-1', 'task_id': 'task-1',
            'enrolled_account_id': None, 'task_name': None,
            'requirement': None, 'task_done': False, 'chapter_version': 0,
        }
        self.connection.execute.return_value = result([row])

        with self.assertRaises(HTTPException) as error:
            self.store.read(self.connection, 'student-1', None, None, set())

        self.assertEqual(error.exception.status_code, 503)

    def test_create_normal_item_is_account_scoped_and_request_keyed(self):
        self.connection.execute.side_effect = [result(), result(), result()]
        body = CreateTodo(
            accountId='student-1', date='2026-12-19', content='整理桌面', requestKey=self.key,
        )

        identifier = self.store.create(self.connection, 'student-1', body)

        self.assertEqual(self.connection.execute.call_count, 3)
        todo_query, todo_params = self.connection.execute.call_args_list[1].args
        request_query, request_params = self.connection.execute.call_args_list[2].args
        self.assertIn('insert into service_storage.personal_todo', str(todo_query))
        self.assertEqual(todo_params['account_id'], 'student-1')
        self.assertEqual(request_params['todo_id'], identifier)
        self.assertEqual(request_params['request_key'], self.key)

    def test_create_reuses_same_day_task_without_duplicate_arrangement(self):
        self.connection.execute.side_effect = [
            result(),
            result([{'name': '整理笔记', 'requirement': 'required'}]),
            result(one={'id': 'todo-existing', 'version': 3}),
            result(),
        ]
        body = CreateTodo(
            accountId='student-1', date='2026-12-19', requestKey=self.key,
            task={'courseId': 'course-1', 'chapterId': 'chapter-1', 'taskId': 'task-1'},
        )

        identifier = self.store.create(self.connection, 'student-1', body)

        self.assertEqual(identifier, 'todo-existing')
        self.assertEqual(self.connection.execute.call_count, 4)
        self.assertNotIn(
            'insert into service_storage.personal_todo\n',
            str(self.connection.execute.call_args_list[3].args[0]),
        )
        self.assertEqual(self.connection.execute.call_args_list[3].args[1]['todo_version'], 3)

    def test_create_replay_returns_original_only_while_unmodified(self):
        self.connection.execute.return_value = result(one={
            'todo_id': 'todo-1', 'todo_version': 1, 'target_date': date(2026, 12, 19),
            'content': '整理桌面', 'course_id': None, 'chapter_id': None, 'task_id': None,
            'current_version': 1, 'deleted': False,
        })
        body = CreateTodo(
            accountId='student-1', date='2026-12-19', content='整理桌面', requestKey=self.key,
        )

        self.assertEqual(self.store.create(self.connection, 'student-1', body), 'todo-1')
        self.assertEqual(self.connection.execute.call_count, 1)

    def test_create_rejects_reused_key_with_different_content(self):
        self.connection.execute.return_value = result(one={
            'todo_id': 'todo-1', 'todo_version': 1, 'target_date': date(2026, 12, 19),
            'content': '原名称', 'course_id': None, 'chapter_id': None, 'task_id': None,
            'current_version': 1, 'deleted': False,
        })
        body = CreateTodo(
            accountId='student-1', date='2026-12-19', content='新名称', requestKey=self.key,
        )

        with self.assertRaises(HTTPException) as error:
            self.store.create(self.connection, 'student-1', body)

        self.assertEqual(error.exception.status_code, 409)

    def test_edit_checks_owner_and_increments_version(self):
        self.connection.execute.side_effect = [
            result(one={
                'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': '旧名称',
                'done': False, 'course_id': None, 'chapter_id': None, 'task_id': None,
                'deleted': False, 'version': 1,
            }),
            result(),
        ]
        body = EditTodo(
            accountId='student-1', date='2026-12-20', content='新名称', expectedVersion=1,
        )

        self.store.change(self.connection, 'student-1', 'todo-1', 1, body)

        select_query, select_params = self.connection.execute.call_args_list[0].args
        update_query, update_params = self.connection.execute.call_args_list[1].args
        self.assertIn('where account_id = :account_id and id = :id', str(select_query))
        self.assertEqual(select_params['account_id'], 'student-1')
        self.assertIn('version = version + 1', str(update_query))
        self.assertEqual(update_params['content'], '新名称')

    def test_delete_keeps_row_and_creates_latest_restore_receipt(self):
        self.connection.execute.side_effect = [
            result(one={
                'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': '整理桌面',
                'done': True, 'course_id': None, 'chapter_id': None, 'task_id': None,
                'deleted': False, 'version': 2,
            }),
            result(), result(), result(),
        ]

        self.store.change(self.connection, 'student-1', 'todo-1', 2, None)

        update = str(self.connection.execute.call_args_list[1].args[0])
        receipt = self.connection.execute.call_args_list[3].args[1]
        self.assertIn('set deleted = true', update)
        self.assertNotIn('delete from service_storage.personal_todo ', update)
        self.assertEqual(receipt, {'account_id': 'student-1', 'todo_id': 'todo-1', 'version': 3})

    def test_restore_requires_latest_receipt_and_preserves_original_order(self):
        self.connection.execute.side_effect = [
            result(one={'todo_id': 'todo-1', 'version': 3}),
            result(one={
                'id': 'todo-1', 'target_date': date(2026, 12, 19), 'course_id': None,
                'chapter_id': None, 'task_id': None, 'deleted': True, 'version': 3,
            }),
            result(), result(),
        ]

        self.store.restore(self.connection, 'student-1', DeletedTodo(id='todo-1', version=3))

        update = str(self.connection.execute.call_args_list[2].args[0])
        self.assertIn('set deleted = false, version = version + 1', update)
        self.assertEqual(self.connection.execute.call_args_list[3].args[1], {
            'account_id': 'student-1', 'todo_id': 'todo-1', 'version': 3,
        })

    def test_stale_completion_version_is_conflict(self):
        self.connection.execute.return_value = result(one={
            'id': 'todo-1', 'target_date': date(2026, 12, 19), 'content': '整理桌面',
            'done': False, 'course_id': None, 'chapter_id': None, 'task_id': None,
            'deleted': False, 'version': 2,
        })
        body = CompleteTodo(accountId='student-1', expectedVersion=1, completed=True)

        with self.assertRaises(HTTPException) as error:
            self.store.change(self.connection, 'student-1', 'todo-1', 1, body)

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.connection.execute.call_count, 1)


if __name__ == '__main__':
    unittest.main()
