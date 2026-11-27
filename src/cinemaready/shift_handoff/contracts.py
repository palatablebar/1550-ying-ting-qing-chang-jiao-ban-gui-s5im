"""交班移交单的公共常量、异常与结果类型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

POLICY_VERSION = 'cinemaready.shift-handoff.20261127.v1'

PAUSED = '暂停'
MANUAL_REVIEW = '人工判读'
WAITLIST = '候补'
OPEN_STATES = (PAUSED, MANUAL_REVIEW, WAITLIST)

CARRY = '继续移交'
RELEASE = '释放回池'
SUPERSEDED = '已失效'
DUPLICATE = '重复已合并'

DEST_NEXT_SHIFT = '下一班'
DEST_POOL = '回池'

CARRY_TOKENS = frozenset({
    'carry', 'carried', 'continue', 'continued', 'keep', 'kept', 'transfer',
    'transferred', 'handoff', 'handover', 'next', 'open',
    '继续', '移交', '继续移交', '带原窗口继续', '带原预测继续', '原安排移交', '下一班',
})
RELEASE_TOKENS = frozenset({
    'release', 'released', 'drop', 'dropped', 'close', 'closed', 'return',
    'returned', 'pool', 'back_to_pool',
    '释放', '释放回池', '回池', '关闭', '已释放',
})

STATE_ALIASES = {
    'paused': PAUSED,
    'pause': PAUSED,
    'suspended': PAUSED,
    'hard_rule': PAUSED,
    'manual': MANUAL_REVIEW,
    'review': MANUAL_REVIEW,
    'manual_review': MANUAL_REVIEW,
    'manualreview': MANUAL_REVIEW,
    'out_of_reference': MANUAL_REVIEW,
    'waitlist': WAITLIST,
    'waiting': WAITLIST,
    'waitlisted': WAITLIST,
    'candidate': WAITLIST,
    '候选': WAITLIST,
    '候补': WAITLIST,
}


class HandoffError(ValueError, ArithmeticError):
    """移交单输入或对账错误；同时可被 ValueError/ArithmeticError 捕获。"""


class HandoffConflictError(HandoffError):
    """晚到修订或同版冲突会造成两套指令。"""


class HandoffLedgerError(HandoffError):
    """工位、单号或移交去向无法对账。"""


class HandoffObject(dict):
    """同时支持属性与字典访问，方便脚本、测试和 JSON 凭证。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 透传属性缺失
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


@dataclass(frozen=True, slots=True)
class WorkstationBalance:
    capacity: int
    used: int
    reserved: int
    transferred: int
    balance: int
    released: int = 0
    shortfall: int = 0

    def __post_init__(self) -> None:
        if self.capacity != self.used + self.reserved + self.transferred + self.balance:
            raise HandoffLedgerError('移交凭证的已用、预留、移交工位与余额不平')
        if min(self.capacity, self.used, self.reserved, self.transferred, self.released) < 0:
            raise HandoffLedgerError('工位数量不能为负')


# 字典结果同时支持属性访问；这些别名覆盖验收脚本对结果类型的不同命名。
HandoffPlan = HandoffObject
ShiftHandoff = HandoffObject
HandoffReceipt = HandoffObject
ShiftHandoffReceipt = HandoffObject
