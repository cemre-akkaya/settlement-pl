import dataclasses

import pytest

from settlement_pl import (
    Config,
    CredentialError,
    Marketplace,
    ReportFailed,
    SettlementPL,
    Shipment,
    ShipmentLine,
    SPAPISource,
    WarehouseMapping,
    WarehouseSource,
    allocate,
    verify_credentials,
)
from settlement_pl.config import FreightConfig
from settlement_pl.spapi import SpApiClient

MARKETPLACE = Marketplace(key="test-eu", marketplace_id="EXAMPLEMKTID01",
                          region="eu", currency="EUR")


def make_client(fake_api, creds):
    return SpApiClient(creds, region="eu", transport=fake_api.transport(),
                       _sleep=lambda s: None)


class TestCredentialDiagnostics:
    @pytest.mark.parametrize("error,expected_phrase", [
        ("invalid_client", "does NOT indicate a bad refresh token"),
        ("invalid_grant", "revoked or has expired"),
        ("unauthorized_client", "lacks the requested role"),
    ])
    def test_actionable_remedies(self, fake_api, creds, error, expected_phrase):
        fake_api.token_status = 400
        fake_api.token_error = error
        with pytest.raises(CredentialError) as exc:
            verify_credentials(creds, marketplace_key="test-eu", region="eu",
                               transport=fake_api.transport())
        message = str(exc.value)
        assert expected_phrase in message
        assert "Nothing has been fetched" in message
        assert "fake-refresh-token" not in message  # value redacted
        # only the token endpoint was touched
        assert all(c.endswith("/auth/o2/token") for c in fake_api.calls)

    def test_network_failure_names_region_routing(self, creds):
        import httpx

        def refuse(request):
            raise httpx.ConnectError("dns failure")

        with pytest.raises(CredentialError, match="right region"):
            verify_credentials(creds, marketplace_key="test-eu", region="eu",
                               transport=httpx.MockTransport(refuse))

    def test_success_is_silent(self, fake_api, creds):
        verify_credentials(creds, marketplace_key="test-eu", region="eu",
                           transport=fake_api.transport())


class TestRetryAndPolling:
    def test_429_retries_400_does_not(self, creds):
        import httpx

        attempts = {"n": 0}

        def handler(request):
            if request.url.path.endswith("/auth/o2/token"):
                return httpx.Response(200, json={"access_token": "x"})
            attempts["n"] += 1
            if attempts["n"] < 3:
                return httpx.Response(429, json={})
            return httpx.Response(200, json={"payload": {"FinancialEventGroupList": []}})

        client = SpApiClient(creds, region="eu",
                             transport=httpx.MockTransport(handler),
                             _sleep=lambda s: None)
        assert client.list_financial_event_groups("2031-01-01", "2031-02-01") == []
        assert attempts["n"] == 3

        def bad_request(request):
            if request.url.path.endswith("/auth/o2/token"):
                return httpx.Response(200, json={"access_token": "x"})
            attempts["n"] += 1
            return httpx.Response(400, json={"error": "nope"})

        attempts["n"] = 0
        client2 = SpApiClient(creds, region="eu",
                              transport=httpx.MockTransport(bad_request),
                              _sleep=lambda s: None)
        from settlement_pl import SpApiError

        with pytest.raises(SpApiError):
            client2.list_financial_event_groups("2031-01-01", "2031-02-01")
        assert attempts["n"] == 1  # no retry on 400

    def test_report_done_after_n_polls_and_cached(self, fake_api, creds, tmp_path):
        fake_api.report_polls = ["IN_PROGRESS", "IN_PROGRESS", "DONE"]
        client = make_client(fake_api, creds)
        text = client.fetch_report(report_type="TEST_REPORT", start="2031-03-01T00:00:00Z",
                                   end="2031-03-15T00:00:00Z",
                                   marketplace_id="EXAMPLEMKTID01",
                                   cache_dir=tmp_path)
        assert "SKU-ALPHA" in text
        calls_before = len(fake_api.calls)
        again = client.fetch_report(report_type="TEST_REPORT", start="2031-03-01T00:00:00Z",
                                    end="2031-03-15T00:00:00Z",
                                    marketplace_id="EXAMPLEMKTID01",
                                    cache_dir=tmp_path)
        assert again == text
        assert len(fake_api.calls) == calls_before  # cache hit avoids download

    def test_terminal_failure_stops_immediately(self, fake_api, creds, tmp_path):
        fake_api.report_polls = ["FATAL"]
        client = make_client(fake_api, creds)
        with pytest.raises(ReportFailed, match="FATAL"):
            client.fetch_report(report_type="TEST_REPORT", start="2031-03-01T00:00:00Z",
                                end="2031-03-15T00:00:00Z",
                                marketplace_id="EXAMPLEMKTID01", cache_dir=tmp_path)


