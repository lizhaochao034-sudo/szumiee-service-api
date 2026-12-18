"""核对文件元数据与未启用存储时的草稿行为，所有数据为内存样本。"""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException, Response
from pydantic import ValidationError

from app.api import homework
from app.api.materials import Assignment, UploadRequest


class MaterialTests(unittest.TestCase):
    """不依赖存储账号、网络或正式数据。"""

    def setUp(self):
        self.sample = dict(purpose='homework-material', courseId='course', assignmentId='work', draftScope='pilot',
                           fileType='ppt', fileName='汇报.pdf', contentType='application/pdf', size=12)

    def test_slide_types(self):
        """只接受主稿规定的三种演示文稿，扩展名不区分大小写。"""
        for name, media in [('汇报.PDF', 'application/pdf'), ('汇报.ppt', 'application/vnd.ms-powerpoint'),
                            ('汇报.PPTX', 'application/vnd.openxmlformats-officedocument.presentationml.presentation')]:
            with self.subTest(name=name):
                UploadRequest(**{**self.sample, 'fileName': name, 'contentType': media}).check_file()

    def test_mismatch_and_invalid_size(self):
        """先校验请求字段，再校验媒体类型与槽位。"""
        for change in [{'size': 0}, {'size': 1.5}, {'fileName': '文' * 121}, {'purpose': 'other'}]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                UploadRequest(**{**self.sample, **change})
        for change in [{'fileName': '材料.txt'}, {'fileType': 'video'}, {'fileName': '材料/汇报.pdf'}]:
            with self.subTest(change=change), self.assertRaises(HTTPException) as raised:
                UploadRequest(**{**self.sample, **change}).check_file()
            self.assertEqual(raised.exception.status_code, 400)

    def test_without_storage(self):
        """默认环境不签发、不写附件，读取本人空草稿不会误报上传已开启。"""
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=None)))
        engine = SimpleNamespace(connect=nullcontext, begin=nullcontext)
        with (patch.object(homework, 'current_account', return_value='pilot'),
              patch.object(homework.accounts, 'engine_for', return_value=engine),
              patch.object(homework, 'check_origin'), patch.object(homework, '_editable', return_value=None)):
            result = homework.read_draft(request, Response(), 'course', 'work')
            self.assertFalse(result.uploadsEnabled)
            self.assertIsNone(result.draft)
            with self.assertRaises(HTTPException) as issue:
                homework.issue_upload(request, Response(), UploadRequest(**self.sample))
            self.assertEqual(issue.exception.status_code, 503)
            change = homework.SaveDraft(assignmentId='work', draftScope='pilot', repoUrl=None, pptKey='pending')
            with self.assertRaises(HTTPException) as save:
                homework.save_draft(request, Response(), 'course', change)
            self.assertEqual(save.exception.status_code, 503)

    def test_unavailable_object_keeps_original_name(self):
        """存储不可用不能把已经关联的文件误报为从未保存。"""
        row = dict(ppt_oss_key='sample-object', ppt_original_name='汇报.pdf')
        item = homework._attachment(None, Assignment('pilot', 'course', 'work'), 'ppt', row)
        self.assertEqual(item.fileName, '汇报.pdf')
        self.assertIsNone(item.downloadUrl)

    def test_submit_only_saved_version(self):
        """提交版本精确到微秒并保留时区，不接收客户端附送的材料。"""
        body = dict(courseId='course', assignmentId='work', draftScope='pilot',
                    expectedUpdatedAt='2026-12-15T12:00:00.123456+08:00')
        self.assertEqual(homework.SubmitHomework(**body).expectedUpdatedAt.microsecond, 123456)
        for change in [{'expectedUpdatedAt': None}, {'expectedUpdatedAt': 100},
                       {'expectedUpdatedAt': '2026-12-15T12:00'},
                       {'repoUrl': 'https://example.org'}, {'pptKey': 'another'}, {'videoUrl': 'other'}]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                homework.SubmitHomework(**{**body, **change})

    def test_submit_checks_actual_files(self):
        """文件未完成、已丢失、归属不符或记录原名不同均不得送审。"""
        owner = Assignment('pilot', 'course', 'work')
        row = dict(repository_url='https://example.org/repo', ppt_oss_key='slides', ppt_original_name='汇报.pdf',
                   video_oss_key='demo', video_original_name='演示.mp4')
        store = Mock()
        names = {(owner, 'ppt', 'slides'): '汇报.pdf', (owner, 'video', 'demo'): '演示.mp4'}
        store.uploaded_name.side_effect = lambda *args: names.get(args)
        homework._check_materials(owner, store, row)
        for change in [{'ppt_oss_key': None}, {'video_oss_key': 'unavailable'}, {'ppt_oss_key': 'demo'},
                       {'video_original_name': '其他.mp4'}, {'repository_url': 'not-a-url'}, {'repository_url': None}]:
            with self.subTest(change=change), self.assertRaises(HTTPException) as raised:
                homework._check_materials(owner, store, {**row, **change})
            self.assertEqual(raised.exception.status_code, 409)
        with self.assertRaises(HTTPException) as unavailable:
            homework._check_materials(owner, None, row)
        self.assertEqual(unavailable.exception.status_code, 503)
