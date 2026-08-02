"""CLI. Exit codes: 0 ok, 2 reconciliation outside tolerance, 3 credential
failure, 4 report timeout."""

from __future__ import annotations

import dataclasses
import sys

import click
import pandas as pd

from . import (
    Config,
    CredentialError,
    Credentials,
    ReportTimeout,
    SettlementPL,
    SPAPISource,
    verify_credentials,
)
from .spapi import SpApiClient


def _build(config_path: str | None, marketplace_key: str | None,
           source: str, mapping_path: str | None) -> SettlementPL:
    config = Config.from_file(config_path) if config_path else Config()
    if source == "warehouse":
        if not mapping_path:
            raise SystemExit("--source warehouse requires --mapping mapping.yml")
        raise SystemExit(
            "warehouse mode needs a query callable; use the Python API "
            "(WarehouseSource(query_fn=..., mapping=...)) — the CLI cannot "
            "guess how to reach your warehouse"
        )
    marketplace = config.marketplace(marketplace_key)
    creds = Credentials.from_env()
    try:
        verify_credentials(creds, marketplace_key=marketplace_key,
                           region=marketplace.region)
    except CredentialError as exc:
        click.echo(str(exc), err=True)
        sys.exit(3)
    client = SpApiClient(creds, region=marketplace.region)
    return SettlementPL(SPAPISource(client, marketplace, config), config)


@click.group()
def main() -> None:
    """Per-order and per-SKU P&L from SP-API financial events."""


@main.command()
@click.option("--config", "config_path", type=click.Path(exists=True))
@click.option("--marketplace", "marketplace_key", required=True)
def doctor(config_path, marketplace_key) -> None:
    """Verify credentials only. Fetches nothing, writes nothing."""
    config = Config.from_file(config_path) if config_path else Config()
    marketplace = config.marketplace(marketplace_key)
    try:
        verify_credentials(Credentials.from_env(),
                           marketplace_key=marketplace_key,
                           region=marketplace.region)
    except CredentialError as exc:
        click.echo(str(exc), err=True)
        sys.exit(3)
    click.echo(f"credentials OK for '{marketplace_key}'")


@main.command()
@click.option("--config", "config_path", type=click.Path(exists=True))
@click.option("--marketplace", "marketplace_key", required=True)
@click.option("--from", "start", required=True)
@click.option("--to", "end", required=True)
def settlements(config_path, marketplace_key, start, end) -> None:
    pl = _build(config_path, marketplace_key, "spapi", None)
    for group in pl.settlement_groups(start, end):
        flag = " (open, excluded from reconciliation)" if group.is_open else ""
        click.echo(
            f"{group.group_id}  {group.period_start.date()}..{group.period_end.date()} "
            f"{group.total:>12.2f} {group.currency}{flag}"
        )


@main.command("per-sku")
@click.option("--config", "config_path", type=click.Path(exists=True))
@click.option("--marketplace", "marketplace_key", required=True)
@click.option("--from", "start", required=True)
@click.option("--to", "end", required=True)
@click.option("--costs", type=click.Path(exists=True), help="CSV: sku,unit_cost")
@click.option("--out", default="-")
@click.option("--source", default="spapi", type=click.Choice(["spapi", "warehouse"]))
@click.option("--mapping", "mapping_path", type=click.Path(exists=True))
def per_sku_cmd(config_path, marketplace_key, start, end, costs, out, source,
                mapping_path) -> None:
    """The deliverable: worst-margin SKUs first, every fee component visible."""
    pl = _build(config_path, marketplace_key, source, mapping_path)
    cost_table = {}
    if costs:
        frame = pd.read_csv(costs)
        cost_table = dict(zip(frame["sku"].astype(str), frame["unit_cost"].astype(float)))
    try:
        skus = pl.per_sku(start, end, cost_table=cost_table)
    except ReportTimeout as exc:
        click.echo(str(exc), err=True)
        sys.exit(4)
    frame = pd.DataFrame([dataclasses.asdict(s) for s in skus])
    if out == "-":
        click.echo(frame.to_string(index=False))
    else:
        frame.to_csv(out, index=False)
        click.echo(f"wrote {out}", err=True)


@main.command("reconcile")
@click.option("--config", "config_path", type=click.Path(exists=True))
@click.option("--marketplace", "marketplace_key", required=True)
@click.option("--from", "start", required=True)
@click.option("--to", "end", required=True)
@click.option("--strict", is_flag=True)
def reconcile_cmd(config_path, marketplace_key, start, end, strict) -> None:
    pl = _build(config_path, marketplace_key, "spapi", None)
    report = pl.reconcile(start, end)
    click.echo(report.to_markdown())
    if report.failed:
        sys.exit(2)


if __name__ == "__main__":
    main()
