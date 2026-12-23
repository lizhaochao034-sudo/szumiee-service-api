"""从真实徽章颁发记录读取本人奖章，不推断未接入的项目来源。"""

import sqlalchemy as sa

from app.api.achievements import BadgeDetail, MemberProject
from app.core.accounts import BUSINESS_SCHEMA


class AccountAchievementStore:
    """按账号读取已颁发奖章；项目来源尚未接入时明确返回未知。"""

    def badges(self, connection, account_id: str) -> list[BadgeDetail]:
        """把每条徽章颁发记录映射为一条奖章明细。

        真实徽章表的唯一约束限定同一账号同一徽章只能颁发一次，因此每条
        有效颁发记录就是一枚奖章；原因取自后台颁发时保存的可选说明。

        Args:
            connection: 已开启只读快照的数据库连接。
            account_id: 来自登录会话的本人账号标识。

        Returns:
            按颁发时间、颁发标识升序排列的本人奖章明细，空列表表示确无颁发记录。
        """
        rows = connection.execute(sa.text(f"""
            select award.badge_award_id as id, badge.name, meta.reason
            from {BUSINESS_SCHEMA}.badge_award award
            join {BUSINESS_SCHEMA}.badge badge
              on badge.badge_id = award.badge_id
            left join {BUSINESS_SCHEMA}.admin_badge_award_meta meta
              on meta.badge_award_id = award.badge_award_id
            where award.owner_id = :account_id
            order by award.awarded_at, award.badge_award_id
        """), {'account_id': account_id}).mappings().all()
        return [
            BadgeDetail(id=row['id'], name=row['name'], reason=row['reason'], count=1)
            for row in rows
        ]

    def projects(self, connection, account_id: str) -> list[MemberProject] | None:
        """真实库尚无本人项目来源时返回未知，与已知没有项目分开。"""
        return None
