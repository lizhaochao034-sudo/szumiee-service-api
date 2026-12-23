"""把真实账号库与旧隔离样本的作业状态归一为界面使用的办理阶段。"""

from typing import Literal

HomeworkStage = Literal['review', 'approved', 'scheduled', 'passed', 'rejected']

_STAGES: dict[str, HomeworkStage] = {
    'review': 'review', '审核中': 'review', '待审核': 'review',
    'submitted': 'review',
    'approved': 'approved', 'reviewed': 'approved', '材料已通过': 'approved',
    'minister_approved': 'approved',
    'scheduled': 'scheduled', '已排期': 'scheduled',
    'processing': 'scheduled',
    'passed': 'passed', '通过': 'passed',
    'rejected': 'rejected', '未通过': 'rejected', '退回': 'rejected', '不通过': 'rejected',
}

_REAL_TARGETS: dict[HomeworkStage, str] = {
    'review': 'submitted', 'approved': 'minister_approved', 'scheduled': 'processing',
    'passed': 'passed', 'rejected': 'rejected',
}
_LEGACY_TARGETS: dict[HomeworkStage, str] = {
    'review': 'review', 'approved': 'approved', 'scheduled': 'scheduled',
    'passed': 'passed', 'rejected': 'rejected',
}
_REAL_STATUSES = frozenset({'submitted', 'minister_approved', 'processing', 'passed', 'rejected'})
_STATUS_FAMILIES: dict[HomeworkStage, tuple[str, ...]] = {
    stage: tuple(value for value, mapped in _STAGES.items() if mapped == stage)
    for stage in _REAL_TARGETS
}
_REJECTED_RESULTS = frozenset({'reject', '不通过'})
_PASSED_RESULTS = frozenset({'pass', '通过'})


def normalize_homework_status(value: str | None) -> HomeworkStage | None:
    """返回稳定的办理阶段；空值、测试值或未知值不做猜测。"""
    if not value:
        return None
    return _STAGES.get(value.strip().lower())


def display_homework_status(value: str | None) -> str | None:
    """只把真实账号库的五态转成界面契约值，旧样本的原始标签保持不变。"""
    if value and value.strip() in _REAL_STATUSES:
        return _STAGES[value.strip()]
    return value


def homework_transition(current: str, target: HomeworkStage) -> str:
    """按当前记录所在的状态族选择写入值，兼容旧隔离样本与真实账号库。"""
    return (_REAL_TARGETS if current in _REAL_STATUSES else _LEGACY_TARGETS)[target]


def homework_status_values(stage: HomeworkStage) -> tuple[str, ...]:
    """列出可读取同一办理阶段的状态原文，供只读查询兼容新旧数据。"""
    return _STATUS_FAMILIES[stage]


def is_real_homework_status(current: str) -> bool:
    """当前记录属于真实账号库枚举时，写入它也使用真实值。"""
    return current in _REAL_STATUSES


def homework_result(current: str, passed: bool) -> str:
    """真实库沿用现有中文结论，旧隔离样本继续写英文结论。"""
    if current in _REAL_STATUSES:
        return '通过' if passed else '不通过'
    return 'pass' if passed else 'reject'


def material_review_passed(value: str | None) -> bool:
    """真实库与旧样本的材料通过结论均可识别，空值不视为通过。"""
    return value in _PASSED_RESULTS


def material_review_rejected(value: str | None) -> bool:
    """只把明确的材料退回结论视为不通过。"""
    return value in _REJECTED_RESULTS
