"""Decompose typed SP-API financial events into the flat FinancialLine stream.

Two invariants:
- Sign convention is normalized ONCE, here: charges positive, fees and
  reversals negative. Mixed conventions across event families is the defect
  that silently halves a fee total.
- Unknown event types and unknown fee-type strings are NEVER dropped. They
  land in component="unmapped" carrying the raw type, and appear in the
  reconciliation residual. A pipeline that discards what it does not
  recognise cannot reconcile — and reconciliation is the whole point.
"""

from __future__ import annotations

from datetime import UTC, datetime

from .models import FinancialLine

REFUND_COMPONENT_OVERRIDES = {
    "principal": "refund_principal",
    "commission": "refund_fee_reversal",
    "fulfilment_fee": "refund_fee_reversal",
}


def _amount(money: dict | None) -> float:
    if not money:
        return 0.0
    return float(money.get("CurrencyAmount", 0.0))


def _currency(money: dict | None, default: str) -> str:
    return (money or {}).get("CurrencyCode", default)


def _posted(raw: str | None) -> datetime:
    if not raw:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return datetime.fromisoformat(raw)


def map_component(raw_type: str, component_map: dict[str, str]) -> str:
    return component_map.get(raw_type, "unmapped")


def decompose_events(
    events: dict,
    *,
    component_map: dict[str, str],
    currency: str,
    group_id: str | None = None,
) -> list[FinancialLine]:
    lines: list[FinancialLine] = []

    def emit(*, raw_type, amount, order_id=None, sku=None, posted=None, quantity=0,
             component=None, sign=1.0):
        lines.append(
            FinancialLine(
                posted_at=posted or datetime(1970, 1, 1, tzinfo=UTC),
                component=component or map_component(raw_type, component_map),
                raw_type=raw_type,
                amount=sign * amount,
                currency=currency,
                settlement_group_id=group_id,
                order_id=order_id,
                sku=sku,
                quantity=quantity,
            )
        )

    # ---- shipment events: charges +, fees - --------------------------
    for event in events.get("ShipmentEventList", []):
        order_id = event.get("AmazonOrderId")
        posted = _posted(event.get("PostedDate"))
        for item in event.get("ShipmentItemList", []):
            sku = item.get("SellerSKU")
            quantity = int(item.get("QuantityShipped", 0))
            for charge in item.get("ItemChargeList", []):
                raw_type = charge.get("ChargeType", "UnknownCharge")
                # quantity rides on the principal line only, so unit counts
                # sum once per item instead of once per charge type
                is_principal = map_component(raw_type, component_map) == "principal"
                emit(raw_type=raw_type,
                     amount=abs(_amount(charge.get("ChargeAmount"))),
                     order_id=order_id, sku=sku, posted=posted,
                     quantity=quantity if is_principal else 0,
                     sign=+1.0)
            for fee in item.get("ItemFeeList", []):
                emit(raw_type=fee.get("FeeType", "UnknownFee"),
                     amount=abs(_amount(fee.get("FeeAmount"))),
                     order_id=order_id, sku=sku, posted=posted, sign=-1.0)
            for tax in item.get("ItemTaxWithheldList", []):
                for withheld in tax.get("TaxesWithheld", []):
                    emit(raw_type=withheld.get("ChargeType", "TaxWithheld"),
                         amount=abs(_amount(withheld.get("ChargeAmount"))),
                         order_id=order_id, sku=sku, posted=posted,
                         component="tax_withheld", sign=-1.0)

    # ---- refund events: principal returns -, fee reversals + ---------
    for event in events.get("RefundEventList", []):
        order_id = event.get("AmazonOrderId")
        posted = _posted(event.get("PostedDate"))
        for item in event.get("ShipmentItemAdjustmentList", []):
            sku = item.get("SellerSKU")
            for charge in item.get("ItemChargeAdjustmentList", []):
                raw_type = charge.get("ChargeType", "UnknownCharge")
                base = map_component(raw_type, component_map)
                emit(raw_type=f"Refund{raw_type}",
                     amount=abs(_amount(charge.get("ChargeAmount"))),
                     order_id=order_id, sku=sku, posted=posted,
                     component=REFUND_COMPONENT_OVERRIDES.get(base, "refund_principal"),
                     sign=-1.0)
            for fee in item.get("ItemFeeAdjustmentList", []):
                # partial fee reversal comes back as a POSITIVE line: money
                # returned to the seller, usually less than the original fee
                emit(raw_type=f"Refunded{fee.get('FeeType', 'Fee')}",
                     amount=abs(_amount(fee.get("FeeAmount"))),
                     order_id=order_id, sku=sku, posted=posted,
                     component="refund_fee_reversal", sign=+1.0)

    # ---- service fees ------------------------------------------------
    for event in events.get("ServiceFeeEventList", []):
        order_id = event.get("AmazonOrderId")
        for fee in event.get("FeeList", []):
            emit(raw_type=fee.get("FeeType", "UnknownServiceFee"),
                 amount=abs(_amount(fee.get("FeeAmount"))),
                 order_id=order_id, sign=-1.0)

    # ---- adjustments (reimbursements keep their true sign) -----------
    for event in events.get("AdjustmentEventList", []):
        raw_type = event.get("AdjustmentType", "Adjustment")
        posted = _posted(event.get("PostedDate"))
        amount = _amount(event.get("AdjustmentAmount"))
        component = map_component(raw_type, component_map)
        if component == "unmapped" and raw_type not in component_map:
            component = "reimbursement" if amount > 0 else "adjustment"
        emit(raw_type=raw_type, amount=amount, posted=posted,
             component=component, sign=+1.0)

    # ---- guarantee claims / chargebacks ------------------------------
    for event in events.get("GuaranteeClaimEventList", []) + events.get(
        "ChargebackEventList", []
    ):
        order_id = event.get("AmazonOrderId")
        posted = _posted(event.get("PostedDate"))
        for item in event.get("ShipmentItemAdjustmentList", []):
            for charge in item.get("ItemChargeAdjustmentList", []):
                emit(raw_type=charge.get("ChargeType", "GuaranteeClaim"),
                     amount=abs(_amount(charge.get("ChargeAmount"))),
                     order_id=order_id, sku=item.get("SellerSKU"), posted=posted,
                     component="chargeback", sign=-1.0)

    # ---- anything else typed that we do not recognise ----------------
    known = {
        "ShipmentEventList", "RefundEventList", "ServiceFeeEventList",
        "AdjustmentEventList", "GuaranteeClaimEventList", "ChargebackEventList",
    }
    for family, entries in events.items():
        if family in known or not isinstance(entries, list):
            continue
        for event in entries:
            amount = _amount(event.get("Amount") or event.get("AdjustmentAmount"))
            emit(raw_type=f"{family}", amount=amount,
                 order_id=event.get("AmazonOrderId"),
                 posted=_posted(event.get("PostedDate")),
                 component="unmapped", sign=+1.0)

    return lines