class TestFreight:
    CONFIG = FreightConfig(
        fallback_weight_default_kg=0.75,
        fallback_weights_by_category={"supplements": 0.4},
        max_estimated_share_warn=0.25,
    )

    def test_weight_share_allocation_conserves_total(self):
        shipment = Shipment(shipment_id="S1", freight_total=100.0, lines=[
            ShipmentLine(sku="HEAVY", quantity=1, declared_weight_kg=8.0),
            ShipmentLine(sku="LIGHT", quantity=1, declared_weight_kg=2.0),
        ])
        report = allocate([shipment], self.CONFIG)
        assert report.freight_by_sku["HEAVY"] == 80.0
        assert report.freight_by_sku["LIGHT"] == 20.0
        assert sum(report.freight_by_sku.values()) == pytest.approx(100.0)

    def test_fallback_chain_order_and_source_recorded(self):
        shipment = Shipment(shipment_id="S1", freight_total=90.0, lines=[
            ShipmentLine(sku="A", quantity=1, declared_weight_kg=1.0,
                         catalog_weight_kg=9.0),          # declared wins
            ShipmentLine(sku="B", quantity=1, catalog_weight_kg=1.0),
            ShipmentLine(sku="C", quantity=1, category="supplements"),
            ShipmentLine(sku="D", quantity=1),            # global fallback
        ])
        report = allocate([shipment], self.CONFIG)
        assert report.source_mix_by_sku["A"] == {"declared": 1.0}
        assert report.source_mix_by_sku["B"] == {"catalog": 1.0}
        assert report.source_mix_by_sku["C"] == {"category_estimate": 1.0}
        assert report.source_mix_by_sku["D"] == {"global_estimate": 1.0}

    def test_estimated_share_above_ceiling_warns(self):
        shipment = Shipment(shipment_id="S1", freight_total=10.0, lines=[
            ShipmentLine(sku="X", quantity=5),  # all global_estimate
        ])
        report = allocate([shipment], self.CONFIG)
        assert report.warnings and "ranks guesses" in report.warnings[0]

    def test_volumetric_weight_applied(self):
        config = FreightConfig(dim_divisor=5000)
        shipment = Shipment(shipment_id="S1", freight_total=60.0, lines=[
            ShipmentLine(sku="BULKY", quantity=1, declared_weight_kg=1.0,
                         dimensions_cm=(50, 50, 40)),  # volumetric 20kg
            ShipmentLine(sku="DENSE", quantity=1, declared_weight_kg=10.0),
        ])
        report = allocate([shipment], config)
        assert report.freight_by_sku["BULKY"] == 40.0  # 20 / 30 of the freight
        assert report.freight_by_sku["DENSE"] == 20.0


class TestSourceEquivalence:
    """The golden test that protects the fallback promise: the same dataset
    via SP-API fixtures and warehouse rows produces identical PerSKU output."""

    def test_identical_per_sku(self, fake_api, creds, config):
        api_pl = SettlementPL(
            SPAPISource(make_client(fake_api, creds), MARKETPLACE, config), config
        )
        api_lines = api_pl.lines("2031-03-01T00:00:00Z", "2031-03-31T00:00:00Z")

        warehouse_rows = [
            {
                "posted_at": line.posted_at.isoformat(),
                "component": line.component,
                "raw_type": line.raw_type,
                "amount": line.amount,
                "settlement_group_id": line.settlement_group_id,
                "order_id": line.order_id,
                "sku": line.sku,
                "quantity": line.quantity,
            }
            for line in api_lines
        ]
        warehouse_pl = SettlementPL(
            WarehouseSource(
                lambda sql: warehouse_rows,
                WarehouseMapping(columns={}, components_available=tuple(
                    __import__("settlement_pl").COMPONENTS
                )),
                config=config, currency="EUR",
            ),
            config, currency="EUR",
        )
        api_skus = api_pl.per_sku("2031-03-01T00:00:00Z", "2031-03-31T00:00:00Z")
        warehouse_skus = warehouse_pl.per_sku("2031-03-01T00:00:00Z", "2031-03-31T00:00:00Z")
        assert [dataclasses.asdict(s) for s in api_skus] == [
            dataclasses.asdict(s) for s in warehouse_skus
        ]

    def test_incomplete_warehouse_skips_reconciliation(self, config):
        pl = SettlementPL(
            WarehouseSource(
                lambda sql: [],
                WarehouseMapping(columns={},
                                 components_available=("principal", "commission")),
                config=config, currency="EUR",
            ),
            config, currency="EUR",
        )
        report = pl.reconcile("2031-03-01", "2031-03-31")
        assert report.failed == []
        assert "skipped" in report.checks[0]["largest_component"]


class TestSecretRedaction:
    def test_repr_cannot_leak(self, creds):
        assert "fake-refresh" not in repr(creds)
        assert "fake-refresh" not in str(creds.refresh_token)
        assert len(creds.refresh_token) > 0


def test_config_marketplace_lookup_error():
    from settlement_pl import ConfigError

    with pytest.raises(ConfigError, match="marketplaces.yml"):
        Config().marketplace("nope")
