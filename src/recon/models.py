"""Core data structures: raw rows, components, outcomes and exceptions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any


class Status(str, Enum):
    MATCHED_EXACT = "MATCHED_EXACT"
    MATCHED_TOLERANCE = "MATCHED_TOLERANCE"
    MATCHED_GROUP = "MATCHED_GROUP"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    OUT_OF_PERIOD = "OUT_OF_PERIOD"
    FEE_UNRECORDED = "FEE_UNRECORDED"
    REFUND_UNRECORDED = "REFUND_UNRECORDED"
    DISPUTE_UNRECORDED = "DISPUTE_UNRECORDED"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    PARTIAL_PAYMENT = "PARTIAL_PAYMENT"
    TIMING_CUTOFF = "TIMING_CUTOFF"
    MISSING_IN_BANK = "MISSING_IN_BANK"
    MISSING_IN_PROCESSOR = "MISSING_IN_PROCESSOR"
    MISSING_IN_LEDGER = "MISSING_IN_LEDGER"
    DUPLICATE = "DUPLICATE"
    ID_CONFLICT = "ID_CONFLICT"
    AMBIGUOUS = "AMBIGUOUS"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    INVALID_RECORD = "INVALID_RECORD"
    WINDOW_INCOMPLETE = "WINDOW_INCOMPLETE"
    # Check-type exception; never a component status.
    COMPOSITION_MISMATCH = "COMPOSITION_MISMATCH"


MATCHED_STATUSES = frozenset({Status.MATCHED_EXACT, Status.MATCHED_TOLERANCE, Status.MATCHED_GROUP})
NEUTRAL_STATUSES = frozenset({Status.OUT_OF_SCOPE, Status.OUT_OF_PERIOD})
EXCEPTION_STATUSES = frozenset(set(Status) - MATCHED_STATUSES - NEUTRAL_STATUSES)
DIFF_STATUSES = frozenset({Status.AMOUNT_MISMATCH, Status.PARTIAL_PAYMENT, Status.COMPOSITION_MISMATCH})
# Statuses whose members share a match group (contract section 5).
GROUPED_STATUSES = frozenset(
    MATCHED_STATUSES
    | {Status.AMOUNT_MISMATCH, Status.PARTIAL_PAYMENT, Status.TIMING_CUTOFF, Status.FEE_UNRECORDED}
)

SOURCES = ("processor", "bank", "ledger")
ID_COLUMN = {"processor": "id", "bank": "bank_ref", "ledger": "entry_id"}

# processor reporting_category -> ledger type it is booked as
LEDGER_TYPE_FOR = {"charge": "Payment", "refund": "Refund", "dispute": "Journal"}


# Free-text columns per source, in evidence order: (customer column, text columns...).
CUSTOMER_COLUMN = {"processor": "customer_name", "bank": None, "ledger": "customer"}
TEXT_COLUMN = {"processor": "description", "bank": "description", "ledger": "memo"}


@dataclass
class RawRow:
    """One data row of an input file. `cells` keeps native values (str for CSV)."""

    source: str
    line: int
    cells: dict[str, Any]
    raw: dict[str, str]
    fields: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def raw_id(self) -> str:
        return (self.raw.get(ID_COLUMN[self.source]) or "").strip()

    def f(self, name: str, default: Any = None) -> Any:
        return self.fields.get(name, default)

    def raw_text(self, column: str | None) -> str:
        """Stripped original cell text ('' when the column is absent); works for invalid rows too."""
        return (self.raw.get(column) or "").strip() if column else ""

    @property
    def customer_text(self) -> str:
        return self.raw_text(CUSTOMER_COLUMN[self.source])

    @property
    def free_text(self) -> str:
        return self.raw_text(TEXT_COLUMN[self.source])


@dataclass(eq=False)
class Component:
    cid: str
    source: str
    kind: str
    layer: str
    local_date: date | None
    amount: Decimal | None
    row: RawRow
    category: str = ""  # processor reporting_category for processor components
    in_period: bool = True
    status: Status | None = None
    rule: str = ""
    match_group: str = ""
    diff: Decimal | None = None
    flags: set[str] = field(default_factory=set)
    # Date used for period flags instead of local_date (fee components: their payout's local date).
    flag_date: date | None = None

    def f(self, name: str, default: Any = None) -> Any:
        return self.row.fields.get(name, default)

    def __lt__(self, other: "Component") -> bool:
        return self.cid < other.cid

    def __hash__(self) -> int:
        return hash(self.cid)


@dataclass
class Outcome:
    """A status decision covering one or more components (one exception at most)."""

    status: Status
    rule: str
    layer: str
    members: list[Component]
    diff: Decimal | None = None
    grouped: bool = False
    detail: dict[str, Any] | None = None
    adjustment: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] | None = None
    # exception-only outcomes (PRE-2 exact duplicates, C-1) do not set member status
    exception_only: bool = False
    # When set, period ownership follows these dates instead of member dates (fee groups -> payout date).
    period_dates: list[date] | None = None


@dataclass
class ExceptionRecord:
    exception_id: str
    exception_type: str
    layer: str
    rule: str
    component_ids: list[str]
    diff: Decimal | None
    candidates: list[dict[str, Any]] | None
    proposed_adjustment: dict[str, Any] | None
    detail: dict[str, Any] | None


@dataclass
class CompositionItem:
    payout_component: str
    member_count: int
    member_net_sum: Decimal
    payout_amount: Decimal
    diff: Decimal
    members: list[str]

    @property
    def passed(self) -> bool:
        return self.diff == 0
