"""验证部长当前汇报列表的授权、轮次映射与异常处理。"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from starlette.datastructures import QueryParams
from sqlalchemy.exc import SQLAlchemyError

from app.api.mgmt_homework import read_management_homework_status


class ManagementHomeworkTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id='manager', menu_scopes=['department_head'])
        self.rows = [
            self.row('review', 'review', 'course-a', 'C 语言', datetime(2026, 12, 12, tzinfo=timezone.utc)),
            self.row('approved', 'approved', 'course-b', '数字电路', datetime(2026, 12, 11, tzinfo=timezone.utc),
                     review='pass'),
            self.row('scheduled', 'scheduled', 'course-b', '数字电路', datetime(2026, 12, 13, tzinfo=timezone.utc),
                     review='pass', published=True, report_date=date(2026, 12, 20)),
            self.row('passed', 'passed', 'course-a', 'C 语言', datetime(2026, 12, 14, tzinfo=timezone.utc),
                     review='pass', result='pass', published=True, report_date=date(2026, 12, 15),
                     required=2, done=2),
            self.row('rejected', 'rejected', 'course-a', 'C 语言', datetime(2026, 12, 10, tzinfo=timezone.utc),
                     review='reject'),
            self.row('draft', 'draft', 'course-b', '数字电路', None),
        ]
        self.reader = MagicMock(return_value=self.rows)
        self.store = SimpleNamespace(homework_status=self.reader)
        self.engine = MagicMock()
        self.state = SimpleNamespace(management_student_store=self.store)
        self.request = SimpleNamespace(
            app=SimpleNamespace(state=self.state), query_params=QueryParams(),
        )
        settings = patch('app.api.mgmt_homework.auth_settings', return_value=(None, self.engine, None, None))
        settings.start()
        self.addCleanup(settings.stop)

    @staticmethod
    def row(identifier, status, course_id, course_name, submitted_at, *, review=None, result=None,
            published=False, report_date=None, required=2, done=0):
        return {
            'scopeStudentId': identifier,
            'scopeCourseId': course_id,
            'studentId': identifier,
            'studentName': f'{identifier} 学员',
            'submissionId': identifier,
            'courseId': course_id,
            'courseName': course_name,
            'assignmentName': f'{course_name}大作业',
            'submittedAt': submitted_at,
            'submissionStatus': status,
            'materialReviewResult': review,
            'presentationResult': result,
            'schedulePublished': published,
            'reportDate': report_date,
            'requiredTaskCount': required,
            'completedRequiredTaskCount': done,
        }

    def test_maps_current_steps_and_excludes_draft_and_rejected_rounds(self):
        result = read_management_homework_status(self.request, user=self.user)

        self.assertEqual([item.submissionId for item in result.items],
                         ['approved', 'review', 'scheduled', 'passed'])
        self.assertEqual([item.status for item in result.items], [
            'pendingSchedule', 'pendingInspection', 'pendingPresentation', 'passed',
        ])
        self.assertEqual([item.currentStep for item in result.items], [3, 2, 4, 4])
        self.assertEqual(result.items[-1].prerequisites.model_dump(), {
            'studyTasksComplete': True, 'materialReviewPassed': True, 'presentationPassed': True,
        })
        self.assertEqual(result.items[2].reportDate, date(2026, 12, 20))
        self.assertEqual([course.id for course in result.courses], ['course-a', 'course-b'])
        self.reader.assert_called_once_with(
            self.engine.connect.return_value.__enter__.return_value, self.user.id,
        )
        self.engine.connect.return_value.__enter__.return_value.exec_driver_sql.assert_called_once_with(
            'set transaction isolation level repeatable read, read only'
        )

    def test_maps_real_statuses_and_chinese_results_to_the_same_steps(self):
        """真实账号库英文状态与中文审核结果不落成待核对或误判。"""
        self.reader.return_value = [
            self.row('real-review', 'submitted', 'course-a', 'C 语言',
                     datetime(2026, 12, 12, tzinfo=timezone.utc)),
            self.row('real-approved', 'minister_approved', 'course-b', '数字电路',
                     datetime(2026, 12, 11, tzinfo=timezone.utc), review='通过'),
            self.row('real-processing', 'processing', 'course-b', '数字电路',
                     datetime(2026, 12, 13, tzinfo=timezone.utc), review='通过',
                     published=True, report_date=date(2026, 12, 20)),
            self.row('real-passed', 'passed', 'course-a', 'C 语言',
                     datetime(2026, 12, 14, tzinfo=timezone.utc), review='通过',
                     result='通过', published=True, report_date=date(2026, 12, 15)),
        ]

        result = read_management_homework_status(self.request, user=self.user)

        self.assertEqual({item.submissionId: (item.status, item.currentStep) for item in result.items}, {
            'real-review': ('pendingInspection', 2),
            'real-approved': ('pendingSchedule', 3),
            'real-processing': ('pendingPresentation', 4),
            'real-passed': ('passed', 4),
        })
        self.assertTrue(all(item.prerequisites.materialReviewPassed
                            for item in result.items if item.submissionId != 'real-review'))

    def test_requires_department_head_before_reading(self):
        self.user.menu_scopes = ['ta']

        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)

        self.assertEqual(error.exception.status_code, 403)
        self.reader.assert_not_called()

    def test_ignores_legacy_unknown_status_without_hiding_real_applications(self):
        """全局名册里的旧测试状态不是当前申请，不能令真实待排期列表整体失败。"""
        legacy = self.row('legacy', '测试', 'course-c', '旧示例课程',
                          datetime(2026, 12, 1, tzinfo=timezone.utc), review='通过', published=True)
        self.reader.return_value = [self.rows[1], legacy]

        result = read_management_homework_status(self.request, user=self.user)

        self.assertEqual([(item.submissionId, item.status) for item in result.items],
                         [('approved', 'pendingSchedule')])
        self.assertEqual([course.id for course in result.courses], ['course-b'])

    def test_rejects_all_query_parameters(self):
        self.request.query_params = QueryParams('courseId=course-a')

        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)

        self.assertEqual(error.exception.status_code, 422)
        self.reader.assert_not_called()

    def test_missing_reader_and_database_failure_are_not_empty_results(self):
        del self.state.management_student_store.homework_status
        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

        self.state.management_student_store.homework_status = MagicMock(side_effect=SQLAlchemyError('sample'))
        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

    def test_rejects_duplicate_active_application_for_one_student_course(self):
        duplicate = dict(self.rows[0], submissionId='another', studentId=self.rows[0]['studentId'])
        self.reader.return_value = [self.rows[0], duplicate]

        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)

        self.assertEqual(error.exception.status_code, 503)

    def test_rejects_mismatched_enrollment_or_invalid_schedule(self):
        mismatch = dict(self.rows[0], scopeCourseId='course-b')
        self.reader.return_value = [mismatch]
        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

        invalid = dict(self.rows[2], schedulePublished=False)
        self.reader.return_value = [invalid]
        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)

        invalid_pass = dict(self.rows[3], schedulePublished=False)
        self.reader.return_value = [invalid_pass]
        with self.assertRaises(HTTPException) as error:
            read_management_homework_status(self.request, user=self.user)
        self.assertEqual(error.exception.status_code, 503)


if __name__ == '__main__':
    unittest.main()
