"""核对助教六列、关注名单、课程范围与导出，所有输入为合成对象。"""

import csv
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from app.api.students import (AssignmentRow, ChapterCounts, _average_course_progress,
                              _published_assignment_counts, export_students, read_attention, read_student,
                              read_students)


class StudentTests(unittest.TestCase):
    def setUp(self):
        self.tutor = SimpleNamespace(id='tutor', menu_scopes=['ta', 'department_head'])
        self.store = MagicMock()
        self.store.attention_source = 'virtual'
        self.state = SimpleNamespace(student_store=self.store)
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state), query_params=QueryParams())
        engine = MagicMock()
        self.connection = engine.begin.return_value.__enter__.return_value
        settings = patch('app.api.students.auth_settings', return_value=(None, engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)
        self.first = AssignmentRow(
            id='one', name='课一', level='basic', completed=False, active=True, chapter='第一章',
            student_id='a', student_name='甲', status='偏慢', updated_at='2026-12-11T16:20:00Z',
        )
        self.second = self.first.model_copy(update={'id': 'two', 'name': '课二', 'level': '中阶', 'chapter': '第二章'})
        self.other = self.first.model_copy(update={
            'student_id': 'b', 'student_name': '乙', 'completed': True, 'updated_at': None, 'status': None,
        })
        self.store.assignments.return_value = [self.other, self.second, self.first]

    def test_attention_only_uses_explicit_flags_and_counts_people(self):
        rows = self.store.assignments.return_value
        for status in ('停滞', '正常', '更快'):
            rows.append(self.first.model_copy(update={'student_id': status, 'status': status, 'updated_at': None}))
        group = read_attention(self.request, user=self.tutor)
        self.assertEqual((group.studentCount, group.unknownCount, group.total), (5, 1, 2))
        self.assertEqual(group.source, 'virtual')
        self.assertEqual([item.status for item in group.items], ['偏慢', '停滞'])
        self.assertIsNone(group.items[1].updatedAt)
        self.assertEqual(set(group.items[0].model_dump()), {'id', 'name', 'status', 'updatedAt'})
        self.assertIsNone(group.averageProgressPercent)
        self.assertEqual(group.publishedAssignments, [])
        self.assertEqual((group.pendingReviewCount, group.pendingEvaluationCount, group.pendingRecognitionCount),
                         (0, 0, 0))
        self.store.chapters.assert_not_called()

    def test_attention_marks_database_source_without_inventing_unknown_states(self):
        self.store.attention_source = 'database'
        group = read_attention(self.request, user=self.tutor)

        self.assertEqual(group.source, 'database')
        self.assertEqual((group.studentCount, group.unknownCount, group.total), (2, 1, 1))
        self.assertEqual((group.pendingReviewCount, group.pendingEvaluationCount, group.pendingRecognitionCount),
                         (0, 0, 0))

    def test_attention_exposes_database_counts_for_three_metrics(self):
        """真实适配器提供待我审核、待我认定人数；合成来源不编造人数。"""
        class CountingStore:
            attention_source = 'database'

            def __init__(self, rows):
                self.rows = rows
                self.counts = (3, 4, 2)

            def assignments(self, *_):
                return self.rows

            def attention_counts(self, *_):
                return self.counts

        self.state.student_store = CountingStore([self.first, self.second, self.other])
        group = read_attention(self.request, user=self.tutor)
        self.assertEqual((group.studentCount, group.pendingReviewCount, group.pendingEvaluationCount,
                          group.pendingRecognitionCount), (2, 3, 4, 2))

    def test_attention_rejects_unmarked_data_source(self):
        self.store.attention_source = None

        with self.assertRaises(HTTPException) as error:
            read_attention(self.request, user=self.tutor)

        self.assertEqual(error.exception.status_code, 503)

    def test_attention_time_and_counts_follow_filtered_courses(self):
        self.store.assignments.return_value = [self.first, self.second.model_copy(update={'updated_at': None})]
        selected = read_attention(self.request, 'two', self.tutor)
        self.assertEqual((selected.studentCount, selected.unknownCount, selected.total), (1, 0, 1))
        self.assertIsNone(selected.items[0].updatedAt)
        self.assertEqual(read_attention(self.request, user=self.tutor).items[0].updatedAt, self.first.updated_at)
        empty = read_attention(self.request, 'missing', self.tutor)
        self.assertEqual((empty.studentCount, empty.unknownCount, empty.total, empty.items), (0, 0, 0, []))
        self.assertEqual(empty.courses, selected.courses)

    def test_attention_rejects_conflicting_status_instead_of_showing_empty(self):
        self.store.assignments.return_value = [self.first, self.second.model_copy(update={'status': '正常'})]
        with self.assertRaises(HTTPException) as error:
            read_attention(self.request, user=self.tutor)
        self.assertEqual(error.exception.status_code, 503)

    def test_course_summary_uses_equal_student_weight_and_current_submissions(self):
        engine = create_engine('sqlite://')
        with engine.begin() as connection:
            connection.exec_driver_sql('attach database ":memory:" as zg')
            connection.exec_driver_sql('create table zg.chapter (course_id text, chapter_id text)')
            connection.exec_driver_sql('create table zg.task '
                '(course_id text, chapter_id text, task_id text, requirement text)')
            connection.exec_driver_sql('create table zg.task_progress '
                '(account_id text, course_id text, chapter_id text, task_id text, done boolean)')
            connection.exec_driver_sql('create table zg.assignment '
                '(assignment_id text, course_id text, name text)')
            connection.exec_driver_sql('create table zg.member_homework '
                '(account_id text, course_id text, assignment_id text, name text, publication text, submission_id text)')
            connection.exec_driver_sql('create table zg.submission '
                '(submission_id text, student_account_id text, course_id text, assignment_id text, '
                'submitted_at text, status text)')
            connection.exec_driver_sql('create table zg.enrollment '
                '(account_id text, course_id text, submission_id text)')
            connection.exec_driver_sql("insert into zg.chapter values ('course', 'one'), ('course', 'two'), "
                                       "('course', 'optional-only')")
            connection.exec_driver_sql("insert into zg.task values "
                "('course', 'one', 'required-one', 'required'), "
                "('course', 'two', 'required-two-a', 'required'), "
                "('course', 'two', 'required-two-b', 'required'), "
                "('course', 'two', 'optional-two', 'optional'), "
                "('course', 'optional-only', 'optional-only-task', 'optional')")
            connection.exec_driver_sql("insert into zg.task_progress values "
                "('a', 'course', 'one', 'required-one', 1), "
                "('a', 'course', 'two', 'required-two-a', 1), "
                "('a', 'course', 'two', 'optional-two', 1)")
            connection.exec_driver_sql("insert into zg.assignment values "
                "('work-a', 'course', '作业 A'), ('work-b', 'course', '作业 B')")
            connection.exec_driver_sql("insert into zg.member_homework values "
                "('a', 'course', 'work-a', '作业 A', 'published', 'submitted-a'), "
                "('b', 'course', 'work-a', '作业 A', 'published', 'draft-b'), "
                "('a', 'course', 'work-b', '作业 B', 'published', 'not-current-a'), "
                "('b', 'course', 'work-b', '作业 B', 'published', 'rejected-b'), "
                "('outside', 'course', 'work-a', '作业 A', 'published', 'outside-a')")
            connection.exec_driver_sql("insert into zg.submission values "
                "('submitted-a', 'a', 'course', 'work-a', '2026-12-16', 'scheduled'), "
                "('draft-b', 'b', 'course', 'work-a', null, 'draft'), "
                "('not-current-a', 'a', 'course', 'work-b', '2026-12-16', 'approved'), "
                "('rejected-b', 'b', 'course', 'work-b', '2026-12-16', 'rejected'), "
                "('outside-a', 'outside', 'course', 'work-a', '2026-12-16', 'review')")
            connection.exec_driver_sql("insert into zg.enrollment values "
                "('a', 'course', 'submitted-a'), ('b', 'course', 'draft-b'), "
                "('a', 'course', 'different-current'), ('b', 'course', 'rejected-b'), "
                "('outside', 'course', 'outside-a')")

            self.assertEqual(_average_course_progress(connection, 'course', ['a', 'b', 'a']), 38)
            counts = _published_assignment_counts(connection, 'course', ['a', 'b'])

        self.assertEqual([(item.id, item.name, item.submittedCount) for item in counts],
                         [('work-a', '作业 A', 1), ('work-b', '作业 B', 1)])
        engine.dispose()

    def test_course_summary_without_roster_has_no_average_or_assignments(self):
        engine = create_engine('sqlite://')
        with engine.begin() as connection:
            self.assertIsNone(_average_course_progress(connection, 'course', []))
            self.assertEqual(_published_assignment_counts(connection, 'course', []), [])
        engine.dispose()

    def test_multi_course_and_scoped_paging(self):
        page = read_students(self.request, pageSize=1, user=self.tutor)
        self.assertEqual((page.total, len(page.items), page.items[0].phase), (2, 1, '初阶、中阶'))
        self.assertEqual(page.items[0].chapter, '课一 · 第一章、课二 · 第二章')
        self.store.assignments.assert_called_once_with(self.connection, 'tutor', None)
        selected = read_students(self.request, 'two', user=self.tutor)
        self.assertEqual((selected.total, selected.items[0].studying), (1, '课二'))
        self.assertEqual(selected.courses, page.courses)
        off_page = read_students(self.request, 'two', 999, 1, self.tutor)
        self.assertEqual((off_page.total, off_page.items), (1, []))

    def test_completed_and_unknown_are_different(self):
        page = read_students(self.request, 'one', user=self.tutor)
        self.assertEqual((page.items[1].phase, page.items[1].studying, page.items[1].chapter),
                         ('初阶', '课一', '第一章'))
        self.store.assignments.return_value = [self.first.model_copy(update={'completed': None})]
        self.assertEqual(read_students(self.request, user=self.tutor).items[0].phase, '待核对')

    def test_active_courses_are_prioritized_over_completed_learning_history(self):
        """升入下一阶段后在学课程优先；只有没有在学课程时才展示已完成课程。"""
        rows = [self.first, self.second,
                self.first.model_copy(update={'id': 'done', 'name': '已学完', 'level': 'basic',
                                              'completed': True, 'active': False})]
        self.store.assignments.return_value = rows
        page = read_students(self.request, user=self.tutor)
        self.assertEqual((page.items[0].phase, page.items[0].studying, page.items[0].chapter),
                         ('初阶、中阶', '课一、课二', '课一 · 第一章、课二 · 第二章'))
        self.store.assignments.return_value = [rows[2]]
        onlyCompleted = read_students(self.request, user=self.tutor).items[0]
        self.assertEqual((onlyCompleted.phase, onlyCompleted.studying, onlyCompleted.chapter),
                         ('初阶', '已学完', '第一章'))

    def test_detail_uses_only_matching_pair_and_required_chapters(self):
        self.store.chapters.return_value = [
            ChapterCounts(id='a', name='必做一', number='1', done=2, total=3),
            ChapterCounts(id='b', name='必做二', number='2', done=1, total=2),
            ChapterCounts(id='c', name='选做', number='3', done=0, total=0),
        ]
        detail = read_student('a', self.request, 'two', self.tutor)
        self.store.chapters.assert_called_once_with(self.connection, 'tutor', 'a', 'two')
        self.assertEqual(detail.courses[0].progressPercent, 58)
        self.assertEqual([item.state for item in detail.courses[0].chapters], ['进行中', '进行中', '未开始'])
        self.assertEqual(detail.student.studying, '课二')

    def test_missing_or_unassigned_course_does_not_open_chapters(self):
        for student, course in [('b', 'two'), ('c', None)]:
            with self.assertRaises(HTTPException) as error:
                read_student(student, self.request, course, self.tutor)
            self.assertEqual(error.exception.status_code, 404)
        self.store.chapters.assert_not_called()

    def test_no_management_override_or_query_override(self):
        for method, args in [(read_students, ()), (read_student, ('a',)), (export_students, ()), (read_attention, ())]:
            for scopes, query, status in [(['department_head'], '', 403), (['ta'], 'tutorId=other', 422),
                                          (['ta'], 'courseId=one&courseId=two', 422)]:
                self.tutor.menu_scopes = scopes
                self.request.query_params = QueryParams(query)
                with self.assertRaises(HTTPException) as error:
                    method(*args, self.request, user=self.tutor)
                self.assertEqual(error.exception.status_code, status)
        self.store.assignments.assert_not_called()

    def test_csv_includes_only_filtered_columns_and_escapes_text(self):
        self.store.assignments.return_value = [self.other, self.second.model_copy(update={'student_name': '=甲,"乙"'})]
        response = export_students(self.request, 'two', self.tutor)
        self.assertTrue(response.body.startswith(b'\xef\xbb\xbf'))
        rows = list(csv.reader(StringIO(response.body.decode('utf-8-sig'))))
        self.assertEqual(rows[1:], [["'=甲,\"乙\"", '中阶', '课二', '第二章', '2026-12-12 00:20', '偏慢']])
        self.assertEqual(len(rows[0]), 6)

    def test_duplicate_or_missing_source_fails_closed(self):
        self.store.assignments.return_value = [self.first, self.first]
        with self.assertRaises(HTTPException) as error:
            export_students(self.request, user=self.tutor)
        self.assertEqual(error.exception.status_code, 503)
        self.store.assignments.side_effect = SQLAlchemyError('sample')
        for source in (self.store, None):
            self.state.student_store = source
            with self.assertRaises(HTTPException) as error:
                read_students(self.request, user=self.tutor)
            self.assertEqual(error.exception.status_code, 503)
