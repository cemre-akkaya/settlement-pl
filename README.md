# settlement-pl

[![CI](https://github.com/cemre-akkaya/settlement-pl/actions/workflows/ci.yml/badge.svg)](https://github.com/cemre-akkaya/settlement-pl/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://pypi.org/project/settlement-pl/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Which of my SKUs actually lose money?** An Amazon seller's dashboard reports sales and a fee total; it does not answer that question, for structural reasons:

- **Fee structures are opaque and plural.** One shipped unit accrues a commission, a fulfilment fee, maybe a weight surcharge, and later a share of monthly storage — each a separate typed event, some at ship time, some at settlement close, some never attributed to an order at all.
- **Order-less charges are a big share of true cost.** Storage, subscription, advertising, disposal, reimbursements carry no order id. Ignoring them flatters margin; dumping them into "other" makes SKU margin meaningless.
- **Refunds reverse fees only partially.** A refunded unit returns the principal but not the whole commission — a high-return SKU loses more than its refund total suggests.
- **Cross-border sellers carry freight Amazon never sees at all.**

`settlement-pl` reconstructs per-order and per-SKU P&L from SP-API financial events, where the fee columns **sum, without residue, to the settlement amount that hit the bank**.

## Example output

```
sku        units  principal  commission  fulfilment  storage  refunds  cogs  freight  margin   margin%
SKU-0114      41    1189.00     -178.35     -139.40   -22.10  -204.30  615.  92.40   -62.55    -5.3%
SKU-0207      88    2543.20     -381.48     -299.20   -48.75   -86.10  1180. 103.80   443.87    17.5%
...
```

Worst margin first. The deliverable is a ranked list of loss-making SKUs — not a summary tile.

## Quickstart

```
pip install settlement-pl
export SETTLEMENT_PL_LWA_CLIENT_ID=...  SETTLEMENT_PL_LWA_CLIENT_SECRET=...  SETTLEMENT_PL_LWA_REFRESH_TOKEN=...

settlement-pl doctor    --marketplace example-region-a --config settlement_pl.yml
settlement-pl per-sku   --marketplace example-region-a --from 2031-03-01 --to 2031-03-31 \
                        --costs costs.csv --out sku_pl.csv
settlement-pl reconcile --marketplace example-region-a --from 2031-03-01 --to 2031-03-31 --strict
```

Exit codes: `0` ok · `2` reconciliation outside tolerance · `3` credential failure · `4` report timeout. Copy [`settlement_pl.example.yml`](settlement_pl.example.yml) — every identifier and rate in it is invented; replace with your own.

## How the decomposition works

Typed SP-API event families (shipments, refunds, service fees, adjustments, guarantee claims, storage reports) are flattened into one `FinancialLine` stream, and every raw fee/charge type maps to a stable **component** vocabulary: `principal, shipping_revenue, promotion, commission, fulfilment_fee, weight_surcharge, storage, refund_principal, refund_fee_reversal, chargeback, reimbursement, advertising, tax_withheld, adjustment, unmapped`.

Two invariants hold at the boundary:

- **Sign convention is normalized once.** Charges positive, fees and reversals negative, in one place, asserted in tests. Mixed conventions across event families is the defect that silently halves a fee total.
- **Unknown types are never dropped.** They land in `component="unmapped"` carrying the raw type string, and show up in the reconciliation residual. A pipeline that discards what it doesn't recognise cannot reconcile — and reconciliation is the whole point.

The raw-type → component map is config (`components:` in the YAML), because marketplaces add fee types unannounced. Tax-withheld events are surfaced as their own component and never netted into margin silently.

## Reconciliation: what it proves

For each **closed** settlement group: `sum(all component amounts) == the fund-transfer total`, within a configurable tolerance (default 0.5% or 1 currency unit). Open groups are pulled but excluded — their totals still move. A failure names the residual *and its largest contributing component*, which is where you look first. A pipeline that reconciles is a pipeline whose per-SKU numbers you can defend; that is the entire reason the `unmapped` bucket exists.

Order-less charges (storage, subscription, advertising) are pooled and — **only if you opt in** — allocated by `units_shipped` or `revenue_share`. The default is `none`: a plausible-looking allocation is worse than an honest unallocated bucket. Whatever you choose, the basis is stamped on every row.

## Credentials

Credentials come from environment variables (or a secrets callable), are wrapped in a type whose `repr` cannot leak, and are redacted in every log line and exception. Before any analysis call, `verify_credentials()` runs one token exchange and interprets the result — because the original failure mode was an opaque `invalid_client` mid-run:

```
Credential check FAILED for marketplace 'example-region-a'.
  Endpoint : https://api.amazon.com/auth/o2/token          HTTP 400  error=invalid_client

  'invalid_client' means the LWA client id/secret pair was rejected — it does NOT
  indicate a bad refresh token. Check, in order:
    1. SETTLEMENT_PL_LWA_CLIENT_ID / _SECRET are set and belong to the SAME app
       as the refresh token (mismatched app is the most common cause).
    2. The app is still authorised for this seller account and not in draft state.
    3. Client secrets were not rotated in Seller Central without updating the env.
  Refresh token presence: yes (len=NNN, value redacted)
  Nothing has been fetched; no partial output was written.
```

Distinct diagnostics exist for `invalid_grant` (re-authorise), `unauthorized_client` (grant the Finance/Reports roles), and network failure (usually the wrong region host for the marketplace). Region → endpoint routing is a config table; **no marketplace id, seller id, or endpoint is hardcoded in the source.**

Rate limiting: a shared per-operation token bucket that honours `x-amzn-RateLimit-Limit`; jittered exponential backoff on 429/5xx only — other 4xx never retries. Report fetching is request → poll → download with reuse-before-request (settlement reports generate on Amazon's schedule), persisted job ids so interrupted runs resume, terminal statuses that stop polling immediately, and a disk cache keyed by `(type, window, marketplace)`.

## The warehouse fallback

When the API is unavailable — credentials pending, app not authorised, or the analysis predates access — swap in a caller-supplied query returning the identical schema:

```python
src = WarehouseSource(query_fn=my_query, mapping=WarehouseMapping.from_file("mapping.yml"),
                      config=cfg, currency="EUR")
pl = SettlementPL(src, cfg)      # same object, same methods
```

This is a first-class execution mode, protected by a **source-equivalence golden test**: the same dataset expressed as SP-API fixtures and as warehouse rows produces identical `PerSKU` output. Because a warehouse rarely holds every component, `capabilities()` declares what it can populate; missing components are `None`, never `0.0` (a zero commission column silently overstates margin), the caveat lists them, and reconciliation is skipped with a stated reason rather than run against an incomplete decomposition.

## Freight attribution

Cross-border freight is allocated per shipment by **weight share** (with volumetric/chargeable weight when dimensions are present — spreading freight evenly makes heavy SKUs look fine and light SKUs look bad, the exact inversion of reality). Per-line weight resolves through a fallback chain, first hit wins, source recorded on the row: `declared → catalog → marketplace_catalog → category_estimate → global_estimate`. Estimate-derived lines are flagged; if the estimated share exceeds a ceiling the report warns, because **a margin ranking built mostly on guessed weights ranks guesses**. Allocation is conservation-checked: allocated freight sums back to shipment freight, asserted in tests. **All rates in the shipped config are invented — replace them with your carrier's.**

## Non-goals

Not a repricer, inventory planner, or ads optimiser. Not a ledger of record — it produces an analysis artifact and posts nothing to accounting software. No tax/VAT determination. One marketplace, one currency, per run. No forecasting.

## Development

```
pip install -e ".[dev]"
pytest        # fake transport only; no live calls, ever
```

MIT license.
