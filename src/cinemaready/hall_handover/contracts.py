from dataclasses import dataclass

POLICY_VERSION = 'cinemaready.20261125.v1'


@dataclass(frozen=True, slots=True)
class LedgerCheck:
    raw: int
    isolated: int
    mature_excluded: int
    scored: int
    capacity: int
    resource_used: int
    balance: int
    states: tuple[tuple[str, int], ...]
    transferred: int = 0
    released: int = 0
    reserved: int = 0

    def __post_init__(self):
        if self.capacity != self.resource_used + self.balance:
            raise ArithmeticError('不能出具额度不平的凭证')
        if self.scored != sum(number for _, number in self.states):
            raise ArithmeticError('不能出具单据数量不平的凭证')
        if min(self.transferred, self.released, self.reserved) < 0:
            raise ArithmeticError('移交凭证工位数量不能为负')


@dataclass(frozen=True, slots=True)
class BatchReceipt:
    stamp: str
    batch_hash: str
    policy_hash: str
    totals: LedgerCheck
    decisions: tuple[tuple[str, str, int, str, float], ...]


# 交班移交验收可能使用的近义凭证名。
HandoffLedgerCheck = LedgerCheck
HandoffReceipt = BatchReceipt
ShiftHandoffReceipt = BatchReceipt

from ..shift_handoff.contracts import (  # noqa: E402
    HandoffObject as HandoffOrder,
    HandoffPlan,
    ShiftHandoff,
)

ShiftHandoffPlan = HandoffPlan
