from __future__ import annotations

import copy
import io
import json

import pytest
from rich.console import Console

import main
from desktop.ui.models import DashboardSnapshot
from replay_reliability import GOLDEN, replay, verify


@pytest.fixture(scope="module")
def frames():
    return replay()


def test_replay_duplicate_observation_does_not_recover(frames):
    actual = [frame for _, frame in frames]
    verify(json.loads(GOLDEN.read_text()), actual)
    assert frames == replay()
    cases = {row["case"]: row for row in actual}
    first, duplicate, restored = (
        cases[key] for key in ("first_full", "duplicate", "second_full")
    )
    assert (
        first["observation_id"]
        == duplicate["observation_id"]
        != restored["observation_id"]
    )
    assert first["color"] == duplicate["color"] == "BLUE"
    assert not duplicate["edges"] and not duplicate["notification_edges"]
    assert restored["color"] == "GREEN" and restored["notification_edges"] == [
        "recovered"
    ]
    assert cases["missed"]["color"] == "RED"
    assert "stale_data" in cases["one_stale"]["reasons"]
    assert cases["one_stale"]["instruments"]["AAA"]["decision"] == "UNKNOWN"
    assert cases["lunch"]["phase"] == "closed"


def test_first_difference_reports_timestamp_instrument_and_field(frames):
    actual = [frame for _, frame in frames]
    expected = copy.deepcopy(actual)
    expected[1]["instruments"]["AAA"]["source"] = None
    with pytest.raises(
        AssertionError, match=r"2024-03-11T13:35:00Z.*instruments.AAA.source"
    ):
        verify(expected, actual)


def test_grouped_incident_retains_per_instrument_evidence(frames):
    receipts = {frame["case"]: receipt for receipt, frame in frames}
    provider, channel = receipts["channel_timeout"]["timeline"]
    assert provider["scope"] == "US" and provider["reason_codes"] == ["timeout"]
    assert [row["ticker"] for row in provider["evidence"]] == ["AAA", "BBB", "CCC"]
    assert provider["evidence"][0]["unavailable"] == ["AAA.price"]
    assert [row["usable"] for row in provider["evidence"]] == [
        [],
        ["BBB.price"],
        ["CCC.price"],
    ]
    assert channel["scope"] == "whatsapp" and channel["status"] == "OPEN"
    assert "结果未知" in channel["summary"]
    assert receipts["partial"]["timeline"][1]["status"] == "RESOLVED"
    assert receipts["duplicate"]["timeline"][0]["progress"] == "1/2"
    assert receipts["second_full"]["timeline"][0]["status"] == "RESOLVED"
    assert receipts["baseline"]["timeline"] == []


def test_cli_and_desktop_read_same_replay_frames(frames, monkeypatch):
    for receipt, frame in frames:
        stream = io.StringIO()
        monkeypatch.setattr(
            main, "console", Console(file=stream, width=240, no_color=True)
        )
        main._render_reliability_cockpit(receipt)
        output = stream.getvalue()
        dashboard = DashboardSnapshot.from_payloads(
            health={
                "source": "fixture",
                "guardian": {"state": "RUNNING", "color": "GREEN"},
            },
            cockpit=json.loads(json.dumps(receipt)),
            config={},
            providers=receipt["providers"],
            incidents={"items": []},
        )
        assert dashboard.cockpit.overall_color.value == frame["color"] in output
        assert dashboard.cockpit.state == frame["state"] in output
        assert dashboard.cockpit.markets[0].market == frame["market"] in output
        assert dashboard.cockpit.markets[0].deadline_state == frame["window"] in output
        assert list(dashboard.cockpit.reason_codes) == frame["reasons"]
        assert all(reason in output for reason in frame["reasons"])
        assert [list(item.next_actions) for item in dashboard.incidents] == frame[
            "actions"
        ]
        assert all(action in output for row in frame["actions"] for action in row)
