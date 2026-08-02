"""Fake SP-API served by an httpx MockTransport. All ids and amounts invented."""

import json

import httpx
import pytest

from settlement_pl import Config, Credentials, Secret


def money(amount, currency="EUR"):
    return {"CurrencyAmount": amount, "CurrencyCode": currency}


SHIPMENT_EVENT = {
    "AmazonOrderId": "111-0000001-0000001",
    "PostedDate": "2031-03-02T10:00:00Z",
    "ShipmentItemList": [
        {
            "SellerSKU": "SKU-ALPHA",
            "QuantityShipped": 2,
            "ItemChargeList": [
                {"ChargeType": "Principal", "ChargeAmount": money(60.0)},
                {"ChargeType": "Shipping", "ChargeAmount": money(5.0)},
            ],
            "ItemFeeList": [
                {"FeeType": "Commission", "FeeAmount": money(-9.0)},
                {"FeeType": "FBAPerUnitFulfillmentFee", "FeeAmount": money(-6.5)},
                {"FeeType": "MysteryNewFee2031", "FeeAmount": money(-1.25)},
            ],
            "ItemTaxWithheldList": [
                {"TaxesWithheld": [
                    {"ChargeType": "TaxWithheld", "ChargeAmount": money(-3.0)}
                ]}
            ],
        }
    ],
}

REFUND_EVENT = {
    "AmazonOrderId": "111-0000001-0000001",
    "PostedDate": "2031-03-09T10:00:00Z",
    "ShipmentItemAdjustmentList": [
        {
            "SellerSKU": "SKU-ALPHA",
            "ItemChargeAdjustmentList": [
                {"ChargeType": "Principal", "ChargeAmount": money(-30.0)},
            ],
            "ItemFeeAdjustmentList": [
                # PARTIAL fee reversal: 3.60 of the 4.50 commission comes back
                {"FeeType": "Commission", "FeeAmount": money(3.6)},
            ],
        }
    ],
}

SERVICE_FEE_EVENT = {
    "FeeList": [{"FeeType": "Subscription", "FeeAmount": money(-39.0)}],
}

ADJUSTMENT_EVENT = {
    "AdjustmentType": "Reimbursement",
    "PostedDate": "2031-03-12T10:00:00Z",
    "AdjustmentAmount": money(12.0),
}

CLAIM_EVENT = {
    "AmazonOrderId": "111-0000002-0000002",
    "PostedDate": "2031-03-14T10:00:00Z",
    "ShipmentItemAdjustmentList": [
        {"SellerSKU": "SKU-BETA",
         "ItemChargeAdjustmentList": [
             {"ChargeType": "Principal", "ChargeAmount": money(-25.0)}]}
    ],
}

EVENTS = {
    "ShipmentEventList": [SHIPMENT_EVENT],
    "RefundEventList": [REFUND_EVENT],
    "ServiceFeeEventList": [SERVICE_FEE_EVENT],
    "AdjustmentEventList": [ADJUSTMENT_EVENT],
    "GuaranteeClaimEventList": [CLAIM_EVENT],
}

GROUP = {
    "FinancialEventGroupId": "GROUP-0001",
    "ProcessingStatus": "Closed",
    "FinancialEventGroupStart": "2031-03-01T00:00:00Z",
    "FinancialEventGroupEnd": "2031-03-15T00:00:00Z",
    "ConvertedTotal": money(0.0),  # tests overwrite as needed
}


@pytest.fixture
def config():
    return Config()


@pytest.fixture
def creds():
    return Credentials(client_id=Secret("fake-id"), client_secret=Secret("fake-secret"),
                       refresh_token=Secret("fake-refresh-token-value-000000"))


class FakeSpApi:
    """Programmable httpx transport for token + finances + reports routes."""

    def __init__(self):
        self.groups = [dict(GROUP)]
        self.events_pages = [dict(EVENTS)]
        self.report_polls = []  # sequence of processingStatus values
        self.report_doc = "sku\tamount\nSKU-ALPHA\t1.0\n"
        self.calls = []
        self.token_status = 200
        self.token_error = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path)
        if path.endswith("/auth/o2/token"):
            if self.token_status != 200:
                return httpx.Response(self.token_status,
                                      json={"error": self.token_error or "invalid_client"})
            return httpx.Response(200, json={"access_token": "fake-access"})
        if path.endswith("/financialEventGroups"):
            return httpx.Response(200, json={"payload": {
                "FinancialEventGroupList": self.groups}})
        if "/financialEvents" in path:
            page = self.events_pages[0] if len(self.events_pages) == 1 else \
                self.events_pages[len([c for c in self.calls if "/financialEvents" in c]) - 1]
            payload = {"FinancialEvents": page}
            return httpx.Response(200, json={"payload": payload})
        if path.endswith("/reports/2021-06-30/reports") and request.method == "GET":
            return httpx.Response(200, json={"reports": []})
        if path.endswith("/reports/2021-06-30/reports") and request.method == "POST":
            return httpx.Response(200, json={"reportId": "REPORT-1"})
        if "/reports/2021-06-30/reports/" in path:
            status = self.report_polls.pop(0) if self.report_polls else "DONE"
            body = {"processingStatus": status}
            if status == "DONE":
                body["reportDocumentId"] = "DOC-1"
            return httpx.Response(200, json=body)
        if "/documents/" in path:
            return httpx.Response(200, json={"url": "https://files.example/doc",
                                             "compressionAlgorithm": None})
        if request.url.host == "files.example":
            return httpx.Response(200, content=self.report_doc.encode())
        return httpx.Response(404, json={"error": f"unhandled {path}"})


@pytest.fixture
def fake_api():
    return FakeSpApi()


def dump(obj) -> str:
    return json.dumps(obj, sort_keys=True)
