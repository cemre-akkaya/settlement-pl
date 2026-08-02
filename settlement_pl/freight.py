"""Weight-based freight attribution.

Freight Amazon never sees: ignoring it makes every SKU look profitable;
spreading it evenly makes heavy SKUs look fine and light SKUs look bad —
the exact inversion of reality. Allocation is by weight share, with a
documented fallback chain and conservation asserted in tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import FreightConfig

WEIGHT_SOURCES = ("declared", "catalog", "marketplace_catalog",
                  "category_estimate", "global_estimate")


@dataclass
class ShipmentLine:
    sku: str
    quantity: int
    declared_weight_kg: float | None = None
    catalog_weight_kg: float | None = None
    marketplace_weight_kg: float | None = None
    category: str | None = None
    dimensions_cm: tuple[float, float, float] | None = None  # l, w, h


@dataclass
class Shipment:
    shipment_id: str
    freight_total: float
    lines: list[ShipmentLine]


@dataclass
class FreightReport:
    freight_by_sku: dict[str, float] = field(default_factory=dict)
    source_share: dict[str, float] = field(default_factory=dict)  # weight source -> share
    source_mix_by_sku: dict[str, dict[str, float]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def estimated_share(self) -> float:
        return self.source_share.get("category_estimate", 0.0) + self.source_share.get(
            "global_estimate", 0.0
        )


def resolve_weight(line: ShipmentLine, config: FreightConfig) -> tuple[float, str]:
    """Fallback chain, first available wins; the source is recorded."""
    if line.declared_weight_kg is not None:
        return line.declared_weight_kg, "declared"  # what was billed: most trustworthy
    if line.catalog_weight_kg is not None:
        return line.catalog_weight_kg, "catalog"
    if line.marketplace_weight_kg is not None:
        return line.marketplace_weight_kg, "marketplace_catalog"
    if line.category and line.category in config.fallback_weights_by_category:
        return config.fallback_weights_by_category[line.category], "category_estimate"
    return config.fallback_weight_default_kg, "global_estimate"


def chargeable_weight(line: ShipmentLine, actual_kg: float, config: FreightConfig) -> float:
    if line.dimensions_cm is None:
        return actual_kg
    length, width, height = line.dimensions_cm
    volumetric = (length * width * height) / config.dim_divisor
    return max(actual_kg, volumetric)


def allocate(shipments: list[Shipment], config: FreightConfig) -> FreightReport:
    report = FreightReport()
    weight_by_source: dict[str, float] = dict.fromkeys(WEIGHT_SOURCES, 0.0)
    total_weight_all = 0.0

    for shipment in shipments:
        weights = []
        for line in shipment.lines:
            unit_weight, source = resolve_weight(line, config)
            per_unit = chargeable_weight(line, unit_weight, config)
            line_weight = per_unit * line.quantity
            weights.append((line, line_weight, source))
            weight_by_source[source] += line_weight
            total_weight_all += line_weight
        total_weight = sum(w for _, w, _ in weights)
        if total_weight <= 0:
            continue
        for line, line_weight, source in weights:
            share = shipment.freight_total * line_weight / total_weight
            report.freight_by_sku[line.sku] = round(
                report.freight_by_sku.get(line.sku, 0.0) + share, 6
            )
            mix = report.source_mix_by_sku.setdefault(line.sku, {})
            mix[source] = mix.get(source, 0.0) + line_weight

    for sku, mix in report.source_mix_by_sku.items():
        total = sum(mix.values())
        report.source_mix_by_sku[sku] = {
            source: round(weight / total, 4) for source, weight in mix.items()
        }
    if total_weight_all:
        report.source_share = {
            source: round(weight / total_weight_all, 4)
            for source, weight in weight_by_source.items()
            if weight
        }
    if report.estimated_share > config.max_estimated_share_warn:
        report.warnings.append(
            f"{report.estimated_share:.0%} of allocated freight weight is "
            f"estimate-derived (ceiling {config.max_estimated_share_warn:.0%}): a "
            "margin ranking built mostly on guessed weights ranks guesses"
        )
    # round exported values after conservation is intact
    report.freight_by_sku = {
        sku: round(value, 2) for sku, value in report.freight_by_sku.items()
    }
    return report
