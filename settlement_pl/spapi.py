"""Thin SP-API client: region routing, rate limiting, finances, reports.

No vendor SDK — a thin internal client keeps routing and rate limiting
inspectable. All identifiers come from config.
"""

from __future__ import annotations

import gzip
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .auth import REGION_HOSTS, Credentials


class SpApiError(Exception):
    pass


class ReportTimeout(SpApiError):
    pass


class ReportFailed(SpApiError):
    pass


@dataclass
class RateLimiter:
    """Per-operation token bucket; honours x-amzn-RateLimit-Limit when returned."""

    rates: dict[str, float] = field(default_factory=dict)  # op -> requests/sec
    default_rate: float = 0.5
    _last_call: dict[str, float] = field(default_factory=dict)
    _clock: object = time
    _sleep: object = time.sleep

    def wait(self, operation: str) -> None:
        rate = self.rates.get(operation, self.default_rate)
        interval = 1.0 / rate if rate > 0 else 0.0
        last = self._last_call.get(operation)
        now = self._clock.monotonic()
        if last is not None and now - last < interval:
            self._sleep(interval - (now - last))
        self._last_call[operation] = self._clock.monotonic()

    def observe_header(self, operation: str, headers: httpx.Headers) -> None:
        limit = headers.get("x-amzn-RateLimit-Limit")
        if limit:
            try:
                self.rates[operation] = float(limit)
            except ValueError:
                pass


