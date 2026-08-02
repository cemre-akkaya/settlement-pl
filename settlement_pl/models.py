"""The shared schema — the contract both sources emit, versioned."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

SCHEMA_VERSION = "1"

# The component vocabulary the whole library and all output speak.
COMPONENTS = (
    "principal",
    "shipping_revenue",
    "promotion",
    "commission",
    "fulfilment_fee",
    "weight_surcharge",
    "storage",
    "refund_principal",
    "refund_fee_reversal",
    "chargeback",
    "reimbursement",
    "advertising",
    "tax_withheld",
    "adjustment",
    "unmapped",
)


@dataclass(frozen=True)
class FinancialLine:
    posted_at: datetime
    component: str
    raw_type: str
    amount: float  # sign normalized ONCE at the boundary: charges +, fees/reversals -
    currency: str
    settlement_group_id: str | None = None
    order_id: str | None = None
    sku: str | None = None
    asin: str | None = None
    quantity: int = 0
    source: str = "spapi"
    is_estimated: bool = False


@dataclass(frozen=True)
class SettlementGroup:
    group_id: str
    period_start: datetime
    period_end: datetime
    status: str
    total: float  # converted total / fund transfer amount
    currency: str
    is_open: bool  # open groups' totals still move; excluded from reconciliation


@dataclass
class PerOrder:
    order_id: str
    purchase_date: datetime | None
    sku_count: int
    units: int
    components: dict[str, float]  # one entry per component in COMPONENTS
    net_settlement: float
    currency: str
    is_complete: bool = True
    raw_lines: list[FinancialLine] = field(default_factory=list)


@dataclass
class PerSKU:
    sku: str
    asin: str | None
    units: int
    gross_revenue: float
    components: dict[str, float | None]  # None = source cannot populate, NEVER 0.0
    cogs: float | None
    freight: float | None
    gross_margin: float | None
    margin_pct: float | None
    refund_rate: float
    currency: str
    allocation_basis: str = "none"
    weight_source_mix: dict[str, float] = field(default_factory=dict)
    caveats: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Capabilities:
    """Which components a source can populate. Missing components are None,
    never 0.0 — a zero commission column silently overstates margin."""

    components: frozenset[str]
    has_settlement_groups: bool = True

    def missing(self) -> tuple[str, ...]:
        return tuple(sorted(set(COMPONENTS) - {"unmapped"} - self.components))
