"""settlement-pl: which of my SKUs actually lose money."""

from __future__ import annotations

from .auth import CredentialError, Credentials, Secret, verify_credentials
from .config import Config, ConfigError, Marketplace
from .decompose import decompose_events
from .freight import FreightReport, Shipment, ShipmentLine, allocate
from .models import (
    COMPONENTS,
    SCHEMA_VERSION,
    Capabilities,
    FinancialLine,
    PerOrder,
    PerSKU,
    SettlementGroup,
)
from .rollup import (
    ReconciliationError,
    ReconciliationReport,
    per_order,
    per_sku,
    reconcile,
    unattributed_pool,
)
from .sources import SPAPISource, WarehouseMapping, WarehouseSource
from .spapi import RateLimiter, ReportFailed, ReportTimeout, SpApiClient, SpApiError

__version__ = "0.1.0"


class SettlementPL:
    """Facade: same object, same methods, whichever source is behind it."""

    def __init__(self, source, config: Config, *, currency: str | None = None) -> None:
        self.source = source
        self.config = config
        self.currency = currency or getattr(
            getattr(source, "marketplace", None), "currency", "USD"
        )

    def capabilities(self) -> Capabilities:
        return self.source.capabilities()

    def settlement_groups(self, start: str, end: str) -> list[SettlementGroup]:
        return self.source.fetch_settlements(start, end)

    def lines(self, start: str, end: str) -> list[FinancialLine]:
        return self.source.fetch_lines(start, end)

    def per_order(self, start: str, end: str) -> list[PerOrder]:
        return per_order(self.lines(start, end), self.currency)

    def per_sku(
        self,
        start: str,
        end: str,
        *,
        cost_table: dict[str, float] | None = None,
        shipments: list[Shipment] | None = None,
    ) -> list[PerSKU]:
        freight_report = allocate(shipments or [], self.config.freight)
        return per_sku(
            self.lines(start, end),
            currency=self.currency,
            capabilities=self.capabilities(),
            cost_table=cost_table,
            freight_by_sku=freight_report.freight_by_sku,
            freight_source_mix=freight_report.source_mix_by_sku,
            allocation_basis=self.config.allocation_basis,
        )

    def reconcile(self, start: str, end: str, *, strict: bool = False) -> ReconciliationReport:
        capabilities = self.capabilities()
        if capabilities.missing():
            # never reconcile against an incomplete decomposition
            report = ReconciliationReport()
            report.checks.append(
                {"group_id": "(skipped)", "component_sum": 0.0, "total": 0.0,
                 "residual": 0.0, "ok": True, "tolerance": 0.0,
                 "largest_component": (
                     "reconciliation skipped: source cannot populate "
                     + ", ".join(capabilities.missing())
                 ),
                 "largest_component_amount": 0.0}
            )
            return report
        return reconcile(
            self.settlement_groups(start, end),
            self.lines(start, end),
            tolerance_pct=self.config.reconcile_tolerance_pct,
            tolerance_abs=self.config.reconcile_tolerance_abs,
            strict=strict,
        )


__all__ = [
    "COMPONENTS",
    "SCHEMA_VERSION",
    "Capabilities",
    "Config",
    "ConfigError",
    "CredentialError",
    "Credentials",
    "FinancialLine",
    "FreightReport",
    "Marketplace",
    "PerOrder",
    "PerSKU",
    "RateLimiter",
    "ReconciliationError",
    "ReconciliationReport",
    "ReportFailed",
    "ReportTimeout",
    "SPAPISource",
    "Secret",
    "SettlementGroup",
    "SettlementPL",
    "Shipment",
    "ShipmentLine",
    "SpApiClient",
    "SpApiError",
    "WarehouseMapping",
    "WarehouseSource",
    "allocate",
    "decompose_events",
    "per_order",
    "per_sku",
    "reconcile",
    "unattributed_pool",
    "verify_credentials",
]
