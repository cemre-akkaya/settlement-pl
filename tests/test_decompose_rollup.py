from datetime import UTC, datetime

import pytest

from settlement_pl import (
    COMPONENTS,
    Capabilities,
    FinancialLine,
    ReconciliationError,
    SettlementGroup,
    decompose_events,
    per_order,
    per_sku,
    reconcile,
    unattributed_pool,
)

from .conftest import EVENTS


def decompose(config, events=None):
    return decompose_events(events or EVENTS, component_map=config.component_map,
                            currency="EUR", group_id="GROUP-0001")


class TestDecomposition:
    def test_shipment_charges_positive_fees_negative(self, config):
        lines = decompose(config)
        principal = next(line for line in lines if line.component == "principal")
        commission = next(line for line in lines if line.component == "commission")
        fulfilment = next(line for line in lines if line.component == "fulfilment_fee")
        assert principal.amount == 60.0
        assert commission.amount == -9.0
        assert fulfilment.amount == -6.5

    def test_unknown_fee_type_lands_in_unmapped_not_dropped(self, config):
        lines = decompose(config)
        mystery = [line for line in lines if line.raw_type == "MysteryNewFee2031"]
        assert len(mystery) == 1
        assert mystery[0].component == "unmapped"
        assert mystery[0].amount == -1.25  # sign preserved so it hits the residual

    def test_partial_fee_reversal_nets_correctly(self, config):
        """The case that most often reads as a rounding error and is not:
        the refund returns 30.00 principal but only 3.60 of the commission."""
        lines = decompose(config)
        refund_principal = sum(line.amount for line in lines
                               if line.component == "refund_principal")
        reversal = sum(line.amount for line in lines
                       if line.component == "refund_fee_reversal")
        assert refund_principal == -30.0
        assert reversal == 3.6  # partial: less than the 4.50 proportional share

    def test_tax_withheld_is_its_own_component(self, config):
        lines = decompose(config)
        tax = [line for line in lines if line.component == "tax_withheld"]
        assert len(tax) == 1 and tax[0].amount == -3.0  # never silently netted

    def test_service_fee_negative_orderless(self, config):
        lines = decompose(config)
        subscription = next(line for line in lines if line.raw_type == "Subscription")
        assert subscription.amount == -39.0
        assert subscription.order_id is None

    def test_reimbursement_positive(self, config):
        lines = decompose(config)
        reimbursement = next(line for line in lines
                             if line.component == "reimbursement")
        assert reimbursement.amount == 12.0

    def test_guarantee_claim_negative(self, config):
        lines = decompose(config)
        claim = next(line for line in lines if line.component == "chargeback")
        assert claim.amount == -25.0
        assert claim.order_id == "111-0000002-0000002"

    def test_unknown_event_family_not_dropped(self, config):
        events = {"FutureEventList2031": [
            {"AmazonOrderId": "111-3", "Amount": {"CurrencyAmount": 7.0}}
        ]}
        lines = decompose(config, events)
        assert len(lines) == 1
        assert lines[0].component == "unmapped"
        assert lines[0].raw_type == "FutureEventList2031"


class TestRollup:
    def test_per_order_components_and_net(self, config):
        orders = per_order(decompose(config), "EUR")
        order = next(o for o in orders if o.order_id == "111-0000001-0000001")
        assert order.components["principal"] == 60.0
        assert order.components["commission"] == -9.0
        assert order.components["unmapped"] == -1.25
        # 60 + 5 - 9 - 6.5 - 1.25 - 3 - 30 + 3.6
        assert order.net_settlement == pytest.approx(18.85)

    def test_orderless_pool(self, config):
        pool = unattributed_pool(decompose(config))
        assert pool["adjustment"] == -39.0  # subscription
        assert pool["reimbursement"] == 12.0

    def test_per_sku_worst_first_with_cogs(self, config):
        skus = per_sku(
            decompose(config),
            currency="EUR",
            capabilities=Capabilities(components=frozenset(COMPONENTS)),
            cost_table={"SKU-ALPHA": 11.0, "SKU-BETA": 5.0},
        )
        assert next(s.sku for s in skus) == "SKU-BETA"  # -25 claim, no revenue: worst
        alpha = next(s for s in skus if s.sku == "SKU-ALPHA")
        assert alpha.cogs == 22.0  # 2 units * 11
        assert alpha.gross_margin is not None
        assert alpha.refund_rate == 1.0  # its one order was refunded

    def test_missing_capability_is_none_never_zero(self, config):
        capabilities = Capabilities(
            components=frozenset(set(COMPONENTS) - {"commission", "unmapped"})
        )
        skus = per_sku(decompose(config), currency="EUR", capabilities=capabilities)
        alpha = next(s for s in skus if s.sku == "SKU-ALPHA")
        assert alpha.components["commission"] is None
        assert any("commission" in c for c in alpha.caveats)


class TestReconciliation:
    @staticmethod
    def _group(total, *, is_open=False):
        return SettlementGroup(
            group_id="GROUP-0001",
            period_start=datetime(2031, 3, 1, tzinfo=UTC),
            period_end=datetime(2031, 3, 15, tzinfo=UTC),
            status="Open" if is_open else "Closed",
            total=total, currency="EUR", is_open=is_open,
        )

    def test_exact_sum_passes(self, config):
        lines = decompose(config)
        total = round(sum(line.amount for line in lines), 2)
        report = reconcile([self._group(total)], lines)
        assert report.failed == []

    def test_perturbed_fails_naming_largest_component(self, config):
        lines = decompose(config)
        total = round(sum(line.amount for line in lines), 2) + 25.0
        report = reconcile([self._group(total)], lines)
        assert len(report.failed) == 1
        assert report.failed[0]["largest_component"] == "principal"
        with pytest.raises(ReconciliationError, match="principal"):
            reconcile([self._group(total)], lines, strict=True)

    def test_open_groups_excluded(self, config):
        lines = decompose(config)
        report = reconcile([self._group(999.0, is_open=True)], lines)
        assert report.checks == []  # totals still move; not checked

    def test_within_tolerance_passes(self, config):
        lines = decompose(config)
        total = round(sum(line.amount for line in lines), 2) + 0.4  # < 1 unit abs
        report = reconcile([self._group(total)], lines)
        assert report.failed == []


def test_all_lines_carry_the_component_vocabulary(config):
    lines = decompose(config)
    assert {line.component for line in lines} <= set(COMPONENTS)
    assert all(isinstance(line, FinancialLine) for line in lines)
