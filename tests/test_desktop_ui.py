from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from desktop.ui.app import create_application
from desktop.ui.client import FixtureGuardianClient, LocalSocketGuardianClient
from desktop.ui.client import GuardianClient, ManagedGuardianClient
from desktop.ui.models import (
    ChannelKind,
    DashboardSnapshot,
    PayloadError,
    StatusColor,
    public_config_update,
)
from desktop.ui.theme import APP_QSS
from desktop.ui.widgets import StatusBadge
from guardian.application import GuardianApplication, GuardianBackend
from guardian.transport_qt import QtGuardianServer


FIXTURE = Path("desktop/ui/fixtures/guardian.json")
TOKEN = "a" * 43


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["alpha-guard-ui-tests"])
    assert isinstance(app, QApplication)
    return app


def _wait_until(
    app: QApplication,
    condition,
    *,
    timeout_ms: int = 3_000,
) -> bool:
    if condition():
        return True
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    poll = QTimer()
    poll.setInterval(10)

    def check() -> None:
        if condition():
            loop.quit()

    poll.timeout.connect(check)
    timer.start(timeout_ms)
    poll.start()
    loop.exec()
    poll.stop()
    app.processEvents()
    return bool(condition())


def _fixture_payload() -> dict:
    value = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _fixture_snapshot() -> DashboardSnapshot:
    payload = _fixture_payload()
    return DashboardSnapshot.from_payloads(
        health=payload["health"],
        cockpit=payload["cockpit"],
        config=payload["config"],
        incidents=payload["incidents"],
        providers=payload["providers"],
    )


def test_fixture_maps_to_typed_redacted_dashboard() -> None:
    snapshot = _fixture_snapshot()

    assert snapshot.health.source == "fixture"
    assert snapshot.cockpit.receipt_id == "CPT-20260812-112600"
    assert snapshot.cockpit.overall_color is StatusColor.AMBER
    assert {asset.symbol for asset in snapshot.assets} == {
        "AAPL",
        "MSFT",
        "NVDA",
        "00700",
        "09988",
    }
    assert {channel.kind for channel in snapshot.channels} == set(ChannelKind)
    assert snapshot.channels[0].recipient_hint.endswith("4821")
    rendered = FIXTURE.read_text(encoding="utf-8").lower()
    assert "bot_token" not in rendered
    assert "access_token" not in rendered
    assert "chat_id" not in rendered
    assert "sqlite" not in rendered


def test_invalid_or_naive_timestamps_fail_closed() -> None:
    payload = _fixture_payload()
    payload["cockpit"]["generated_at"] = "2026-08-12T03:26:00"

    with pytest.raises(PayloadError, match="timestamp_offset"):
        DashboardSnapshot.from_payloads(
            health=payload["health"],
            cockpit=payload["cockpit"],
            config=payload["config"],
            incidents=payload["incidents"],
            providers=payload["providers"],
        )


def test_public_config_update_cannot_carry_channel_secrets() -> None:
    snapshot = _fixture_snapshot()
    update = public_config_update(snapshot.preferences, snapshot.config_revision)

    assert set(update) == {"revision", "preferences"}
    rendered = json.dumps(update, sort_keys=True).lower()
    for forbidden in ("token", "secret", "chat_id", "phone_number", "sqlite"):
        assert forbidden not in rendered


def test_five_status_badges_have_text_not_color_alone(qt_app: QApplication) -> None:
    badges = [StatusBadge(color) for color in StatusColor]

    assert len(badges) == 5
    for badge, color in zip(badges, StatusColor, strict=True):
        assert badge.property("statusColor") == color.value
        assert color.value not in badge.text()
        assert "状态：" in badge.accessibleName()
        assert len(badge.text()) > 5
    assert all(f'QLabel[statusColor="{color.value}"]' in APP_QSS for color in StatusColor)
    qt_app.processEvents()


def test_fixture_window_loads_overview_and_navigates_all_pages(
    qt_app: QApplication,
) -> None:
    client = FixtureGuardianClient(FIXTURE)
    app, window = create_application(
        ["alpha-guard-ui-tests"], client=client, auto_refresh=True
    )
    assert app is qt_app
    window.show()

    assert _wait_until(qt_app, lambda: window.snapshot is not None)
    assert window.stack.count() == 6
    assert "局部退化" in window.overall_badge.text()
    assert window.overview_page.receipt_id.text().endswith("CPT-20260812-112600")
    for index, key in enumerate(
        ("overview", "assets", "incidents", "providers", "settings")
    ):
        window.sidebar.nav_buttons[key].click()
        assert window.stack.currentIndex() == index
    assert window.assets_page.table.rowCount() == 5
    assert window.providers_page.table.rowCount() == 4
    assert set(window.settings_page.channel_cards) == set(ChannelKind)
    window.close()
    qt_app.processEvents()


