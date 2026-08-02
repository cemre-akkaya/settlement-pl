"""Sources: SP-API and the warehouse fallback, one shared output schema.

The fallback is a first-class execution mode, not an escape hatch — the
difference between a blocked project and a delivered one when credentials
are pending or the analysis predates API access. Both sources emit the
identical schema, protected by a source-equivalence golden test.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .config import Config, Marketplace
from .decompose import decompose_events, map_component
from .models import COMPONENTS, Capabilities, FinancialLine, SettlementGroup
from .spapi import SpApiClient

CLOSED_STATUSES = {"Closed", "Settled", "CLOSED"}


class SPAPISource:
    name = "spapi"

    def __init__(self, client: SpApiClient, marketplace: Marketplace, config: Config) -> None:
        self.client = client
        self.marketplace = marketplace
        self.config = config

    def capabilities(self) -> Capabilities:
        return Capabilities(components=frozenset(COMPONENTS))

    def fetch_settlements(self, start: str, end: str) -> list[SettlementGroup]:
        groups = []
        for raw in self.client.list_financial_event_groups(start, end):
            status = raw.get("ProcessingStatus", "Open")
            total = raw.get("ConvertedTotal") or raw.get("OriginalTotal") or {}
            groups.append(
                SettlementGroup(
                    group_id=raw["FinancialEventGroupId"],
                    period_start=_ts(raw.get("FinancialEventGroupStart")),
                    period_end=_ts(raw.get("FinancialEventGroupEnd")),
                    status=status,
                    total=float(total.get("CurrencyAmount", 0.0)),
                    currency=total.get("CurrencyCode", self.marketplace.currency),
                    is_open=status not in CLOSED_STATUSES,
                )
            )
        return groups

    def fetch_lines(self, start: str, end: str) -> list[FinancialLine]:
        lines: list[FinancialLine] = []
        for group in self.fetch_settlements(start, end):
            for events in self.client.list_financial_events_by_group(group.group_id):
                lines.extend(
                    decompose_events(
                        events,
                        component_map=self.config.component_map,
                        currency=self.marketplace.currency,
                        group_id=group.group_id,
                    )
                )
        return lines


@dataclass
class WarehouseMapping:
    """Column mapping for the warehouse fallback."""

    columns: dict[str, str]  # FinancialLine field -> warehouse column
    components_available: tuple[str, ...]  # which components the warehouse holds
    sql_lines: str = "SELECT * FROM financial_lines"
    sql_settlements: str | None = None

    @classmethod
    def from_file(cls, path: str | Path) -> WarehouseMapping:
        data = yaml.safe_load(Path(path).read_text()) or {}
        return cls(
            columns=dict(data.get("columns", {})),
            components_available=tuple(data.get("components_available", COMPONENTS)),
            sql_lines=data.get("sql_lines", "SELECT * FROM financial_lines"),
            sql_settlements=data.get("sql_settlements"),
        )


class WarehouseSource:
    name = "warehouse"

    def __init__(
        self,
        query_fn: Callable[[str], list[dict[str, Any]]],
        mapping: WarehouseMapping,
        *,
        config: Config,
        currency: str,
    ) -> None:
        self.query_fn = query_fn
        self.mapping = mapping
        self.config = config
        self.currency = currency

    def capabilities(self) -> Capabilities:
        return Capabilities(
            components=frozenset(self.mapping.components_available),
            has_settlement_groups=self.mapping.sql_settlements is not None,
        )

    def _col(self, row: dict, name: str, default=None):
        return row.get(self.mapping.columns.get(name, name), default)

    def fetch_lines(self, start: str, end: str) -> list[FinancialLine]:
        lines = []
        for row in self.query_fn(self.mapping.sql_lines):
            posted = self._col(row, "posted_at")
            posted_dt = _ts(posted) if isinstance(posted, str) else posted
            if posted_dt is None or not (start <= posted_dt.isoformat() <= end + "~"):
                continue
            raw_type = str(self._col(row, "raw_type", "warehouse_line"))
            component = self._col(row, "component") or map_component(
                raw_type, self.config.component_map
            )
            lines.append(
                FinancialLine(
                    posted_at=posted_dt,
                    component=component,
                    raw_type=raw_type,
                    amount=float(self._col(row, "amount", 0.0)),
                    currency=self.currency,
                    settlement_group_id=self._col(row, "settlement_group_id"),
                    order_id=self._col(row, "order_id"),
                    sku=self._col(row, "sku"),
                    asin=self._col(row, "asin"),
                    quantity=int(self._col(row, "quantity", 0) or 0),
                    source=self.name,
                )
            )
        return lines

    def fetch_settlements(self, start: str, end: str) -> list[SettlementGroup]:
        if self.mapping.sql_settlements is None:
            return []
        groups = []
        for row in self.query_fn(self.mapping.sql_settlements):
            groups.append(
                SettlementGroup(
                    group_id=str(self._col(row, "group_id")),
                    period_start=_ts(str(self._col(row, "period_start"))),
                    period_end=_ts(str(self._col(row, "period_end"))),
                    status=str(self._col(row, "status", "Closed")),
                    total=float(self._col(row, "total", 0.0)),
                    currency=self.currency,
                    is_open=str(self._col(row, "status", "Closed")) not in CLOSED_STATUSES,
                )
            )
        return groups


def _ts(raw: str | None) -> datetime:
    if not raw:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return datetime.fromisoformat(str(raw))
