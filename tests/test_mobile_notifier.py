from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from config import Settings
from notifier.mobile import deliver_mobile
from notifier.whatsapp import WhatsAppDeliveryResult
from state import StateStore


NOW = datetime(2026, 8, 12, 3, 0, tzinfo=UTC)


def _settings() -> Settings:
    return Settings(
        notifications_enabled=True,
        telegram_bot_token="telegram-secret",
        telegram_chat_id="chat-id",
        whatsapp_enabled=True,
        whatsapp_access_token="whatsapp-secret",
        whatsapp_phone_number_id="123456789",
        whatsapp_default_to="8613800000000",
        whatsapp_signal_template_name="alpha_guard_signal",
        whatsapp_incident_template_name="alpha_guard_incident",
        whatsapp_trust_template_name="alpha_guard_trust",
    )


def test_fanout_retries_only_failed_channel_after_restart(tmp_path) -> None:
    calls = {"telegram": 0, "whatsapp": 0}

    async def telegram() -> None:
        calls["telegram"] += 1

    def whatsapp_fail() -> WhatsAppDeliveryResult:
        calls["whatsapp"] += 1
        return WhatsAppDeliveryResult(False, "timeout", retryable=True)

    path = tmp_path / "state.db"
    with StateStore(path) as store:
        first = asyncio.run(deliver_mobile(
            store,
            business_key="signal:AAPL:buy:edge1",
            kind="signal",
            payload={"ticker": "AAPL"},
            settings=_settings(),
            now=NOW,
            clock=lambda: NOW + timedelta(seconds=1),
            telegram_sender=telegram,
            whatsapp_sender=whatsapp_fail,
        ))
    assert first.accepted is False
    assert first.errors == {"whatsapp": "timeout"}

    def whatsapp_success() -> WhatsAppDeliveryResult:
        calls["whatsapp"] += 1
        return WhatsAppDeliveryResult(True, "accepted", status_code=200)

    with StateStore(path) as restarted:
        second = asyncio.run(deliver_mobile(
            restarted,
            business_key="signal:AAPL:buy:edge1",
            kind="signal",
            payload={"ticker": "AAPL"},
            settings=_settings(),
            now=NOW + timedelta(minutes=1),
            clock=lambda: NOW + timedelta(minutes=1, seconds=1),
            telegram_sender=telegram,
            whatsapp_sender=whatsapp_success,
        ))
    assert second.accepted is True
    assert calls == {"telegram": 1, "whatsapp": 2}


def test_configuration_rotation_reproves_only_rotated_channel(tmp_path) -> None:
    calls = {"telegram": 0, "whatsapp": 0}

    async def telegram() -> None:
        calls["telegram"] += 1

    def whatsapp() -> WhatsAppDeliveryResult:
        calls["whatsapp"] += 1
        return WhatsAppDeliveryResult(True, "accepted", status_code=200)

    path = tmp_path / "state.db"
    original = _settings()
    with StateStore(path) as store:
        assert (
            asyncio.run(deliver_mobile(
                store,
                business_key="incident:42",
                kind="incident",
                payload={"state": "BLIND"},
                settings=original,
                now=NOW,
                clock=lambda: NOW + timedelta(seconds=1),
                telegram_sender=telegram,
                whatsapp_sender=whatsapp,
            ))
        ).accepted
    rotated = original.model_copy(
        update={"whatsapp_default_to": "8613900000000"}
    )
    with StateStore(path) as store:
        assert (
            asyncio.run(deliver_mobile(
                store,
                business_key="incident:42",
                kind="incident",
                payload={"state": "BLIND"},
                settings=rotated,
                now=NOW + timedelta(minutes=1),
                clock=lambda: NOW + timedelta(minutes=1, seconds=1),
                telegram_sender=telegram,
                whatsapp_sender=whatsapp,
            ))
        ).accepted
    assert calls == {"telegram": 1, "whatsapp": 2}


def test_no_configured_mobile_channel_never_claims_success(tmp_path) -> None:
    with StateStore(tmp_path / "state.db") as store:
        report = asyncio.run(deliver_mobile(
            store,
            business_key="trust:preview",
            kind="trust",
            payload="trust",
            settings=Settings(),
            now=NOW,
        ))
        assert report.accepted is False
        assert report.required_channels == ()
        assert store.outbound_deliveries() == []


