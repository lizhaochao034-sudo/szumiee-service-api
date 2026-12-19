"""验证学习进度接口对共享库数据和范围的处理。"""

import unittest
from pathlib import Path
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.api import learning
from app.api.learning_models import Homework
from scripts.export_openapi import export_schema
from app.api.plans import PlanText, read_plans


class Rows:
    """模拟数据库执行结果的映射读取接口。"""

    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None

    def scalar(self):
        return self.rows[0]['exists'] if self.rows else None


class ReadConnection:
    """提供一门课程、一章和不同类别任务的查询结果。"""

    def execute(self, statement, params):
        query = str(statement)
        if "from zg.course c" in query:
            return Rows([dict(course_id="course", name="课程", level="初阶",
                              teacher_name=None, ta_name="助教甲、助教乙", submission_id=None,
                              account_completed=False, account_finished_at=None)])
        if "from zg.chapter" in query:
            return Rows([dict(chapter_id="chapter", name="章节")])
        if "from pg_constraint" in query:
            return Rows([{'exists': False}])
        if "from zg.course_material" in query or "from zg.assignment" in query or "from zg.member_homework" in query:
            return Rows([])
        if "from zg.task" in query and "from zg.task_progress" not in query:
            return Rows([
                dict(task_id="required", name="必做", description="", requirement="required", version=2, done=True),
                dict(task_id="optional", name="选做", description="", requirement="optional", version=2, done=False),
            ])
        if "from zg.task_progress" in query:
            return Rows([dict(task_id="required")])
        raise AssertionError(query)

    def scalar(self, statement, params):
        return 2


class DraftHomeworkConnection(ReadConnection):
    """真实 schema 下没有已发布候选时，读取课程配置的草稿大作业摘要。"""

    def execute(self, statement, params):
        query = str(statement)
        if "from pg_constraint" in query:
            return Rows([{'exists': True}])
        if "status as publication" in query:
            return Rows([dict(assignment_id='work-draft', name='C 语言综合大作业', publication='draft')])
        if "from zg.member_homework work" in query:
            return Rows([])
        return super().execute(statement, params)


