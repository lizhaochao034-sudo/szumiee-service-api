"""验证部长学生概览的职责、去重、未知状态与来源失败处理。"""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import QueryParams

from app.api.mgmt_students import (
    read_management_attention,
    read_management_student_learning_progress,
    read_management_student_matrix,
    read_management_student_overview,
)


class ManagementStudentTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='manager', menu_scopes=['department_head'])
        self.rows = [
            {'studentId': 'a', 'courseId': 'basic-a', 'phase': 'basic', 'state': '已完成'},
            {'studentId': 'a', 'courseId': 'basic-b', 'phase': 'basic', 'state': '已完成'},
            {'studentId': 'b', 'courseId': 'basic-a', 'phase': 'basic', 'state': '在学'},
            {'studentId': 'b', 'courseId': 'mid-a', 'phase': 'mid', 'state': '未开始'},
            {'studentId': 'c', 'courseId': 'basic-a', 'phase': 'basic', 'state': '未开始'},
            {'studentId': 'd', 'courseId': 'basic-a', 'phase': 'basic', 'state': '待核对'},
            {'studentId': 'd', 'courseId': 'unknown-phase', 'phase': None, 'state': '待核对'},
            {'studentId': 'e', 'courseId': 'mid-a', 'phase': 'mid', 'state': '已完成'},
        ]
        self.store = MagicMock()
        self.store.assignments.return_value = self.rows
        self.store.matrix.return_value = [
            {'studentId': 'b', 'studentName': '乙', 'courseId': 'mid-a', 'courseName': '中阶课',
             'phase': 'mid', 'state': '未开始', 'status': '正常', 'duties': ['学员']},
            {'studentId': 'a', 'studentName': '甲', 'courseId': 'basic-b', 'courseName': '基础乙',
             'phase': 'basic', 'state': '已完成', 'status': '正常', 'duties': ['学员', '助教']},
            {'studentId': 'a', 'studentName': '甲', 'courseId': 'basic-a', 'courseName': '基础甲',
             'phase': 'basic', 'state': '已完成', 'status': '正常', 'duties': ['学员', '助教']},
            {'studentId': 'b', 'studentName': '乙', 'courseId': 'basic-a', 'courseName': '基础甲',
             'phase': 'basic', 'state': '在学', 'status': '正常', 'duties': ['学员']},
            {'studentId': 'd', 'studentName': '丁', 'courseId': 'unknown-phase', 'courseName': '待核对课',
             'phase': None, 'state': '待核对', 'status': '待核对', 'duties': ['学员']},
        ]
        self.store.learning_progress.return_value = {
            'studentId': 'a',
            'studentName': '甲',
            'draftScope': 'private-draft',
            'courses': [{
                'courseId': 'basic-a',
                'courseName': '基础甲',
                'phase': 'basic',
                'progressPercent': 100,
                'courseCompleted': True,
                'homework': {'name': '不得返回'},
                'chapters': [{
                    'chapterId': 'chapter-a',
                    'chapterName': '第一章',
                    'locked': False,
                    'progressPercent': 100,
                    'sections': [{
                        'sectionId': 'section-a',
                        'sectionName': '第一节',
                        'tasks': [{
                            'taskId': 'task-a', 'taskName': '练习',
                            'requirement': 'required', 'done': True,
                        }],
                    }],
                }],
            }],
        }
        self.store.attention.return_value = [
            {'studentId': 'slow', 'studentName': '乙', 'status': '偏慢',
             'updatedAt': '2026-12-16T09:30:00+08:00', 'studyStatus': '在学',
             'studyingCourses': [{'courseId': 'course-b', 'courseName': '课程乙',
                                  'currentChapterName': '第二章'}]},
            {'studentId': 'stalled', 'studentName': '甲', 'status': '停滞',
             'updatedAt': '2026-12-15T09:30:00+08:00', 'studyStatus': '待核对', 'studyingCourses': []},
            {'studentId': 'normal', 'studentName': '丙', 'status': '正常', 'updatedAt': None,
             'studyStatus': '无在学课程', 'studyingCourses': []},
            {'studentId': 'faster', 'studentName': '丁', 'status': '更快', 'updatedAt': None,
             'studyStatus': '无在学课程', 'studyingCourses': []},
            {'studentId': 'unknown', 'studentName': '戊', 'status': None, 'updatedAt': None,
             'studyStatus': '待核对', 'studyingCourses': []},
        ]
        self.state = SimpleNamespace(management_student_store=self.store)
        self.request = SimpleNamespace(app=SimpleNamespace(state=self.state), query_params=QueryParams())
        self.engine = MagicMock()
        settings = patch('app.api.mgmt_students.auth_settings', return_value=(None, self.engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)

    def test_learning_progress_is_scoped_minimal_and_read_only(self):
        result = read_management_student_learning_progress('a', self.request, user=self.user)

        self.assertEqual(result.managerId, 'manager')
        self.assertEqual(result.studentId, 'a')
        self.assertEqual(result.courses[0].chapters[0].sections[0].tasks[0].done, True)
        self.assertNotIn('draftScope', result.model_dump())
        self.assertNotIn('homework', result.courses[0].model_dump())
        self.store.learning_progress.assert_called_once_with(
            self.engine.connect.return_value.__enter__.return_value, 'manager', 'a'
        )

    def test_learning_progress_hides_out_of_scope_student(self):
        self.store.learning_progress.return_value = None

        with self.assertRaises(HTTPException) as error:
            read_management_student_learning_progress('outside', self.request, user=self.user)

        self.assertEqual(error.exception.status_code, 404)

    def test_learning_progress_rejects_query_overrides(self):
        self.request.query_params = QueryParams('phase=basic')

        with self.assertRaises(HTTPException) as error:
            read_management_student_learning_progress('a', self.request, user=self.user)

        self.assertEqual(error.exception.status_code, 422)

    def test_learning_progress_rejects_role_loss_and_missing_adapter(self):
        self.user.menu_scopes = []
        with self.assertRaises(HTTPException) as role_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(role_error.exception.status_code, 403)

        self.user.menu_scopes = ['department_head']
        self.store.learning_progress = None
        with self.assertRaises(HTTPException) as adapter_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(adapter_error.exception.status_code, 503)

    def test_learning_progress_rejects_identity_mismatch_or_unmapped_tree(self):
        self.store.learning_progress.return_value['studentId'] = 'other'
        with self.assertRaises(HTTPException) as mismatch_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(mismatch_error.exception.status_code, 503)

        self.store.learning_progress.return_value = {'studentId': 'a', 'studentName': '甲', 'courses': []}
        with self.assertRaises(HTTPException) as mapping_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(mapping_error.exception.status_code, 503)

    def test_learning_progress_rejects_locked_details_and_database_errors(self):
        chapter = self.store.learning_progress.return_value['courses'][0]['chapters'][0]
        chapter['locked'] = True
        with self.assertRaises(HTTPException) as locked_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(locked_error.exception.status_code, 503)

        chapter['locked'] = False
        chapter['progressPercent'] = None
        with self.assertRaises(HTTPException) as unknown_progress_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(unknown_progress_error.exception.status_code, 503)

        self.store.learning_progress.side_effect = SQLAlchemyError('synthetic failure')
        with self.assertRaises(HTTPException) as database_error:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(database_error.exception.status_code, 503)

    def test_learning_progress_recovers_after_transient_reader_failure(self):
        """适配器临时失败后应重新读取，不保留失败响应。"""
        payload = self.store.learning_progress.return_value
        self.store.learning_progress.side_effect = [SQLAlchemyError('synthetic failure'), payload]

        with self.assertRaises(HTTPException) as failed:
            read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual(failed.exception.status_code, 503)

        recovered = read_management_student_learning_progress('a', self.request, user=self.user)
        self.assertEqual((recovered.managerId, recovered.studentId), ('manager', 'a'))
        self.assertEqual(
            self.store.learning_progress.call_args_list,
            [
                call(self.engine.connect.return_value.__enter__.return_value, 'manager', 'a'),
                call(self.engine.connect.return_value.__enter__.return_value, 'manager', 'a'),
            ],
        )
        connection = self.engine.connect.return_value.__enter__.return_value
        self.assertEqual(connection.exec_driver_sql.call_args_list, [
            call('set transaction isolation level repeatable read, read only'),
            call('set transaction isolation level repeatable read, read only'),
        ])
        connection.commit.assert_not_called()

    def test_learning_progress_uses_current_manager_after_account_switch(self):
        """切换部长账号后必须用新身份重新查范围，不能复用旧结果。"""
        first_payload = self.store.learning_progress.return_value
        second_payload = first_payload | {'studentId': 'b', 'studentName': '乙'}
        self.store.learning_progress.side_effect = [first_payload, second_payload]

        first = read_management_student_learning_progress('a', self.request, user=self.user)
        self.user.id = 'manager-two'
        second = read_management_student_learning_progress('b', self.request, user=self.user)

        self.assertEqual((first.managerId, first.studentId), ('manager', 'a'))
        self.assertEqual((second.managerId, second.studentId), ('manager-two', 'b'))
        connection = self.engine.connect.return_value.__enter__.return_value
        self.assertEqual(
            self.store.learning_progress.call_args_list,
            [
                call(connection, 'manager', 'a'),
                call(connection, 'manager-two', 'b'),
            ],
        )
        self.assertEqual(connection.exec_driver_sql.call_args_list, [
            call('set transaction isolation level repeatable read, read only'),
            call('set transaction isolation level repeatable read, read only'),
        ])
        connection.commit.assert_not_called()

    def test_all_phase_counts_unique_members_and_keeps_unknown_separate(self):
        result = read_management_student_overview(self.request, user=self.user)

        self.assertEqual(result.model_dump(), {
            'phase': None,
            'memberCount': 5,
            'unknownPhaseMemberCount': 1,
            'statusCounts': {'completed': 2, 'inProgress': 1, 'notStarted': 1, 'unknown': 1},
            'attention': {'status': 'thresholdPending', 'count': None},
        })
        self.engine.connect.return_value.__enter__.return_value.exec_driver_sql.assert_called_once_with(
            'set transaction isolation level repeatable read, read only'
        )

    def test_phase_filter_deduplicates_multiple_courses(self):
        self.request.query_params = QueryParams('phase=basic')
        result = read_management_student_overview(self.request, phase='basic', user=self.user)

        self.assertEqual((result.memberCount, result.unknownPhaseMemberCount), (4, 0))
        self.assertEqual(result.statusCounts.model_dump(), {
            'completed': 1, 'inProgress': 1, 'notStarted': 1, 'unknown': 1,
        })
        self.store.assignments.assert_called_once_with(
            self.engine.connect.return_value.__enter__.return_value, 'manager'
        )

    def test_empty_management_scope_returns_zero_counts(self):
        self.store.assignments.return_value = []

        result = read_management_student_overview(self.request, user=self.user)

        self.assertEqual(result.memberCount, 0)
        self.assertEqual(result.unknownPhaseMemberCount, 0)
        self.assertEqual(result.statusCounts.model_dump(), {
            'completed': 0, 'inProgress': 0, 'notStarted': 0, 'unknown': 0,
        })

    def test_rejects_wrong_role_and_unknown_or_repeated_query(self):
        self.user.menu_scopes = ['ta']
        with self.assertRaises(HTTPException) as error:
            read_management_student_overview(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 403)
        self.store.assignments.assert_not_called()

        self.user.menu_scopes = ['department_head']
        for query in ('accountId=other', 'phase=basic&phase=mid'):
            self.request.query_params = QueryParams(query)
            with self.assertRaises(HTTPException) as error:
                read_management_student_overview(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 422)
        self.store.assignments.assert_not_called()

    def test_unconfigured_or_inconsistent_source_is_unavailable(self):
        del self.state.management_student_store
        with self.assertRaises(HTTPException) as error:
            read_management_student_overview(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

        self.state.management_student_store = self.store
        for rows in (
            self.rows + [self.rows[0]],
            self.rows + [{'studentId': 'z', 'courseId': 'basic-a', 'phase': 'mid', 'state': '已完成'}],
        ):
            self.store.assignments.return_value = rows
            with self.assertRaises(HTTPException) as error:
                read_management_student_overview(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 503)

    def test_database_failure_is_not_returned_as_zero(self):
        self.store.assignments.side_effect = SQLAlchemyError('synthetic failure')
        with self.assertRaises(HTTPException) as error:
            read_management_student_overview(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

    def test_attention_returns_explicit_virtual_states_without_formal_count(self):
        result = read_management_attention(self.request, user=self.user)

        self.assertEqual(result.model_dump(mode='json'), {
            'managerId': 'manager', 'source': 'virtual', 'thresholdStatus': 'thresholdPending',
            'count': None, 'unknownCount': 1, 'truncated': False,
            'items': [
                {'studentId': 'stalled', 'studentName': '甲', 'status': '停滞',
                 'updatedAt': '2026-12-15T09:30:00+08:00', 'studyStatus': '待核对', 'studyingCourses': []},
                {'studentId': 'slow', 'studentName': '乙', 'status': '偏慢',
                 'updatedAt': '2026-12-16T09:30:00+08:00', 'studyStatus': '在学',
                 'studyingCourses': [{'courseId': 'course-b', 'courseName': '课程乙',
                                      'currentChapterName': '第二章'}]},
            ],
        })
        connection = self.engine.connect.return_value.__enter__.return_value
        connection.exec_driver_sql.assert_called_once_with(
            'set transaction isolation level repeatable read, read only'
        )
        connection.commit.assert_not_called()
        self.store.attention.assert_called_once_with(connection, 'manager')

    def test_attention_reports_database_roster_without_inventing_risk_states(self):
        self.store.__class__.attention_source = 'database'
        try:
            self.store.attention.return_value = [
                {'studentId': 'student', 'studentName': '学员', 'status': None, 'updatedAt': None,
                 'studyStatus': '待核对', 'studyingCourses': []},
            ]

            result = read_management_attention(self.request, user=self.user)

            self.assertEqual(result.source, 'database')
            self.assertEqual(result.unknownCount, 1)
            self.assertEqual(result.items, [])
            self.assertIsNone(result.count)
        finally:
            del self.store.__class__.attention_source

    def test_attention_sorts_newest_first_and_limits_six(self):
        self.store.attention.return_value = [
            {'studentId': f'student-{index}', 'studentName': f'学员{index}', 'status': '偏慢',
             'updatedAt': f'2026-12-{10 + index:02d}T09:00:00+08:00',
             'studyStatus': '无在学课程', 'studyingCourses': []}
            for index in range(1, 9)
        ]

        result = read_management_attention(self.request, user=self.user)

        self.assertEqual(len(result.items), 6)
        self.assertTrue(result.truncated)
        self.assertIsNone(result.count)
        self.assertEqual([item.studentId for item in result.items],
                         ['student-8', 'student-7', 'student-6', 'student-5', 'student-4', 'student-3'])

    def test_attention_empty_and_missing_status_are_distinct(self):
        self.store.attention.return_value = []
        empty = read_management_attention(self.request, user=self.user)
        self.assertEqual((empty.count, empty.unknownCount, empty.truncated, empty.items), (None, 0, False, []))

        self.store.attention.return_value = [
            {'studentId': 'unknown', 'studentName': '未知', 'status': None, 'updatedAt': None,
             'studyStatus': '待核对', 'studyingCourses': []},
        ]
        unknown = read_management_attention(self.request, user=self.user)
        self.assertEqual((unknown.unknownCount, unknown.items), (1, []))

    def test_attention_requires_role_clean_query_and_configured_adapter(self):
        self.user.menu_scopes = ['ta']
        with self.assertRaises(HTTPException) as role_error:
            read_management_attention(self.request, user=self.user)
        self.assertEqual(role_error.exception.status_code, 403)

        self.user.menu_scopes = ['department_head']
        for query in ('accountId=other', 'phase=basic', 'phase=basic&phase=mid'):
            self.request.query_params = QueryParams(query)
            with self.assertRaises(HTTPException) as query_error:
                read_management_attention(self.request, user=self.user)
            self.assertEqual(query_error.exception.status_code, 422)
        self.request.query_params = QueryParams()
        self.store.attention = None
        with self.assertRaises(HTTPException) as adapter_error:
            read_management_attention(self.request, user=self.user)
        self.assertEqual(adapter_error.exception.status_code, 503)

    def test_attention_rejects_duplicate_invalid_and_failed_sources(self):
        row = {'studentId': 'duplicate', 'studentName': '重复', 'status': '停滞', 'updatedAt': None,
               'studyStatus': '无在学课程', 'studyingCourses': []}
        for rows in ([row, row], [row | {'status': '未知'}]):
            self.store.attention.return_value = rows
            with self.assertRaises(HTTPException) as error:
                read_management_attention(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 503)

        self.store.attention.side_effect = SQLAlchemyError('synthetic failure')
        with self.assertRaises(HTTPException) as failed:
            read_management_attention(self.request, user=self.user)
        self.assertEqual(failed.exception.status_code, 503)
        self.store.attention.side_effect = None
        self.store.attention.return_value = [row]
        recovered = read_management_attention(self.request, user=self.user)
        self.assertEqual([item.studentId for item in recovered.items], ['duplicate'])
        connection = self.engine.connect.return_value.__enter__.return_value
        self.assertEqual(connection.exec_driver_sql.call_count, 4)
        connection.commit.assert_not_called()

    def test_attention_rejects_completed_or_missing_courses_as_in_progress(self):
        row = {'studentId': 'student', 'studentName': '学员', 'status': '停滞', 'updatedAt': None,
               'studyStatus': '在学', 'studyingCourses': []}
        self.store.attention.return_value = [row]
        with self.assertRaises(HTTPException) as error:
            read_management_attention(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

        row['studyingCourses'] = [
            {'courseId': 'course', 'courseName': '课程', 'currentChapterName': None},
            {'courseId': 'course', 'courseName': '重复课程', 'currentChapterName': None},
        ]
        self.store.attention.return_value = [row]
        with self.assertRaises(HTTPException) as duplicate:
            read_management_attention(self.request, user=self.user)
        self.assertEqual(duplicate.exception.status_code, 503)
        connection = self.engine.connect.return_value.__enter__.return_value
        self.assertEqual(connection.exec_driver_sql.call_count, 2)
        connection.commit.assert_not_called()

    def test_matrix_sorts_courses_and_students_and_filters_phase(self):
        result = read_management_student_matrix(self.request, user=self.user)

        self.assertEqual(result.model_dump(), {
            'phase': None,
            'courses': [
                {'id': 'unknown-phase', 'name': '待核对课', 'phase': None},
                {'id': 'basic-a', 'name': '基础甲', 'phase': 'basic'},
                {'id': 'basic-b', 'name': '基础乙', 'phase': 'basic'},
                {'id': 'mid-a', 'name': '中阶课', 'phase': 'mid'},
            ],
            'students': [
                {'studentId': 'a', 'name': '甲', 'status': '正常', 'duties': ['学员', '助教'], 'cells': [
                    {'courseId': 'basic-a', 'state': 'completed'},
                    {'courseId': 'basic-b', 'state': 'completed'},
                ]},
                {'studentId': 'b', 'name': '乙', 'status': '正常', 'duties': ['学员'], 'cells': [
                    {'courseId': 'basic-a', 'state': 'inProgress'},
                    {'courseId': 'mid-a', 'state': 'notStarted'},
                ]},
                {'studentId': 'd', 'name': '丁', 'status': '待核对', 'duties': ['学员'], 'cells': [
                    {'courseId': 'unknown-phase', 'state': 'unknown'},
                ]},
            ],
        })
        self.store.matrix.assert_called_once_with(
            self.engine.connect.return_value.__enter__.return_value, 'manager'
        )

        self.request.query_params = QueryParams('phase=basic')
        result = read_management_student_matrix(self.request, phase='basic', user=self.user)
        self.assertEqual([course.id for course in result.courses], ['basic-a', 'basic-b'])
        self.assertEqual([student.studentId for student in result.students], ['a', 'b'])
        self.assertEqual(result.students[1].cells[0].model_dump(), {
            'courseId': 'basic-a', 'state': 'inProgress',
        })

    def test_matrix_rejects_duplicate_course_row_or_conflicting_source(self):
        for rows in (
            self.store.matrix.return_value + [self.store.matrix.return_value[0]],
            self.store.matrix.return_value + [{
                'studentId': 'c', 'studentName': '丙', 'courseId': 'basic-a', 'courseName': '另一名称',
                'phase': 'basic', 'state': '已完成',
            }],
            self.store.matrix.return_value + [{
                'studentId': 'a', 'studentName': '另一姓名', 'courseId': 'mid-b', 'courseName': '中阶乙',
                'phase': 'mid', 'state': '未开始',
            }],
        ):
            self.store.matrix.return_value = rows
            with self.assertRaises(HTTPException) as error:
                read_management_student_matrix(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 503)

    def test_matrix_requires_configured_reader_and_respects_role_and_query(self):
        self.store.matrix.return_value = []
        self.user.menu_scopes = ['ta']
        with self.assertRaises(HTTPException) as error:
            read_management_student_matrix(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 403)
        self.store.matrix.assert_not_called()

        self.user.menu_scopes = ['department_head']
        for query in ('accountId=other', 'phase=basic&phase=mid'):
            self.request.query_params = QueryParams(query)
            with self.assertRaises(HTTPException) as error:
                read_management_student_matrix(self.request, user=self.user)
            self.assertEqual(error.exception.status_code, 422)
        self.store.matrix.assert_not_called()

        del self.state.management_student_store.matrix
        self.request.query_params = QueryParams()
        with self.assertRaises(HTTPException) as error:
            read_management_student_matrix(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

    def test_matrix_database_failure_is_not_returned_as_empty(self):
        self.store.matrix.side_effect = SQLAlchemyError('synthetic failure')
        with self.assertRaises(HTTPException) as error:
            read_management_student_matrix(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)
