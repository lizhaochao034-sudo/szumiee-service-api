"""校验待办的筛选边界、分页统计与未接入存储时的行为。"""

from datetime import date
from types import SimpleNamespace
import unittest

from fastapi import HTTPException
from starlette.datastructures import QueryParams

from app.api.todos import CompleteTodo, CreateTodo, EditTodo, _bounds, _summary, read_todos, TodoItem


class TodoTests(unittest.TestCase):
    today = date(2026, 12, 31)

    def test_create_takes_only_one_source(self):
        common = dict(accountId='sample', date='2028-02-29', requestKey='010c851b-b8b9-42f4-bbf2-1552c1fb029a')
        task = dict(courseId='a', chapterId='b', taskId='c')
        self.assertEqual(CreateTodo(**common, content='  整理  ').content, '整理')
        self.assertEqual(CreateTodo(**common, task=task).task.taskId, 'c')
        for changes in [{}, {'content': '  '}, {'content': '普通', 'task': task}, {'task': {**task, 'done': True}},
                        {'task': {**task, 'taskId': ' '}}, {'content': '含\x00'}, {'content': '姓名', 'done': True},
                        {'content': '日期', 'date': '2026-02-29'}, {'content': '日期', 'date': 0}]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                CreateTodo(**(common | changes))

    def test_edit_cannot_change_target_or_progress(self):
        values = dict(accountId='sample', date='2026-12-16', expectedVersion=1)
        self.assertIsNone(EditTodo(**values).content)
        for changes in [{'content': ''}, {'task': None}, {'completed': True}, {'expectedVersion': True}]:
            with self.assertRaises(ValueError):
                EditTodo(**(values | changes))

    def test_completion_requires_strict_versions_and_state(self):
        values = dict(accountId='sample', expectedVersion=1, chapterVersion=0, completed=False)
        self.assertFalse(CompleteTodo(**values).completed)
        for changes in [{'expectedVersion': 0}, {'chapterVersion': -1}, {'completed': 1}, {'taskId': 'other'}]:
            with self.assertRaises(ValueError):
                CompleteTodo(**(values | changes))

    def test_week_includes_both_ends_across_years(self):
        monday, sunday = date(2026, 12, 28), date(2027, 1, 3)
        for current in (monday, self.today, sunday):
            self.assertEqual(_bounds('week', None, current), (monday, sunday))
        self.assertEqual(_bounds('today', None, self.today), (self.today, self.today))
        self.assertEqual(_bounds('all', None, self.today), (None, None))

    def test_date_requires_valid_calendar_day(self):
        leap = date(2028, 2, 29)
        self.assertEqual(_bounds('date', '2028-02-29', self.today), (leap, leap))
        for scope, value in [('date', None), ('week', '2026-12-30'), ('date', '2026-02-29')]:
            with self.assertRaises(HTTPException) as error:
                _bounds(scope, value, self.today)
            self.assertEqual(error.exception.status_code, 422)

    def test_reject_ambiguous_or_foreign_query(self):
        for query in ['page=1', 'scope=all&scope=today', 'accountId=other']:
            params = QueryParams(query)
            request = SimpleNamespace(query_params=params, app=SimpleNamespace(state=SimpleNamespace()))
            with self.assertRaises(HTTPException) as error:
                read_todos(request, page=1 if 'page' in params else None, user=SimpleNamespace(id='sample'))
            self.assertEqual(error.exception.status_code, 422)

    def test_summary_precedes_pagination_and_rounds_half_up(self):
        items = [TodoItem(id=str(index), date=self.today, content='样本', version=1, done=index == 0, task=None)
                 for index in range(8)]
        for page, expected in [(None, items[:4]), (2, items[4:]), (3, [])]:
            result = _summary('sample', self.today, items, page, 4)
            self.assertEqual((result.total, result.completed, result.percent), (8, 1, 13))
            self.assertEqual(result.items, expected)
        self.assertIsNone(_summary('sample', self.today, [], None, None).percent)

    def test_unconfigured_is_not_empty(self):
        request = SimpleNamespace(query_params={}, app=SimpleNamespace(state=SimpleNamespace()))
        with self.assertRaises(HTTPException) as error:
            read_todos(request, user=SimpleNamespace(id='sample'))
        self.assertEqual(error.exception.status_code, 503)
