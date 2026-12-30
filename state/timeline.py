"""Read-only incident summaries shared by the CLI and Guardian dashboard."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from typing import Any

from .blindness import ProtectionSnapshot, ProtectionState


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def market_incidents(
    snapshots: Sequence[ProtectionSnapshot],
    runs: Sequence[dict[str, Any]],
    instruments: Mapping[str, str],
    epochs: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Group evidence within the latest protection incident per market.

    Never attribute a market-wide failure to an individual security unless
    the scan retained that binding. Earlier run formats lack this evidence.
    """
    items: list[dict[str, Any]] = []
    for snapshot in snapshots:
        market = snapshot.scope.removeprefix("market:")
        start = snapshot.incident_started_at
        if not start or start < datetime.fromisoformat(epochs[market]):
            continue
        end = snapshot.recovered_at or snapshot.updated_at
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for run in runs:  # newest first
            detail = run["detail"]
            if datetime.fromisoformat(run["finished_at"]) < start:
                break
            if not detail or not detail.get("provider_impacts"):
                continue
            if datetime.fromisoformat(run["started_at"]) > end:
                continue
            for impact in detail["provider_impacts"]:
                ticker = impact["ticker"]
                if impact["market"] != market or instruments.get(ticker) != market:
                    continue
                capability = impact["provider"], impact["operation"]
                group = groups.setdefault(
                    capability, {"evidence": {}, "reasons": set()}
                )
                group["evidence"].setdefault(
                    ticker, {**impact, "scan_at": run["started_at"]}
                )
                group["reasons"].add(impact["reason"])
                group["first"] = max(start, datetime.fromisoformat(run["started_at"]))
        if not groups:
            groups[("", "")] = {
                "evidence": {},
                "reasons": set(snapshot.reason_codes),
                "first": start,
            }
        for (provider, operation), group in groups.items():
            evidence = list(
                sorted(group["evidence"].values(), key=lambda row: row["ticker"])
            )
            status = {
                ProtectionState.RECOVERING: "RECOVERING",
                ProtectionState.HEALTHY: "RESOLVED",
            }.get(snapshot.state, "OPEN")
            progress, action = {
                "OPEN": ("0/2", "检查数据来源与覆盖缺口，等待两次独立完整扫描。"),
                "RECOVERING": ("1/2", "再完成一次不同观察 ID 的新鲜全量扫描。"),
                "RESOLVED": ("2/2", "已取得两份独立完整证据，继续核对下一窗口。"),
            }[status]
            tickers = [row["ticker"] for row in evidence] or list(
                snapshot.coverage.unusable_tickers
            )
            label = f"{provider} / {operation}" if provider else "扫描覆盖"
            code = sha256(
                f"{snapshot.incident_id}:{provider}:{operation}".encode()
            ).hexdigest()[:8]
            items.append(
                {
                    "id": f"{market}-{code}",
                    "first_gap_at": _stamp(start),
                    "scope": market,
                    "status": status,
                    "color": snapshot.color,
                    "title": f"{label} · {len(tickers)} 个标的",
                    "opened_at": _stamp(group["first"]),
                    "updated_at": _stamp(end),
                    "last_success_at": _stamp(snapshot.last_success_at),
                    "summary": f"市场恢复 {progress}　涉及 {'、'.join(tickers) or '范围未记录'}",
                    "reason_codes": sorted(group["reasons"]),
                    "next_actions": [action],
                    "evidence": evidence,
                    "progress": progress,
                }
            )
    return items


def delivery_incidents(delivery: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for channel, data in delivery.items():
        if not data["configured"] or data["mode"] != "ACTIVE":
            continue
        last = data["last_attempt_at"]
        if not last:
            continue
        outcome = data.get("outcome") or ""
        if data.get("proof_expired"):
            outcome = "expired"
        resolved = data["success"] is True and outcome != "expired"
        first = data.get("first_failure_at")
        if resolved and not first:
            continue
        summary, action = {
            "uncertain": (
                "结果未知，可能漏发或重复。",
                "先核对接收端记录，再按原策略决定是否补发。",
            ),
            "leased": ("尝试尚未结束。", "等待租约结束并检查结果。"),
            "rejected": ("请求未受理。", "检查通道配置和拒绝原因。"),
            "expired": ("成功证明已过期。", "核验当前通道能否重新受理。"),
            "accepted": ("通道已重新受理，终端送达仍需核对。", "核对接收端记录。"),
        }.get(outcome, ("缺少有效送达证明。", "核对通道状态和最近尝试。"))
        items.append(
            {
                "id": f"DEL-{channel.upper()}",
                "scope": channel,
                "title": f"{channel} · 送达核验",
                "status": "RESOLVED" if resolved else "OPEN",
                "color": "GREEN" if resolved else "RED",
                "opened_at": first or last,
                "updated_at": last,
                "last_success_at": data["last_success_at"],
                "summary": summary,
                "reason_codes": [
                    data["error_code"] or outcome or "delivery_unavailable"
                ],
                "next_actions": [action],
                "evidence": [],
            }
        )
    return items
