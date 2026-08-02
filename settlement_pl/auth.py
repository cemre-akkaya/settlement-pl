"""Credentials (redacting wrapper), region routing, and pre-flight verification.

verify_credentials() exists because the original failure mode was an opaque
`invalid_client` mid-run. The check fails with an ACTIONABLE message, fetches
nothing, and writes nothing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import httpx

# Region -> hosts table. Region keys are generic; endpoints are the public
# SP-API hosts. No marketplace or seller identifier appears here.
REGION_HOSTS = {
    "na": {"api": "https://sellingpartnerapi-na.amazon.com",
           "token": "https://api.amazon.com/auth/o2/token"},
    "eu": {"api": "https://sellingpartnerapi-eu.amazon.com",
           "token": "https://api.amazon.com/auth/o2/token"},
    "fe": {"api": "https://sellingpartnerapi-fe.amazon.com",
           "token": "https://api.amazon.com/auth/o2/token"},
}


class CredentialError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class Secret:
    """A value whose repr/str cannot leak. Logging one is safe by construction."""

    def __init__(self, value: str | None) -> None:
        self._value = value or ""

    def get(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __len__(self) -> int:
        return len(self._value)

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "Secret('***')"

    __str__ = __repr__


@dataclass
class Credentials:
    client_id: Secret = field(default_factory=lambda: Secret(None))
    client_secret: Secret = field(default_factory=lambda: Secret(None))
    refresh_token: Secret = field(default_factory=lambda: Secret(None))

    @classmethod
    def from_env(cls, prefix: str = "SETTLEMENT_PL") -> Credentials:
        return cls(
            client_id=Secret(os.environ.get(f"{prefix}_LWA_CLIENT_ID")),
            client_secret=Secret(os.environ.get(f"{prefix}_LWA_CLIENT_SECRET")),
            refresh_token=Secret(os.environ.get(f"{prefix}_LWA_REFRESH_TOKEN")),
        )


_REMEDIES = {
    "invalid_client": (
        "'invalid_client' means the LWA client id/secret pair was rejected — it "
        "does NOT indicate a bad refresh token. Check, in order:\n"
        "    1. SETTLEMENT_PL_LWA_CLIENT_ID / _SECRET are set and belong to the "
        "SAME app\n       as the refresh token (mismatched app is the most common cause).\n"
        "    2. The app is still authorised for this seller account and not in draft state.\n"
        "    3. Client secrets were not rotated in Seller Central without updating the env."
    ),
    "invalid_grant": (
        "'invalid_grant' means the refresh token was revoked or has expired. "
        "Re-authorise the app for this seller account and store the new refresh token."
    ),
    "unauthorized_client": (
        "'unauthorized_client' means the app lacks the requested role. Grant the "
        "Finance and Reports roles in the developer console, then wait for approval."
    ),
}


def verify_credentials(
    creds: Credentials,
    *,
    marketplace_key: str,
    region: str,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """One token exchange, interpreted. Raises CredentialError with a remedy.

    Fetches nothing and writes nothing beyond the exchange itself.
    """
    token_host = REGION_HOSTS.get(region, REGION_HOSTS["eu"])["token"]
    client = httpx.Client(transport=transport) if transport else httpx.Client()
    try:
        response = client.post(
            token_host,
            data={
                "grant_type": "refresh_token",
                "refresh_token": creds.refresh_token.get(),
                "client_id": creds.client_id.get(),
                "client_secret": creds.client_secret.get(),
            },
            timeout=15,
        )
    except httpx.TransportError as exc:
        raise CredentialError(
            f"Credential check FAILED for marketplace '{marketplace_key}'.\n"
            f"  Endpoint : {token_host}   network error: {type(exc).__name__}\n\n"
            f"  Could not reach the token host at all. Check DNS/proxy, and check "
            f"that region '{region}' is the right region for this marketplace — a "
            f"wrong region host fails before credentials are even evaluated.\n"
            f"  Nothing has been fetched; no partial output was written."
        ) from exc
    finally:
        client.close()

    if response.status_code == 200:
        return
    try:
        error = response.json().get("error", "unknown")
    except ValueError:
        error = "unknown"
    remedy = _REMEDIES.get(
        error,
        f"Unrecognised token error '{error}'. Inspect the response body; do not "
        "retry blindly.",
    )
    token_note = (
        f"yes (len={len(creds.refresh_token)}, value redacted)"
        if creds.refresh_token
        else "NO — set SETTLEMENT_PL_LWA_REFRESH_TOKEN"
    )
    raise CredentialError(
        f"Credential check FAILED for marketplace '{marketplace_key}'.\n"
        f"  Endpoint : {token_host}          HTTP {response.status_code}  error={error}\n\n"
        f"  {remedy}\n"
        f"  Refresh token presence: {token_note}\n"
        f"  Nothing has been fetched; no partial output was written."
    )
