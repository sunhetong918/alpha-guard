"""Offline regression driver. Run from the checkout with PYTHONPATH=."""

from __future__ import annotations

import asyncio
import json
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import main
from rich.console import Console
from config import InstrumentConfig, RuleConfig, RulesConfig, Settings
from notifier.heartbeat import delivery_config_fingerprints
from reliability import (
    ProviderAttempt,
    evaluate_snapshot_reliability,
    gate_snapshot_for_decision,
)
from scheduler import market_freshness_context, next_market_run
from state import StateStore
from state.cockpit import build_reliability_cockpit

GOLDEN = Path(__file__).with_name("fixtures") / "reliability_replay.json"

# Separate ledgers keep the US turnaround and HK lunch independent.
SCENARIOS = {
    "US": (
        ("2024-03-11T13:25:00Z", "baseline"),
        ("2024-03-11T13:35:00Z", "one_stale"),
        ("2024-03-11T13:36:00Z", "source_timeout"),
        ("2024-03-11T13:37:00Z", "channel_timeout"),
        ("2024-03-11T13:38:00Z", "partial"),
        ("2024-03-11T21:00:00Z", "first_full"),
        ("2024-03-11T21:00:00Z", "duplicate"),
        ("2024-03-12T13:25:00Z", "second_full"),
        ("2024-03-13T13:40:00Z", "at_deadline"),
        ("2024-03-13T13:40:00.000001Z", "missed"),
    ),
    "HK": (
        ("2024-04-02T01:25:00Z", "baseline"),
        ("2024-04-02T04:30:00Z", "lunch"),
        ("2024-04-02T05:01:00Z", "open"),
    ),
}


def rules_for(market):
    tickers = ("AAA", "BBB", "CCC") if market == "US" else ("00001",)
    return RulesConfig(
        watchlist={
            ticker: InstrumentConfig(
                name=ticker,
                enabled=True,
                market=market,
                currency="USD" if market == "US" else "HKD",
                sell_rules=[
                    RuleConfig(id=f"{ticker}.price", type="price_above", value=200.0)
                ],
            )
            for ticker in tickers
        }
    )


def offline_only(*args, **kwargs):
    raise AssertionError("unexpected external I/O in offline replay")


def quotes(mode, sources):
    def provider(ticker, market, **options):
        context = options["freshness_context"]
        now = context.evaluated_at
        source = context.expected_source_after or now
        attempts = []
        if mode in {"source_timeout", "channel_timeout"}:
            attempts.append(
                ProviderAttempt(
                    provider="demo",
                    operation="quote",
                    market=market,
                    outcome="transient_error",
                    failure_class="timeout",
                    error_type="timeout",
                    latency_ms=50,
                    attempt_index=1,
                    cache_state="miss",
                    observed_at=now,
                )
            )
        stale = ticker == "AAA" and mode in {
            "one_stale",
            "source_timeout",
            "channel_timeout",
        }
        if stale or (mode == "partial" and ticker != "CCC"):
            source -= timedelta(days=3)
        name = "alternate" if attempts and not stale else "demo"
        sources[ticker] = source.isoformat()
        snapshot = {
            "ticker": ticker,
            "market": market,
            "price": 100.0,
            "provider": name,
            "currency": "USD" if market == "US" else "HKD",
            "quality_issues": [],
            "as_of": source.isoformat(),
            "retrieved_at": now.isoformat(),
            "field_metadata": {
                "price": {
                    "provider": name,
                    "source_as_of": source.isoformat(),
                    "observed_at": now.isoformat(),
                    "time_basis": "source_event",
                }
            },
        }
        fields = options["required_fields"]
        report = evaluate_snapshot_reliability(
            snapshot,
            fields,
            options["freshness_policies"],
            context,
            provider_attempts=attempts,
            future_tolerance_seconds=options["future_tolerance_seconds"],
        )
        return gate_snapshot_for_decision(snapshot, report, fields)

    return provider


