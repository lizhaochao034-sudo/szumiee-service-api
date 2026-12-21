"""汇报日期与时段共用：部长发布、改期、工作台、学员和助教使用同一存储语义。"""

from datetime import time as ClockTime
from typing import Literal

ReportPeriod = Literal['上午', '下午']


def report_period(value: ClockTime | None) -> ReportPeriod | None:
    """历史零点表示没有约定时段；保存的 08:00 或 14:00 才是已确认的上午或下午。"""
    if value is None or value.hour == 0 and value.minute == 0 and value.second == 0:
        return None
    return '上午' if value.hour < 12 else '下午'


def local_report_period(value):
    """从同一字段派生只读时段，兼容已发布的零点旧记录。"""
    return f"""(case when (({value} at time zone 'Asia/Shanghai')::time = time '00:00') then null
                    when (({value} at time zone 'Asia/Shanghai')::time < time '12:00') then '上午'
                    else '下午' end)"""