def test_whatsapp_only_configuration_is_a_complete_mobile_delivery(tmp_path) -> None:
    settings = _settings().model_copy(
        update={
            "notifications_enabled": False,
            "telegram_bot_token": None,
            "telegram_chat_id": None,
        }
    )
    calls = 0

    def whatsapp() -> WhatsAppDeliveryResult:
        nonlocal calls
        calls += 1
        return WhatsAppDeliveryResult(True, "accepted", status_code=200)

    with StateStore(tmp_path / "state.db") as store:
        report = asyncio.run(
            deliver_mobile(
                store,
                business_key="trust:whatsapp-only",
                kind="trust",
                payload="trust",
                settings=settings,
                now=NOW,
                whatsapp_sender=whatsapp,
            )
        )

    assert report.accepted is True
    assert report.required_channels == ("whatsapp",)
    assert calls == 1


def test_timeout_after_acceptance_remains_uncertain(tmp_path):
    path = tmp_path / "crash.db"
    calls = []

    async def telegram():
        calls.append("telegram")

    def whatsapp():
        calls.append("whatsapp")
        raise TimeoutError("sensitive request body")

    def replay(at):
        with StateStore(path) as store:
            return asyncio.run(
                deliver_mobile(
                    store,
                    business_key="incident:42",
                    kind="incident",
                    payload={"private": "body"},
                    settings=_settings(),
                    now=at,
                    telegram_sender=telegram,
                    whatsapp_sender=whatsapp,
                )
            )

    first = replay(NOW)
    assert first.channels[1].next_action == "verify_before_retry"
    assert first.status == "uncertain" and not first.accepted
    assert "body" not in repr(first)
    for _ in range(3):
        assert replay(NOW).status == "uncertain"
    assert calls == ["telegram", "whatsapp"]
    second = replay(NOW + timedelta(seconds=1))
    assert not second.accepted and second.attempted
    assert not replay(NOW + timedelta(seconds=2)).attempted
    assert calls == ["telegram", "whatsapp", "whatsapp"]
    with StateStore(path) as store:
        attempts = store.outbound_attempts(now=NOW + timedelta(seconds=3))
        assert [a["outcome"] for a in attempts] == [
            "accepted",
            "uncertain",
            "uncertain",
        ]
        assert "body" not in str(attempts)


def test_expired_send_is_auditable_and_old_success_survives(tmp_path):
    from notifier.heartbeat import delivery_config_fingerprints

    fp = delivery_config_fingerprints(_settings())

    async def unexpected_send():
        pytest.fail("an accepted channel must not be sent again")

    path = tmp_path / "attempts.db"
    with StateStore(path) as store:
        for name in ("telegram", "whatsapp"):
            claim = store.claim_outbound_delivery(
                "incident:42", name, fp[name], now=NOW
            )
            if name == "telegram":
                store.mark_outbound_delivery_sent(
                    "incident:42", name, fp[name], claim, now=NOW
                )
                store.connection.execute(
                    "DELETE FROM outbound_attempts"
                )  # pre-upgrade row
    with StateStore(path) as store:
        for seconds, status in ((1, "leased"), (300, "uncertain")):
            report = asyncio.run(
                deliver_mobile(
                    store,
                    business_key="incident:42",
                    kind="incident",
                    payload={},
                    settings=_settings(),
                    now=NOW + timedelta(seconds=seconds),
                    telegram_sender=unexpected_send,
                    whatsapp_sender=lambda: WhatsAppDeliveryResult(True, "accepted"),
                )
            )
            assert report.status == status and not report.attempted
            assert report.channels[0].accepted
        later = NOW + timedelta(seconds=301)
        assert store.claim_outbound_delivery(
            "incident:42", "whatsapp", fp["whatsapp"], now=later
        )
        assert [a["outcome"] for a in store.outbound_attempts(now=later)] == [
            "uncertain",
            "leased",
        ]


def test_required_channel_set_must_match_exactly():
    from notifier.mobile import ChannelDelivery, MobileDeliveryReport

    ok = ChannelDelivery("telegram", True, True)
    for rows in ((), (ok,), (ok, ok)):
        report = MobileDeliveryReport("x", ("telegram", "whatsapp"), rows)
        assert report.status == "invalid_report" and not report.accepted
    assert MobileDeliveryReport("x", (), ()).status == "not_configured"