def replay():
    frames = []
    with (
        TemporaryDirectory() as root,
        patch("socket.socket.connect", offline_only),
        patch("socket.getaddrinfo", offline_only),
        patch("data.futu_provider.quote_available", return_value=False),
        patch.object(main, "deliver_mobile", side_effect=offline_only),
    ):
        settings = Settings.model_construct()
        fingerprints = delivery_config_fingerprints(settings)
        for market, events in SCENARIOS.items():
            rules = rules_for(market)
            instruments, contracts = main._cockpit_configuration(rules)
            path = Path(root) / f"{market}.db"
            for raw, mode in events:
                at = datetime.fromisoformat(raw).astimezone(UTC)
                sources = {}
                decisions = {}
                observation_id = None
                if mode not in {"at_deadline", "missed"}:
                    with patch.multiple(
                        main,
                        STATE_PATH=path,
                        get_stock=quotes(mode, sources),
                        load_rules_config=lambda: rules,
                        get_settings=lambda: settings,
                    ):
                        result = asyncio.run(
                            main.run_stock_scan(market=market, now=at, notify=False)
                        )
                    assert not result["errors"] and result["notified"] == 0
                    decisions = {
                        item["ticker"]: item["decision"] for item in result["results"]
                    }
                    edge_ids = result["protection_event_ids"]
                    observation_id = result["protection"]["last_observation_id"]
                else:
                    edge_ids = []
                with StateStore(path) as store:
                    if mode in {"channel_timeout", "partial"}:
                        # Synthetic transport receipts only. No sender is instantiated.
                        fp = fingerprints["whatsapp"]
                        token = store.claim_outbound_delivery(
                            "test:channel", "whatsapp", fp, now=at
                        )
                        if mode == "channel_timeout":
                            store.mark_outbound_delivery_failed(
                                "test:channel",
                                "whatsapp",
                                fp,
                                token,
                                "timeout",
                                uncertain=True,
                                now=at,
                            )
                        else:
                            store.mark_outbound_delivery_sent(
                                "test:channel", "whatsapp", fp, token, now=at
                            )
                        store.record_delivery_state(
                            "whatsapp",
                            config_fingerprint=fp,
                            configured=True,
                            mode="active",
                            attempted_at=at,
                            success=mode == "partial",
                            error_code="timeout" if mode == "channel_timeout" else None,
                            now=at,
                        )
                    receipt = build_reliability_cockpit(
                        store=store,
                        enabled_instruments=instruments,
                        market_contract_hashes=contracts,
                        current_delivery_fingerprints=fingerprints,
                        generated_at=at,
                    )
                    edges = [
                        e["event_type"]
                        for e in store.protection_events()
                        if e["id"] in edge_ids and e["scope_key"] == f"market:{market}"
                    ]
                    assert all(
                        e["delivery_status"] == "suppressed"
                        for e in store.protection_events()
                    )
                stream = io.StringIO()
                with (
                    patch.multiple(
                        main,
                        STATE_PATH=path,
                        load_rules_config=lambda: rules,
                        get_settings=lambda: settings,
                        console=Console(file=stream, no_color=True),
                    ),
                    patch.object(main, "datetime", wraps=datetime) as clock,
                ):
                    clock.now.return_value = at
                    main.status(json_output=True)
                assert json.loads(stream.getvalue()) == receipt, (
                    f"{at} {market} CLI JSON"
                )
                schedule = receipt["schedule"]["markets"][0]
                context = market_freshness_context(market, at)
                frames.append(
                    (
                        receipt,
                        {
                            "at": raw,
                            "market": market,
                            "case": mode,
                            "observation_id": observation_id,
                            "phase": context.market_phase,
                            "expected": schedule["expected_at"],
                            "deadline": schedule["deadline_at"],
                            "window": schedule["deadline_state"],
                            "next": next_market_run(market, at)
                            .astimezone(UTC)
                            .isoformat(),
                            "watermark": context.expected_source_after.isoformat()
                            if context.expected_source_after
                            else None,
                            "instruments": {
                                ticker: {
                                    "source": sources.get(ticker),
                                    "decision": decisions.get(ticker),
                                }
                                for ticker in instruments
                            },
                            "color": receipt["overall_color"],
                            "state": receipt["state"],
                            "reasons": receipt["reason_codes"],
                            "affected": receipt["silence"]["affected"],
                            "edges": edges,
                            "notification_edges": [
                                e
                                for e in edges
                                if e in ("blind", "degraded", "recovered")
                            ],
                            "channel": receipt["delivery"]["whatsapp"].get("outcome"),
                            "actions": [
                                item["next_actions"]
                                for item in receipt.get("timeline", [])
                            ],
                        },
                    )
                )
    return frames


def verify(expected, actual):
    def compare(a, b, path):
        if type(a) is type(b) and a == b:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                if key not in a or key not in b:
                    raise AssertionError(f"{path}.{key} missing")
                compare(a[key], b[key], f"{path}.{key}")
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for index, (left, right) in enumerate(zip(a, b, strict=True)):
                compare(left, right, f"{path}[{index}]")
        else:
            raise AssertionError(f"{path}: expected {a!r}, got {b!r}")

    if len(expected) != len(actual):
        raise AssertionError(
            f"frame count: expected {len(expected)}, got {len(actual)}"
        )
    for left, right in zip(expected, actual, strict=True):
        compare(
            left,
            right,
            f"{right['at']} {right['market']} {','.join(right['instruments'])}",
        )


if __name__ == "__main__":
    actual = [item for _, item in replay()]
    verify(json.loads(GOLDEN.read_text()), actual)
    for item in actual:
        print(
            item["at"],
            item["market"],
            item["case"],
            item["window"],
            item["color"],
            item["edges"],
        )
