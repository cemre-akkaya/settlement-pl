"""Per-order and per-SKU rollups, allocation of order-less charges,
and the reconciliation check that makes the numbers defensible."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .models import COMPONENTS, Capabilities, FinancialLine, PerOrder, PerSKU, SettlementGroup

ORDERLESS_COMPONENTS = ("storage", "advertising", "adjustment", "unmapped")


class ReconciliationError(Exception):
    pass


@dataclass
class ReconciliationReport:
    checks: list[dict] = field(default_factory=list)

    @property
    def failed(self) -> list[dict]:
        return [c for c in self.checks if not c["ok"]]

    def to_markdown(self) -> str:
        lines = ["# Reconciliation", "",
                 "| group | components sum | settlement total | residual | ok |",
                 "|-------|---------------:|-----------------:|---------:|:--:|"]
        for c in self.checks:
            lines.append(
                f"| {c['group_id']} | {c['component_sum']:.2f} | {c['total']:.2f} "
                f"| {c['residual']:+.2f} | {'yes' if c['ok'] else 'NO'} |"
            )
        for c in self.failed:
            lines.append("")
            lines.append(
                f"**{c['group_id']} residual {c['residual']:+.2f}** — largest "
                f"contributing component: {c['largest_component']} "
                f"({c['largest_component_amount']:+.2f})"
            )
        return "\n".join(lines) + "\n"


def per_order(lines: list[FinancialLine], currency: str) -> list[PerOrder]:
    by_order: dict[str, list[FinancialLine]] = defaultdict(list)
    for line in lines:
        if line.order_id:
            by_order[line.order_id].append(line)
    orders = []
    for order_id, order_lines in by_order.items():
        components = dict.fromkeys(COMPONENTS, 0.0)
        for line in order_lines:
            components[line.component] = round(
                components[line.component] + line.amount, 2
            )
        orders.append(
            PerOrder(
                order_id=order_id,
                purchase_date=min(line.posted_at for line in order_lines),
                sku_count=len({line.sku for line in order_lines if line.sku}),
                units=sum(line.quantity for line in order_lines),
                components=components,
                net_settlement=round(sum(line.amount for line in order_lines), 2),
                currency=currency,
                raw_lines=order_lines,
            )
        )
    return orders


def unattributed_pool(lines: list[FinancialLine]) -> dict[str, float]:
    pool: dict[str, float] = defaultdict(float)
    for line in lines:
        if not line.order_id:
            pool[line.component] = round(pool[line.component] + line.amount, 2)
    return dict(pool)


def per_sku(
    lines: list[FinancialLine],
    *,
    currency: str,
    capabilities: Capabilities,
    cost_table: dict[str, float] | None = None,
    freight_by_sku: dict[str, float] | None = None,
    freight_source_mix: dict[str, dict[str, float]] | None = None,
    allocation_basis: str = "none",
) -> list[PerSKU]:
    """The deliverable: a ranked list of loss-making SKUs, worst first."""
    cost_table = cost_table or {}
    freight_by_sku = freight_by_sku or {}
    freight_source_mix = freight_source_mix or {}

    by_sku: dict[str, list[FinancialLine]] = defaultdict(list)
    for line in lines:
        if line.sku:
            by_sku[line.sku].append(line)

    pool = unattributed_pool(lines)
    total_units = sum(
        line.quantity for sku_lines in by_sku.values() for line in sku_lines
    )
    total_revenue = sum(
        line.amount for sku_lines in by_sku.values() for line in sku_lines
        if line.component == "principal"
    )

    missing = set(capabilities.missing())
    skus: list[PerSKU] = []
    for sku, sku_lines in by_sku.items():
        components: dict[str, float | None] = {}
        for component in COMPONENTS:
            if component in missing:
                components[component] = None  # None, never 0.0
                continue
            components[component] = round(
                sum(line.amount for line in sku_lines if line.component == component), 2
            )
        units = sum(line.quantity for line in sku_lines)
        gross_revenue = float(components.get("principal") or 0.0)

        # opt-in allocation of the order-less pool; default is an honest
        # unallocated bucket, because a plausible-looking allocation is worse
        allocated = 0.0
        if allocation_basis == "units_shipped" and total_units:
            allocated = sum(pool.values()) * units / total_units
        elif allocation_basis == "revenue_share" and total_revenue:
            allocated = sum(pool.values()) * gross_revenue / total_revenue

        cogs = cost_table.get(sku)
        cogs_total = round(cogs * units, 2) if cogs is not None else None
        freight = freight_by_sku.get(sku)

        caveats = []
        if missing:
            caveats.append(
                f"source cannot populate: {', '.join(sorted(missing))}; margin "
                "excludes them"
            )
        mix = freight_source_mix.get(sku, {})
        estimated_share = mix.get("category_estimate", 0.0) + mix.get("global_estimate", 0.0)
        if estimated_share > 0.5:
            caveats.append(
                f"{estimated_share:.0%} of freight weight is estimated; margin "
                "ranking partly ranks guesses"
            )

        known_components = [v for v in components.values() if v is not None]
        margin = None
        margin_pct = None
        if cogs_total is not None:
            margin = round(
                sum(known_components) + allocated - cogs_total - (freight or 0.0), 2
            )
            margin_pct = round(margin / gross_revenue, 4) if gross_revenue else None

        refund_lines = [line for line in sku_lines if line.component == "refund_principal"]
        refunded_units = len({line.order_id for line in refund_lines})
        order_count = len({line.order_id for line in sku_lines if line.order_id})
        skus.append(
            PerSKU(
                sku=sku,
                asin=next((line.asin for line in sku_lines if line.asin), None),
                units=units,
                gross_revenue=round(gross_revenue, 2),
                components=components,
                cogs=cogs_total,
                freight=round(freight, 2) if freight is not None else None,
                gross_margin=margin,
                margin_pct=margin_pct,
                refund_rate=round(refunded_units / order_count, 4) if order_count else 0.0,
                currency=currency,
                allocation_basis=allocation_basis,
                weight_source_mix=mix,
                caveats=caveats,
            )
        )
    skus.sort(key=lambda s: (s.gross_margin if s.gross_margin is not None else 1e18))
    return skus


def reconcile(
    groups: list[SettlementGroup],
    lines: list[FinancialLine],
    *,
    tolerance_pct: float = 0.005,
    tolerance_abs: float = 1.0,
    strict: bool = False,
) -> ReconciliationReport:
    """sum(all component amounts) == the settlement total that hit the bank.

    Only closed groups are checked; open groups' totals still move.
    """
    report = ReconciliationReport()
    by_group: dict[str, list[FinancialLine]] = defaultdict(list)
    for line in lines:
        if line.settlement_group_id:
            by_group[line.settlement_group_id].append(line)

    for group in groups:
        if group.is_open:
            continue
        group_lines = by_group.get(group.group_id, [])
        component_sum = round(sum(line.amount for line in group_lines), 2)
        residual = round(component_sum - group.total, 2)
        tolerance = max(tolerance_abs, abs(group.total) * tolerance_pct)
        ok = abs(residual) <= tolerance

        by_component: dict[str, float] = defaultdict(float)
        for line in group_lines:
            by_component[line.component] += line.amount
        largest = max(by_component.items(), key=lambda kv: abs(kv[1]),
                      default=("(none)", 0.0))
        report.checks.append(
            {"group_id": group.group_id, "component_sum": component_sum,
             "total": group.total, "residual": residual, "ok": ok,
             "tolerance": round(tolerance, 2),
             "largest_component": largest[0],
             "largest_component_amount": round(largest[1], 2)}
        )
    if strict and report.failed:
        worst = report.failed[0]
        raise ReconciliationError(
            f"group {worst['group_id']} residual {worst['residual']:+.2f} exceeds "
            f"tolerance {worst['tolerance']:.2f}; largest contributing component "
            f"is {worst['largest_component']} ({worst['largest_component_amount']:+.2f})"
        )
    return report