def test_overview_and_navigation_reflow_for_compact_desktop(
    qt_app: QApplication,
) -> None:
    client = FixtureGuardianClient(FIXTURE)
    _app, window = create_application(
        ["alpha-guard-ui-tests"], client=client, auto_refresh=False
    )
    window.resize(1000, 700)
    window.show()
    qt_app.processEvents()

    assert window.sidebar.width() == 78
    assert window.sidebar.brand.text() == "AG"
    assert window.overview_page._compact is True
    window.resize(1360, 820)
    qt_app.processEvents()
    assert window.sidebar.width() == 218
    assert window.overview_page._compact is False
    window.close()


class _FakeGuardianClient(GuardianClient):
    def __init__(self) -> None:
        super().__init__()
        self.refresh_count = 0
        self.closed = False

    def refresh(self) -> None:
        self.refresh_count += 1

    def refresh_research(self) -> None:
        self.research_ready.emit(FixtureGuardianClient()._research_payload)

    def request_scan(self) -> None:
        pass

    def test_channel(self, channel: ChannelKind) -> None:
        del channel

    def update_preferences(self, preferences, *, revision: int) -> None:
        del preferences, revision

    def close(self) -> None:
        self.closed = True


def test_managed_client_starts_guardian_once_and_reconnects_bounded(
    qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _FakeGuardianClient()
    launches: list[tuple[str, list[str]]] = []

    class FakeProcess:
        @staticmethod
        def startDetached(program: str, arguments: list[str]):  # noqa: N802
            launches.append((program, arguments))
            return True, 4312

    monkeypatch.setattr("desktop.ui.client.QProcess", FakeProcess)
    monkeypatch.setattr(ManagedGuardianClient, "_RECONNECT_DELAYS_MS", (1, 1))
    managed = ManagedGuardianClient(transport)
    failures: list[tuple[str, str]] = []
    managed.request_failed.connect(lambda purpose, code: failures.append((purpose, code)))

    managed.refresh()
    transport.request_failed.emit("refresh", "guardian_unavailable")
    assert _wait_until(qt_app, lambda: transport.refresh_count == 2)
    transport.request_failed.emit("refresh", "guardian_unavailable")
    assert _wait_until(qt_app, lambda: transport.refresh_count == 3)
    transport.request_failed.emit("refresh", "guardian_unavailable")

    assert launches == [("alpha-guard-guardian", [])]
    assert failures == [("refresh", "guardian_unavailable")]
    managed.close()
    assert transport.closed is True


def test_create_application_defaults_to_production_client(
    qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desktop.ui import app as app_module

    production = _FakeGuardianClient()
    calls: list[bool] = []

    def factory() -> GuardianClient:
        calls.append(True)
        return production

    monkeypatch.setattr(app_module, "create_production_client", factory)
    app, window = app_module.create_application(
        ["alpha-guard-desktop"], auto_refresh=False
    )
    assert app is qt_app
    assert window.client is production
    assert calls == [True]
    window.close()


def test_run_uses_fixture_only_with_explicit_demo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desktop.ui import app as app_module

    captured: list[GuardianClient] = []

    class FakeApp:
        def exec(self) -> int:
            return 17

    class FakeWindow:
        def show(self) -> None:
            pass

    def create(argv, *, client, auto_refresh=True):
        del argv, auto_refresh
        captured.append(client)
        return FakeApp(), FakeWindow()

    monkeypatch.setattr(app_module, "create_application", create)
    monkeypatch.setattr(
        app_module,
        "create_production_client",
        lambda: pytest.fail("demo must not touch production token/IPC"),
    )

    assert app_module.run(["alpha-guard-desktop", "--demo"]) == 17
    assert len(captured) == 1
    assert isinstance(captured[0], FixtureGuardianClient)


class _FixtureBackend(GuardianBackend):
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[str] = []

    def _result(self, method: str, value: object) -> object:
        self.calls.append(method)
        return value

    def health_get(self, params, context):
        del context
        assert params == {}
        return self._result("health.get", self.payload["health"])

    def cockpit_get(self, params, context):
        del context
        assert params == {}
        cockpit = dict(self.payload["cockpit"])
        cockpit["incidents"] = self.payload["incidents"]
        cockpit["providers"] = self.payload["providers"]
        return self._result("cockpit.get", cockpit)

    def config_get(self, params, context):
        del context
        assert params == {}
        return self._result("config.get", self.payload["config"])

    def incidents_list(self, params, context):
        del context
        assert params == {"limit": 50}
        return self._result("incidents.list", self.payload["incidents"])

    def providers_list(self, params, context):
        del context
        assert params == {}
        return self._result("providers.list", self.payload["providers"])

    def runs_list(self, params, context):
        del context
        assert params == {"limit": 50}
        return self._result("runs.list", {"items": []})


def test_local_socket_client_uses_canonical_json_rpc_without_blocking_ui(
    qt_app: QApplication,
) -> None:
    backend = _FixtureBackend(_fixture_payload())
    application = GuardianApplication(TOKEN, backend=backend)
    server_name = f"alpha-guard.ui.{uuid.uuid4().hex[:12]}"
    server = QtGuardianServer(server_name, application.handle_json)
    server.start()
    client = LocalSocketGuardianClient(server_name, TOKEN, request_timeout_ms=2_000)
    snapshots: list[DashboardSnapshot] = []
    errors: list[tuple[str, str]] = []
    ui_ticks: list[bool] = []
    client.snapshot_ready.connect(snapshots.append)
    client.request_failed.connect(lambda purpose, code: errors.append((purpose, code)))
    QTimer.singleShot(0, lambda: ui_ticks.append(True))

    try:
        client.refresh()
        assert _wait_until(qt_app, lambda: bool(snapshots) or bool(errors), timeout_ms=4_000)
        assert errors == []
        assert ui_ticks == [True]
        assert snapshots[0].cockpit.receipt_id == "CPT-20260812-112600"
        assert set(backend.calls) == {
            "health.get",
            "cockpit.get",
            "config.get",
            "incidents.list",
        }
        assert snapshots[0].providers == _fixture_snapshot().providers
        assert len(backend.calls) == 4
        assert client._transport.pending_request_ids == ()
    finally:
        client.close()
        server.stop()
        qt_app.processEvents()


def test_ui_modules_do_not_import_state_store_or_notification_secrets() -> None:
    source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(Path("desktop/ui").glob("*.py"))
    )
    assert "from state" not in source
    assert "import state" not in source
    assert "StateStore" not in source
    assert "TELEGRAM_BOT_TOKEN" not in source
    assert "WHATSAPP_ACCESS_TOKEN" not in source
    assert "sqlite3" not in source


def test_reconnect_without_snapshot_keeps_cached_badge(qt_app):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from desktop.ui.window import MainWindow

    at = datetime(2026, 8, 11, 1, 35, tzinfo=UTC)
    client = _FakeGuardianClient()
    window = MainWindow(client, auto_refresh=False, clock=lambda: at)
    window.resize(980, 710)
    window.setStyleSheet("* {font-size: 16px;}")
    window.show()
    original = _fixture_snapshot()
    old = replace(
        original,
        cockpit=replace(
            original.cockpit,
            generated_at=at,
            state="HEALTHY",
            overall_color=StatusColor.GREEN,
        ),
    )
    client.snapshot_ready.emit(old)
    at += timedelta(days=1, minutes=1)
    client.connection_state_changed.emit("disconnected")
    at += timedelta(seconds=11)
    window.statusBar().clearMessage()
    client.connection_state_changed.emit("connected")
    client.request_failed.emit("refresh", "incomplete_response")
    client.snapshot_ready.emit(old)
    qt_app.processEvents()
    assert window.cached and "缓存" in window.snapshot_notice.text()
    assert "2026-08-11" in window.snapshot_notice.text()
    assert "fixture" in window.snapshot_notice.text()
    assert all(not panel.cached.isHidden() for panel in window.overview_page.panels)
    assert window.overall_badge.property("statusColor") == "GRAY"
    client.snapshot_ready.emit(original)
    assert not window.cached and "局部退化" in window.overall_badge.text()
    assert all(panel.cached.isHidden() for panel in window.overview_page.panels)
    client.snapshot_ready.emit(old)
    assert window.snapshot is original
    assert not window.cached
    assert window.snapshot_notice.width() <= window.width()
    from PySide6.QtWidgets import QScrollArea

    qt_app.processEvents()
    view = window.overview_page.findChild(QScrollArea)
    assert window.overview_page.content.width() <= view.viewport().width()
    window.close()


@pytest.mark.parametrize(
    "missing",
    [
        ("cockpit", "providers"),
        ("cockpit", "delivery", "whatsapp"),
        ("cockpit", "delivery", "telegram", "error_code"),
        ("cockpit", "schedule"),
        ("cockpit", "schedule", "markets"),
        ("cockpit", "schedule", "slo_30d", "violations"),
        ("cockpit", "schedule", "markets", 0, "slo_30d"),
        ("cockpit", "silence", "fresh_data"),
        ("cockpit", "silence", "trusted_decision", "known"),
        ("config", "revision"),
    ],
)
def test_incomplete_refresh_never_publishes_a_snapshot(qt_app, missing):
    payload = _fixture_payload()
    payload["cockpit"]["providers"] = payload["providers"]
    parent = payload
    for key in missing[:-1]:
        parent = parent[key]
    del parent[missing[-1]]
    client = LocalSocketGuardianClient("offline", TOKEN)
    snapshots, errors = [], []
    client.snapshot_ready.connect(snapshots.append)
    client.request_failed.connect(lambda purpose, code: errors.append((purpose, code)))
    client._complete_refresh(
        {
            "results": {
                "cockpit.get": payload["cockpit"],
                "config.get": payload["config"],
                "health.get": payload["health"],
                "incidents.list": payload["incidents"],
            }
        }
    )
    assert not snapshots and errors == [("refresh", "incomplete_response")]
    client.close()


@pytest.fixture(scope="module")
def offline_receipts():
    from replay_reliability import replay

    return {frame["case"]: row for row, frame in replay() if frame["market"] == "US"}


@pytest.mark.parametrize(
    ("case", "scan_color", "incident_color"),
    [
        ("channel_timeout", "GREEN", "RED"),
        ("duplicate", "GREEN", "BLUE"),
        ("second_full", "GREEN", "GREEN"),
        ("at_deadline", "BLUE", "GREEN"),
        ("missed", "RED", "RED"),
    ],
)
def test_summary_badges_reflect_their_own_evidence(
    qt_app, offline_receipts, case, scan_color, incident_color
):
    from desktop.ui.pages import IncidentsPage, OverviewPage

    receipt = offline_receipts[case]
    snapshot = DashboardSnapshot.from_payloads(
        health=_fixture_payload()["health"],
        cockpit=receipt,
        config={},
        incidents={"items": []},
        providers=receipt["providers"],
    )
    overview = OverviewPage()
    incidents = IncidentsPage()
    overview.set_snapshot(snapshot)
    incidents.set_snapshot(snapshot)
    summary = overview.scan_panel.body.itemAt(0).layout().itemAt(0).widget()
    assert summary.property("statusColor") == scan_color
    assert incidents.open_badge.property("statusColor") == incident_color
    if case == "missed":
        assert ".000001" in overview.generated_at.text()
    overview.close()
    incidents.close()


def test_refresh_accepts_explicitly_empty_and_unknown_evidence(qt_app, offline_receipts):
    from state.cockpit import build_corrupt_reliability_cockpit

    fixture = _fixture_payload()
    client = LocalSocketGuardianClient("offline", TOKEN)
    snapshots, errors = [], []
    client.snapshot_ready.connect(snapshots.append)
    client.request_failed.connect(lambda purpose, code: errors.append((purpose, code)))
    empty = build_corrupt_reliability_cockpit(
        generated_at=_fixture_snapshot().cockpit.generated_at,
        enabled_instruments={},
    )
    try:
        for receipt in [*offline_receipts.values(), empty]:
            client._complete_refresh(
                {
                    "results": {
                        "cockpit.get": receipt,
                        "config.get": fixture["config"],
                        "health.get": fixture["health"],
                        "incidents.list": {"items": []},
                    }
                }
            )
        assert not errors and len(snapshots) == len(offline_receipts) + 1
        assert not snapshots[-1].cockpit.markets
        assert not snapshots[-1].cockpit.fresh_data.known
        assert snapshots[-1].cockpit.overall_color is StatusColor.RED
    finally:
        client.close()
