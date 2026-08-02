"""Config: marketplaces, components map, freight rates, tolerances.

No marketplace id, seller id, endpoint, freight rate or category weight
appears in source. Shipped example files are invented and labelled as such.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigError(ValueError):
    pass


# Documented default raw-type -> component map. Extensible via components.yml
# because marketplaces add fee types unannounced.
DEFAULT_COMPONENT_MAP: dict[str, str] = {
    "Principal": "principal",
    "Shipping": "shipping_revenue",
    "ShippingCharge": "shipping_revenue",
    "GiftWrap": "shipping_revenue",
    "PromotionDiscount": "promotion",
    "ShippingPromotionDiscount": "promotion",
    "Commission": "commission",
    "ReferralFee": "commission",
    "FBAPerUnitFulfillmentFee": "fulfilment_fee",
    "FulfillmentFee": "fulfilment_fee",
    "FBAWeightBasedFee": "weight_surcharge",
    "FBAStorageFee": "storage",
    "FBALongTermStorageFee": "storage",
    "StorageFee": "storage",
    "RefundPrincipal": "refund_principal",
    "RefundCommission": "refund_fee_reversal",
    "RefundedFee": "refund_fee_reversal",
    "Chargeback": "chargeback",
    "GuaranteeClaim": "chargeback",
    "Reimbursement": "reimbursement",
    "CompensatedClawback": "reimbursement",
    "AdvertisingFee": "advertising",
    "CostOfAdvertising": "advertising",
    "Tax": "tax_withheld",
    "TaxWithheld": "tax_withheld",
    "Adjustment": "adjustment",
    "Subscription": "adjustment",
}


@dataclass(frozen=True)
class Marketplace:
    key: str
    marketplace_id: str
    region: str
    currency: str


@dataclass(frozen=True)
class FreightConfig:
    mode: str = "per_shipment_actual"  # or per_kg_rate_card
    dim_divisor: float = 5000.0
    per_kg_rate_card: tuple[dict, ...] = ()
    fuel_pct: float = 0.0
    remote_area: float = 0.0
    fallback_weight_default_kg: float = 0.75
    fallback_weights_by_category: dict[str, float] = field(default_factory=dict)
    max_estimated_share_warn: float = 0.25


@dataclass(frozen=True)
class Config:
    marketplaces: dict[str, Marketplace] = field(default_factory=dict)
    component_map: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_COMPONENT_MAP)
    )
    freight: FreightConfig = field(default_factory=FreightConfig)
    reconcile_tolerance_pct: float = 0.005  # invented default
    reconcile_tolerance_abs: float = 1.0  # 1 currency unit
    allocation_basis: str = "none"  # deliberate default: honest unallocated bucket
    poll_initial_s: float = 10.0
    poll_factor: float = 1.5
    poll_cap_s: float = 120.0
    poll_deadline_s: float = 1200.0
    cache_dir: str = ".settlement_pl_cache"

    @classmethod
    def from_file(cls, path: str | Path) -> Config:
        data = yaml.safe_load(Path(path).read_text()) or {}
        marketplaces = {
            key: Marketplace(key=key, **spec)
            for key, spec in (data.get("marketplaces") or {}).items()
        }
        component_map = dict(DEFAULT_COMPONENT_MAP)
        component_map.update(data.get("components") or {})
        freight_raw = data.get("freight") or {}
        surcharges = freight_raw.get("surcharges") or {}
        fallback = freight_raw.get("fallback_weights_kg") or {}
        freight = FreightConfig(
            mode=freight_raw.get("mode", "per_shipment_actual"),
            dim_divisor=float(freight_raw.get("dim_divisor", 5000)),
            per_kg_rate_card=tuple(freight_raw.get("per_kg_rate_card", ())),
            fuel_pct=float(surcharges.get("fuel_pct", 0.0)),
            remote_area=float(surcharges.get("remote_area", 0.0)),
            fallback_weight_default_kg=float(fallback.get("default", 0.75)),
            fallback_weights_by_category=dict(fallback.get("category", {})),
            max_estimated_share_warn=float(
                freight_raw.get("max_estimated_share_warn", 0.25)
            ),
        )
        return cls(
            marketplaces=marketplaces,
            component_map=component_map,
            freight=freight,
            reconcile_tolerance_pct=float(data.get("reconcile_tolerance_pct", 0.005)),
            reconcile_tolerance_abs=float(data.get("reconcile_tolerance_abs", 1.0)),
            allocation_basis=data.get("allocation_basis", "none"),
        )

    def marketplace(self, key: str) -> Marketplace:
        if key not in self.marketplaces:
            raise ConfigError(
                f"marketplace {key!r} not in config; have {sorted(self.marketplaces)}. "
                "Add it to marketplaces.yml — no identifier is hardcoded in source."
            )
        return self.marketplaces[key]