class SpApiClient:
    def __init__(
        self,
        creds: Credentials,
        *,
        region: str,
        transport: httpx.BaseTransport | None = None,
        limiter: RateLimiter | None = None,
        max_retries: int = 5,
        _sleep=time.sleep,
    ) -> None:
        self.creds = creds
        self.hosts = REGION_HOSTS.get(region, REGION_HOSTS["eu"])
        self.limiter = limiter or RateLimiter()
        self.max_retries = max_retries
        self._sleep = _sleep
        self._client = httpx.Client(transport=transport) if transport else httpx.Client()
        self._access_token: str | None = None

    def close(self) -> None:
        self._client.close()

    def _token(self) -> str:
        if self._access_token is None:
            response = self._client.post(
                self.hosts["token"],
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.creds.refresh_token.get(),
                    "client_id": self.creds.client_id.get(),
                    "client_secret": self.creds.client_secret.get(),
                },
                timeout=15,
            )
            if response.status_code != 200:
                raise SpApiError(f"token exchange failed: HTTP {response.status_code}")
            self._access_token = response.json()["access_token"]
        return self._access_token

    def get(self, operation: str, path: str, params: dict | None = None) -> dict:
        """GET with the shared limiter. Jittered exponential backoff on 429
        and 5xx ONLY; other 4xx never retries."""
        url = self.hosts["api"] + path
        for attempt in range(self.max_retries):
            self.limiter.wait(operation)
            response = self._client.get(
                url,
                params=params or {},
                headers={"x-amz-access-token": self._token()},
                timeout=60,
            )
            self.limiter.observe_header(operation, response.headers)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == self.max_retries - 1:
                    raise SpApiError(
                        f"{operation}: HTTP {response.status_code} after "
                        f"{self.max_retries} attempts"
                    )
                self._sleep(min(2**attempt + random.random(), 60))
                continue
            if response.status_code >= 400:
                raise SpApiError(
                    f"{operation}: HTTP {response.status_code}: {response.text[:300]}"
                )
            return response.json()
        raise SpApiError(f"{operation}: retries exhausted")

    def post(self, operation: str, path: str, body: dict) -> dict:
        url = self.hosts["api"] + path
        self.limiter.wait(operation)
        response = self._client.post(
            url, json=body, headers={"x-amz-access-token": self._token()}, timeout=60
        )
        if response.status_code >= 400:
            raise SpApiError(
                f"{operation}: HTTP {response.status_code}: {response.text[:300]}"
            )
        return response.json()

    # ---- finances ----------------------------------------------------

    def list_financial_event_groups(self, start: str, end: str) -> list[dict]:
        groups: list[dict] = []
        token: str | None = None
        while True:
            params = {
                "FinancialEventGroupStartedAfter": start,
                "FinancialEventGroupStartedBefore": end,
            }
            if token:
                params["NextToken"] = token
            payload = self.get(
                "listFinancialEventGroups", "/finances/v0/financialEventGroups", params
            )["payload"]
            groups.extend(payload.get("FinancialEventGroupList", []))
            token = payload.get("NextToken")
            if not token:
                return groups

    def list_financial_events_by_group(self, group_id: str) -> list[dict]:
        events: list[dict] = []
        token: str | None = None
        while True:
            params: dict = {}
            if token:
                params["NextToken"] = token
            payload = self.get(
                "listFinancialEventsByGroupId",
                f"/finances/v0/financialEventGroups/{group_id}/financialEvents",
                params,
            )["payload"]
            events.append(payload.get("FinancialEvents", {}))
            token = payload.get("NextToken")
            if not token:
                return events

    # ---- reports (request -> poll -> download, with cache + resume) --

    def fetch_report(
        self,
        *,
        report_type: str,
        start: str,
        end: str,
        marketplace_id: str,
        cache_dir: str | Path,
        poll_initial_s: float = 10.0,
        poll_factor: float = 1.5,
        poll_cap_s: float = 120.0,
        poll_deadline_s: float = 1200.0,
        refresh: bool = False,
    ) -> str:
        cache = Path(cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        key = f"{report_type}_{start[:10]}_{end[:10]}_{marketplace_id}"
        cached = cache / f"{key}.tsv"
        if cached.exists() and not refresh:
            return cached.read_text()

        job_file = cache / f"{key}.job"
        report_id = job_file.read_text().strip() if job_file.exists() else None

        if report_id is None:
            # Reuse before request: settlement reports are generated on
            # Amazon's schedule and cannot be requested on demand.
            existing = self.get(
                "getReports",
                "/reports/2021-06-30/reports",
                {"reportTypes": report_type, "processingStatuses": "DONE"},
            ).get("reports", [])
            for report in existing:
                if report.get("dataStartTime", "")[:10] <= start[:10] and \
                        report.get("dataEndTime", "")[:10] >= end[:10]:
                    report_id = report["reportId"]
                    break

        if report_id is None:
            created = self.post(
                "createReport",
                "/reports/2021-06-30/reports",
                {
                    "reportType": report_type,
                    "dataStartTime": start,
                    "dataEndTime": end,
                    "marketplaceIds": [marketplace_id],
                },
            )
            report_id = created["reportId"]
            job_file.write_text(report_id)  # interrupted runs resume, not re-request

        document_id = self._poll_report(
            report_id, poll_initial_s, poll_factor, poll_cap_s, poll_deadline_s
        )
        text = self._download_document(document_id)
        cached.write_text(text)
        job_file.unlink(missing_ok=True)
        return text

    def _poll_report(self, report_id, initial, factor, cap, deadline) -> str:
        waited = 0.0
        interval = initial
        while True:
            report = self.get(
                "getReport", f"/reports/2021-06-30/reports/{report_id}"
            )
            status = report.get("processingStatus")
            if status == "DONE":
                return report["reportDocumentId"]
            if status in ("CANCELLED", "FATAL"):
                # never poll to the deadline on a known-dead job
                raise ReportFailed(f"report {report_id} terminal status {status}")
            if waited >= deadline:
                raise ReportTimeout(
                    f"report {report_id} still {status} after {deadline:.0f}s"
                )
            self._sleep(interval)
            waited += interval
            interval = min(interval * factor, cap)

    def _download_document(self, document_id: str) -> str:
        doc = self.get(
            "getReportDocument", f"/reports/2021-06-30/documents/{document_id}"
        )
        response = self._client.get(doc["url"], timeout=120)
        raw = response.content
        if doc.get("compressionAlgorithm") == "GZIP":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", errors="replace")


def parse_json(text: str) -> dict:  # small helper for tests
    return json.loads(text)