class LearningProgressTests(unittest.TestCase):
    """从现有处理器验证页面能观察到的结果。"""

    def test_catalogue_uses_account_personal_names(self):
        """业务账号姓名来自 personal 复合字段，不依赖独立 name 列。"""
        class CaptureConnection:
            query = ''

            def execute(self, statement, params):
                self.query = str(statement)
                raise RuntimeError('captured first catalogue query')

        connection = CaptureConnection()
        with self.assertRaisesRegex(RuntimeError, 'captured first catalogue query'):
            learning._catalogue(connection, 'student')

        self.assertIn('coalesce(lecturers.names, (t.personal).name)', connection.query)
        self.assertIn("string_agg((a.personal).name, '、' order by (a.personal).name, a.account_id)",
                      connection.query)
        self.assertNotIn('t.name', connection.query)
        self.assertNotIn('a.name', connection.query)

    def test_openapi_matches_routes(self):
        """路由或响应模型变更后必须重新导出。"""
        snapshot = Path(__file__).resolve().parents[1] / 'docs' / 'learning.openapi.json'
        self.assertEqual(snapshot.read_text(encoding='utf-8'), export_schema())

    def test_draft_assignment_is_visible_as_unsubmitted_homework(self):
        """大作业已配置但尚未发布、本人未提交时，学习页仍返回未提交摘要。"""
        courses = learning._catalogue(DraftHomeworkConnection(), 'student')

        homework = courses[0]['homework']
        self.assertEqual((homework['assignmentId'], homework['name']), ('work-draft', 'C 语言综合大作业'))
        self.assertEqual(homework['status'], '未提交')
        self.assertEqual((homework['reportPassed'], homework['reportRejection']), (False, None))
        self.assertIsNone(homework['submissionId'])
        self.assertIsNone(homework['resubmitFrom'])

    def test_legacy_schema_requires_published_homework(self):
        """旧合成库没有真实五态约束，不能把未发布配置当作本人作业展示。"""
        self.assertIsNone(learning._catalogue(ReadConnection(), 'student')[0]['homework'])

    def test_report_rejection_is_not_the_material_review(self):
        """区分未发生现场退回、历史原因缺失和已有现场原因，保留材料意见。"""
        for rejection in [None, {'reason': None}, {'reason': '补充测试结果'}]:
            with self.subTest(rejection=rejection):
                response = Homework(accountId='student', assignmentId='demo', submissionId='submission',
                                    reportPassed=False, name='汇报', status='rejected', url='',
                                    reviewComment='材料通过', reportRejection=rejection).model_dump(exclude_unset=True)
                self.assertEqual(response['reviewComment'], '材料通过')
                self.assertEqual(response['reportRejection'], rejection)

    def test_plan_content_and_date_are_calendar_values(self):
        """规划拒绝空白内容、控制字符和带时间的日期。"""
        valid = PlanText(accountId='student', content='  学习  ', date='2026-12-15')
        self.assertEqual(valid.content, '学习')
        for content, target in [('   ', '2026-12-15'), ('\x00计划', '2026-12-15'), ('计划', '2026-12-15T00:00:00Z')]:
            with self.subTest(content=content, date=target):
                with self.assertRaises(ValueError):
                    PlanText(accountId='student', content=content, date=target)

    def test_plan_unconfigured_is_not_an_empty_list(self):
        """未安装规划适配时不连接业务库，也不返回空态。"""
        request = SimpleNamespace(method='GET', query_params={}, app=SimpleNamespace(state=SimpleNamespace()))
        with self.assertRaises(learning.HTTPException) as failed:
            read_plans(request, user=SimpleNamespace(id='student'))
        self.assertEqual(failed.exception.status_code, 503)

    def test_level_uses_unrounded_course_progress(self):
        """阶段不能对展示值 67 和 50 再做平均。"""
        courses = [dict(id=str(total), level='初阶', name='课程', teacher='', ta='', resources=[],
                        homework=None, chapters=[dict(completedRequiredTasks=done, totalRequiredTasks=total,
                                                     progressPercent=percent)])
                   for done, total, percent in [(2, 3, 67), (1, 2, 50)]]
        with patch.object(learning, '_catalogue', return_value=courses):
            level = learning._build(None, 'student')['levels'][0]
        self.assertEqual(level['progressPercent'], 58)

    def test_required_progress_does_not_mark_mixed_chapter_complete(self):
        engine = SimpleNamespace(connect=lambda: nullcontext(ReadConnection()))
        with patch.object(learning, "current_account", return_value="student"), patch.object(
            learning.accounts, "engine_for", return_value=engine
        ):
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=None)))
            payload = learning.read_progress(request, learning.Response())
            learning.Progress.model_validate(payload)
        self.assertEqual(payload['draftScope'], 'student')
        course, = payload["levels"][0]["courses"]
        chapter, = course["chapters"]
        self.assertEqual(course["ta"], "助教甲、助教乙")
        self.assertEqual(course["progressPercent"], 100)
        self.assertEqual(chapter["progressPercent"], 100)
        self.assertFalse(chapter["completed"])
        self.assertEqual((chapter["completedTasks"], chapter["totalTasks"]), (1, 2))
        self.assertEqual((chapter["completedRequiredTasks"], chapter["totalRequiredTasks"]), (1, 1))
        self.assertEqual([task['requirement'] for task in chapter['sections'][0]['tasks']], ['required', 'optional'])

    def test_average_excludes_optional_chapter_and_rounds_only_for_display(self):
        """两章 2/3 和 1/2 应得到 58%，不能对已舍入的 67% 和 50% 求平均。"""
        chapters = [dict(completedRequiredTasks=done, totalRequiredTasks=total, progressPercent=percent)
                    for done, total, percent in [(2, 3, 67), (1, 2, 50), (0, 0, 0)]]
        course = dict(id='course', level='初阶', name='课程', teacher='', ta='', resources=[],
                      homework=None, chapters=chapters)
        with patch.object(learning, '_catalogue', return_value=[course]):
            level = learning._build(None, 'student')['levels'][0]
        self.assertEqual(level['courses'][0]['progressPercent'], 58)
        self.assertEqual(level['progressPercent'], 58)

    def test_course_completion_uses_account_only_even_when_tasks_and_report_disagree(self):
        """任务、汇报和完成位分别取值，两种课程摘要都保留账号结论和时间。"""
        finished = datetime(2026, 12, 15, 6, 5, tzinfo=timezone.utc)
        for done, total, report, expected, timestamp in [
            (199, 200, True, False, None), (1, 1, True, False, None), (0, 1, False, True, finished),
            (1, 1, None, None, None), (0, 0, None, True, None), (0, 0, True, None, None),
        ]:
            with self.subTest(done=done, total=total, report=report):
                homework = None if report is None else dict(reportPassed=report, status='passed')
                chapter = dict(id='unit', completedRequiredTasks=done, totalRequiredTasks=total)
                course = dict(id='course', level='初阶', name='课程', teacher='', ta='', resources=[],
                              homework=homework, chapters=[chapter], courseCompleted=expected, courseFinishedAt=timestamp)
                with patch.object(learning, '_catalogue', return_value=[course]):
                    full = learning._build(None, 'student')['levels'][0]['courses'][0]
                    written = learning._chapter_result(None, 'student', 'course', 'unit')['course']
                self.assertIs(full['courseCompleted'], expected)
                self.assertIs(written['courseCompleted'], expected)
                self.assertEqual(full['courseFinishedAt'], timestamp)
                self.assertEqual(written['courseFinishedAt'], timestamp)
                if total == 200:
                    self.assertEqual(full['progressPercent'], 100)

    def test_unclassified_task_does_not_override_account_completion(self):
        """缺任务分类不代表可以覆盖已知的账号结论。"""
        chapter = dict(completedRequiredTasks=1, totalRequiredTasks=1,
                       sections=[dict(tasks=[dict(requirement=None)])])
        course = dict(id='course', level='初阶', name='课程', teacher='', ta='', resources=[],
                      homework=None, chapters=[chapter], courseCompleted=True, courseFinishedAt=None)
        with patch.object(learning, '_catalogue', return_value=[course]):
            result = learning._build(None, 'student')['levels'][0]['courses'][0]
        self.assertIs(result['courseCompleted'], True)
        self.assertIsNone(result['courseFinishedAt'])

    def test_partial_chapter_can_be_cleared(self):
        """取消整章时，部分完成的任务也应清空。"""
        self._check_update(False, {"a"}, 2, (["a"], False))

    def test_already_cleared_chapter_is_idempotent(self):
        """无变化的重试不写入进度或版本。"""
        self._check_update(False, set(), 1, None)

    def test_stale_request_cannot_change_progress(self):
        """旧版本请求如需改变任务，应返回 409。"""
        self._check_update(False, {"a"}, 1, None, status=409)

    def test_chapter_completion_preserves_optional(self):
        """选做的两种状态都保留，必做已达标时旧版重试也不写。"""
        for done in [set(), {'b'}]:
            with self.subTest(done=done):
                self._check_update(True, done, 2, (['a'], True))
        self._check_update(True, {'a'}, 1, None)

    def test_clearing_chapter_includes_optional(self):
        self._check_update(False, {'a', 'b'}, 2, (['a', 'b'], False))

    def test_task_update_does_not_change_other_tasks(self):
        """单任务勾选只更新目标任务。"""
        self._check_update(True, set(), 2, (["b"], True), task_id="b")

    def test_application_locks_only_required_targets(self):
        """整章不能部分执行，未接入时保护必做，单项选做仍可修改。"""
        for locked, status in [({'course'}, 409), (None, 503)]:
            self._check_update(False, {'a', 'b'}, 2, None, locked=locked, status=status)
            self._check_update(True, set(), 2, None, locked=locked, status=status, task_id='a')
            self._check_update(True, set(), 2, (['b'], True), locked=locked, task_id='b')

    def _check_update(self, target, done, expected_version, change, *, status=None, task_id=None, locked=frozenset()):
        """核对两个入口的目标状态、回包和实际更新范围。"""
        connection = SimpleNamespace(execute=lambda *_: None)
        engine = SimpleNamespace(begin=lambda: nullcontext(connection))
        store = SimpleNamespace(locked_courses=lambda *_: locked) if locked is not None else None
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=None, application_reader=store)))
        response = learning.Response()
        args = (learning.CompletionBody(completed=target, expectedVersion=expected_version), request, response)
        with patch.object(learning, "current_account", return_value="student"), patch.object(
            learning.accounts, "engine_for", return_value=engine
        ), patch.object(learning, "_course_of_chapter", return_value="course"), patch.object(
            learning, "_tasks_of", return_value=[{"task_id": "a", "requirement": "required"},
                                                 {"task_id": "b", "requirement": "optional"}]
        ), patch.object(learning, "_done_ids", return_value=done), patch.object(
            learning, "_version", return_value=2
        ), patch.object(learning, "_set_tasks") as write, patch.object(
            learning, "_bump_version"
        ) as bump, patch.object(learning, "_chapter_result", return_value={"chapter": {"id": "chapter"}}):
            if status:
                with self.assertRaises(learning.HTTPException) as error:
                    if task_id is None:
                        learning.set_chapter("chapter", *args)
                    else:
                        learning.set_task("chapter", task_id, *args)
                self.assertEqual(error.exception.status_code, status)
            else:
                payload = (learning.set_chapter("chapter", *args) if task_id is None
                           else learning.set_task("chapter", task_id, *args))
                self.assertEqual(payload["chapter"]["id"], "chapter")
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        if change is None:
            write.assert_not_called()
            bump.assert_not_called()
        else:
            write.assert_called_once_with(connection, "student", "course", "chapter", *change)
            bump.assert_called_once_with(connection, "student", "course", "chapter")