def test_preflight_refusal_and_independent_trust_generation(tmp_path, monkeypatch):
    import main

    calls = []

    async def telegram(*args, **kwargs):
        calls.append("telegram")

    def whatsapp(self, **kwargs):
        calls.append("whatsapp")
        return WhatsAppDeliveryResult(True, "accepted")

    monkeypatch.setattr(main, "send_message", telegram)
    monkeypatch.setattr("notifier.mobile.WhatsAppNotifier.send_template", whatsapp)
    settings = _settings()
    with StateStore(tmp_path / "state.db") as store:
        for index, config in enumerate(
            (
                settings,
                settings.model_copy(
                    update={"whatsapp_template_language_code": "en_GB"}
                ),
            )
        ):
            result = asyncio.run(
                main._ensure_trust_receipt(
                    store, config, now=NOW + timedelta(minutes=index)
                )
            )
            assert result == (True, True, None)
        assert calls == ["telegram", "whatsapp", "whatsapp"]
        report = asyncio.run(
            deliver_mobile(
                store,
                business_key="test:preflight",
                kind="signal",
                payload="wrong type",
                settings=settings,
                now=NOW + timedelta(minutes=2),
                whatsapp_sender=lambda: WhatsAppDeliveryResult(
                    False, "invalid_request"
                ),
            )
        )
        assert {item.outcome for item in report.channels} == {"rejected"}


def test_pre_upgrade_combined_trust_key_stays_accepted(tmp_path, monkeypatch):
    import main
    from notifier.heartbeat import delivery_config_fingerprints

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must reuse the existing channel proof")

    monkeypatch.setattr(main, "send_message", fail_if_called)
    monkeypatch.setattr(
        "notifier.mobile.WhatsAppNotifier.send_template", fail_if_called
    )
    settings = _settings()
    key = "trust:startup:2026-08-12:telegram-1:whatsapp-1"
    with StateStore(tmp_path / "legacy.db") as store:
        for channel in ("telegram", "whatsapp"):
            fp = delivery_config_fingerprints(settings)[channel]
            claim = store.claim_outbound_delivery(key, channel, fp, now=NOW)
            store.mark_outbound_delivery_sent(key, channel, fp, claim, now=NOW)
            store.record_delivery_state(
                channel,
                config_fingerprint=fp,
                configured=True,
                mode="active",
                attempted_at=NOW,
                success=True,
                now=NOW,
            )
        store.connection.execute("DELETE FROM outbound_attempts")
        assert asyncio.run(
            main._ensure_trust_receipt(store, settings, now=NOW + timedelta(minutes=2))
        ) == (False, None, None)
        assert not store.outbound_attempts(now=NOW + timedelta(minutes=2))


def test_crash_invalidates_an_older_delivery_proof_and_corruption_fails_closed(
    tmp_path,
):
    from notifier.heartbeat import delivery_config_fingerprints
    from state.cockpit import build_reliability_cockpit
    from state.store import CorruptProtectionStateError

    fingerprints = delivery_config_fingerprints(_settings())
    channel = "whatsapp"
    fp = fingerprints[channel]
    at = NOW + timedelta(minutes=6)

    def receipt():
        return build_reliability_cockpit(
            store=store,
            enabled_instruments={},
            market_contract_hashes={},
            current_delivery_fingerprints=fingerprints,
            generated_at=at,
        )

    path = tmp_path / "crash.db"
    with StateStore(path) as store:
        store.record_delivery_state(
            channel,
            configured=True,
            mode="active",
            config_fingerprint=fp,
            attempted_at=NOW,
            now=NOW,
            success=True,
        )
        assert store.claim_outbound_delivery(
            "incident:42", channel, fp, now=NOW + timedelta(seconds=1)
        )
    with StateStore(path) as store:
        snapshot = receipt()
        delivery = snapshot["delivery"][channel]
        assert snapshot["overall_color"] == "RED"
        assert delivery["outcome"] == "uncertain" and delivery["success"] is None
        assert delivery["error_code"] == "lease_expired"
        assert delivery["next_action"] == "verify_before_retry"
        assert "incident:42" not in str(snapshot) and fp not in str(snapshot)
        store.connection.execute("UPDATE outbound_attempts SET expires_at = started_at")
        with pytest.raises(CorruptProtectionStateError):
            store.outbound_attempts(now=at, business_key="other")
        assert "state_corrupt" in receipt()["reason_codes"]


def test_transport_rejection_is_distinct_from_timeout(tmp_path):
    errors = pytest.importorskip("telegram.error")

    async def rejected():
        raise errors.BadRequest("private request details")

    async def timed_out():
        raise errors.TimedOut()

    with StateStore(tmp_path / "transport.db") as store:
        for sender, expected in ((rejected, "rejected"), (timed_out, "uncertain")):
            report = asyncio.run(
                deliver_mobile(
                    store,
                    business_key=f"incident:{expected}",
                    kind="incident",
                    payload={},
                    settings=_settings(),
                    now=NOW,
                    telegram_sender=sender,
                    whatsapp_sender=lambda: WhatsAppDeliveryResult(True, "accepted"),
                )
            )
            assert report.status == expected and "private" not in repr(report)
