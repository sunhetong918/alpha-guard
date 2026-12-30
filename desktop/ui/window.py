"""Main desktop shell and connected local investment workflows."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QKeySequence, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QScrollArea,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .client import GuardianClient
from .formatters import format_time, state_label
from .models import ActionReceipt, ChannelKind, DashboardSnapshot, StatusColor
from .pages import (
    AssetsPage,
    IncidentsPage,
    OverviewPage,
    ProvidersPage,
    SettingsPage,
)
from .research_page import ResearchPage
from .watchlist_page import WatchlistPage
from .review_page import ReviewPage
from .progress_page import RunProgressPage
from .portfolio_page import PortfolioPage
from .event_page import EventCalendarPage
from .instrument_page import InstrumentOverviewPage
from .widgets import StatusBadge, repolish


NAV_ITEMS = (
    ("overview", "◎", "值班摘要"),
    ("assets", "◇", "自选股票"),
    ("incidents", "!", "事故记录"),
    ("providers", "≋", "外部能力"),
    ("settings", "⚙", "设置与通道"),
    ("research", "⌕", "投资研究"),
)


SAFE_ERROR_MESSAGES = {
    "request_timeout": "Guardian 请求超时",
    "guardian_disconnected": "Guardian 连接已断开",
    "connection_refusederror": "Guardian 未启动或拒绝连接",
    "servernotfounderror": "找不到 Guardian 本地端点",
    "invalid_response": "Guardian 返回了无效回执",
    "incomplete_response": "Guardian 回执不完整",
    "response_too_large": "Guardian 回执超过安全大小限制",
    "unsupported_channel": "该通道不支持从桌面发起测试",
    "fixture_unavailable": "离线 fixture 无法读取",
}


class Sidebar(QFrame):
    page_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(218)
        self._compact = False
        root = QVBoxLayout(self)
        root.setContentsMargins(13, 18, 13, 14)
        root.setSpacing(5)
        brand = QLabel("ALPHA\nGUARD")
        brand.setObjectName("brandMark")
        brand.setAccessibleName("Alpha Guard")
        self.brand = brand
        self.brand_sub = QLabel("TRUSTED SILENCE / LOCAL")
        self.brand_sub.setObjectName("brandSub")
        root.addWidget(brand)
        root.addWidget(self.brand_sub)
        root.addSpacing(22)
        self.buttons = QButtonGroup(self)
        self.buttons.setExclusive(True)
        self.nav_buttons: dict[str, QPushButton] = {}
        for index, (key, glyph, title) in enumerate(NAV_ITEMS):
            button = QPushButton(f"{glyph}   {title}")
            button.setCheckable(True)
            button.setProperty("nav", True)
            button.setProperty("pageKey", key)
            button.setAccessibleName(title)
            button.setToolTip(title)
            button.toggled.connect(
                lambda checked, current=key: (
                    self.page_requested.emit(current) if checked else None
                )
            )
            self.buttons.addButton(button, index)
            self.nav_buttons[key] = button
            root.addWidget(button)
        self.nav_buttons["overview"].setChecked(True)
        root.addStretch(1)
        local = QFrame()
        local.setObjectName("noticePanel")
        local_layout = QVBoxLayout(local)
        local_layout.setContentsMargins(10, 9, 10, 9)
        self.local_title = QLabel("LOCAL ONLY")
        self.local_title.setObjectName("eyebrow")
        self.local_detail = QLabel("无券商连接\n无交易能力")
        self.local_detail.setObjectName("helpText")
        self.local_detail.setWordWrap(True)
        local_layout.addWidget(self.local_title)
        local_layout.addWidget(self.local_detail)
        root.addWidget(local)

    def set_compact(self, compact: bool) -> None:
        if self._compact == compact:
            return
        self._compact = compact
        self.setFixedWidth(78 if compact else 218)
        self.brand.setText("AG" if compact else "ALPHA\nGUARD")
        self.brand_sub.setVisible(not compact)
        self.local_detail.setVisible(not compact)
        self.local_title.setText("LCL" if compact else "LOCAL ONLY")
        for key, glyph, title in NAV_ITEMS:
            self.nav_buttons[key].setText(glyph if compact else f"{glyph}   {title}")
            self.nav_buttons[key].setStyleSheet(
                "text-align: center;" if compact else ""
            )


class MainWindow(QMainWindow):
    def __init__(
        self,
        client: GuardianClient,
        *,
        auto_refresh: bool = True,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.snapshot: DashboardSnapshot | None = None
        self._clock = clock
        self._refreshed_at: datetime | None = None
        self.cached = False
        self._research_state: str | None = None
        self._close_state_unverified = False
        self._close_allowed = False
        self._close_wait: str | None = None
        self._close_stop_accepted = False
        self._client_busy = False
        self._close_fresh_read_started = False
        self._close_read_pending = False
        self._close_dialog: QMessageBox | None = None
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self._close_confirmation_timeout)
        self._close_poll = QTimer(self)
        self._close_poll.setInterval(1000)
        self._close_poll.timeout.connect(self._poll_close_confirmation)
        self._page_keys = [item[0] for item in NAV_ITEMS]
        self.setObjectName("alphaGuardMainWindow")
        self.setWindowTitle("Alpha Guard · 可信沉默值班台")
        self.resize(1360, 860)
        self.setMinimumSize(960, 640)

        root_widget = QWidget()
        root_widget.setObjectName("appRoot")
        root = QHBoxLayout(root_widget)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.sidebar = Sidebar()
        self.sidebar.page_requested.connect(self.show_page)
        root.addWidget(self.sidebar)

        stage = QWidget()
        stage_layout = QVBoxLayout(stage)
        stage_layout.setContentsMargins(0, 0, 0, 0)
        stage_layout.setSpacing(0)
        stage_layout.addWidget(self._build_topbar())
        self.snapshot_notice = QLabel("等待首份完整回执")
        self.snapshot_notice.setObjectName("snapshotNotice")
        self.snapshot_notice.setWordWrap(True)
        stage_layout.addWidget(self.snapshot_notice)
        self.stack = QStackedWidget()
        self.stack.setObjectName("pageStack")
        self.overview_page = OverviewPage()
        self.assets_page = AssetsPage()
        self.incidents_page = IncidentsPage()
        self.providers_page = ProvidersPage()
        self.settings_page = SettingsPage()
        self.research_page = ResearchPage(self.client)
        self.watchlist_page = WatchlistPage(self.client)
        self.instrument_page = InstrumentOverviewPage(self.client)
        self.instrument_scroll = self._workflow_scroll(self.instrument_page)
        self.portfolio_page = PortfolioPage(self.client)
        self.portfolio_scroll = self._workflow_scroll(self.portfolio_page)
        self._instrument_return_key = ""
        self.assets_tabs = QTabWidget()
        self.watchlist_scroll = self._workflow_scroll(self.watchlist_page)
        self.assets_tabs.addTab(self.watchlist_scroll, "自选与规则")
        self.assets_tabs.addTab(self.assets_page, "监控证据")
        self.assets_tabs.addTab(self.instrument_scroll, "证券概览")
        self.assets_tabs.addTab(self.portfolio_scroll, "只读持仓")
        self.assets_tabs.currentChanged.connect(self._activate_assets_tab)
        self.instrument_return_button = QPushButton("返回证券概览")
        self.instrument_return_button.hide()
        self.instrument_return_button.clicked.connect(
            lambda: self._show_instrument_overview(self._instrument_return_key))
        research_layout = self.research_page.layout()
        if isinstance(research_layout, QVBoxLayout):
            research_layout.insertWidget(1, self.instrument_return_button)
        self.review_page = ReviewPage(self.client)
        self.progress_page = RunProgressPage(self.client)
        self.event_page = EventCalendarPage(self.client)
        self.review_scroll = self._workflow_scroll(self.review_page)
        self.progress_scroll = self._workflow_scroll(self.progress_page)
        self.event_scroll = self._workflow_scroll(self.event_page)
        self.research_page.tabs.insertTab(1, self.review_scroll, "核验与复盘")
        self.research_page.tabs.insertTab(2, self.event_scroll, "事件日历")
        self.research_page.tabs.insertTab(3, self.progress_scroll, "任务与续跑")
        self.research_page.tabs.currentChanged.connect(self._activate_workflow_tab)
        self.watchlist_page.view_research_requested.connect(self._show_instrument_review)
        self.watchlist_page.view_events_requested.connect(self._show_instrument_events)
        self.watchlist_page.overview_requested.connect(self._show_instrument_overview)
        self.instrument_page.back_requested.connect(self._return_to_watchlist)
        self.instrument_page.review_requested.connect(self._overview_review)
        self.instrument_page.events_requested.connect(self._overview_events)
        self.instrument_page.report_requested.connect(self._overview_report)
        self.research_page.instrument_requested.connect(self._show_instrument_overview)
        self.client.research_detail_ready.connect(self._update_instrument_return)
        self.research_page.review_requested.connect(self._show_report_review)
        self.review_page.view_report_requested.connect(self._show_original_report)
        self.progress_page.report_requested.connect(self._show_original_report)
        self.pages = (
            self.overview_page,
            self.assets_page,
            self.incidents_page,
            self.providers_page,
            self.settings_page,
            self.research_page,
        )
        for page in self.pages:
            self.stack.addWidget(self.assets_tabs if page is self.assets_page else page)
        stage_layout.addWidget(self.stack, 1)
        stage_layout.addWidget(self._build_safety_footer())
        root.addWidget(stage, 1)
        self.setCentralWidget(root_widget)

        status_bar = QStatusBar()
        status_bar.setSizeGripEnabled(False)
        self.setStatusBar(status_bar)
        status_bar.showMessage("正在等待 Guardian 回执…")

        self._connect_client()
        self.settings_page.test_channel_requested.connect(self._test_channel)
        self.settings_page.save_requested.connect(self._save_preferences)
        QShortcut(QKeySequence("Ctrl+R"), self, self.client.refresh)
        QShortcut(QKeySequence("Ctrl+Shift+R"), self, self._request_scan)
        QShortcut(QKeySequence("Meta+1"), self, lambda: self.show_page("overview"))
        QShortcut(QKeySequence("Meta+2"), self, lambda: self.show_page("assets"))
        QShortcut(QKeySequence("Meta+3"), self, lambda: self.show_page("incidents"))
        if auto_refresh:
            QTimer.singleShot(0, self.client.refresh)
            QTimer.singleShot(0, self.client.refresh_research)

    def _build_topbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topbar")
        bar.setFixedHeight(67)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(20, 0, 20, 0)
        layout.setSpacing(12)
        duty = QVBoxLayout()
        duty.setSpacing(2)
        duty_code = QLabel("DUTY CONSOLE / 本地值班")
        duty_code.setObjectName("eyebrow")
        self.connection_label = QLabel("等待本地 Guardian")
        self.connection_label.setObjectName("helpText")
        duty.addWidget(duty_code)
        duty.addWidget(self.connection_label)
        layout.addLayout(duty)
        layout.addSpacing(12)
        self.overall_badge = StatusBadge(StatusColor.GRAY, "等待回执")
        self.guardian_badge = StatusBadge(StatusColor.GRAY, "Guardian 未连接")
        layout.addWidget(self.overall_badge)
        layout.addWidget(self.guardian_badge)
        layout.addStretch(1)
        self.heartbeat_label = QLabel("HEARTBEAT —")
        self.heartbeat_label.setObjectName("mono")
        layout.addWidget(self.heartbeat_label)
        self.refresh_button = QPushButton("刷新回执")
        self.refresh_button.setObjectName("refreshButton")
        self.refresh_button.setProperty("quiet", True)
        self.refresh_button.clicked.connect(self.client.refresh)
        self.scan_button = QPushButton("运行一次扫描")
        self.scan_button.setObjectName("scanButton")
        self.scan_button.setProperty("primary", True)
        self.scan_button.clicked.connect(self._request_scan)
        layout.addWidget(self.refresh_button)
        layout.addWidget(self.scan_button)
        return bar

    def _build_safety_footer(self) -> QFrame:
        footer = QFrame()
        footer.setObjectName("safetyFooter")
        footer.setFixedHeight(37)
        layout = QHBoxLayout(footer)
        layout.setContentsMargins(20, 0, 20, 0)
        layout.setSpacing(14)
        guardrail = QLabel("READ-ONLY DECISION SUPPORT")
        guardrail.setObjectName("eyebrow")
        copy = QLabel("仅供人工核验 · 不构成投资建议 · 不连接券商 · 不执行交易")
        copy.setObjectName("helpText")
        layout.addWidget(guardrail)
        layout.addWidget(copy)
        layout.addStretch(1)
        self.source_label = QLabel("SOURCE / —")
        self.source_label.setObjectName("eyebrow")
        layout.addWidget(self.source_label)
        return footer

    def _connect_client(self) -> None:
        self.client.snapshot_ready.connect(self.set_snapshot)
        self.client.request_failed.connect(self._show_error)
        self.client.busy_changed.connect(self._set_busy)
        self.client.action_completed.connect(self._show_action)
        self.client.configuration_saved.connect(self._show_configuration_saved)
        self.client.connection_state_changed.connect(self._connection_changed)
        self.client.research_ready.connect(self._research_state_received)
        self.client.action_completed.connect(self._research_close_action)
        self.client.request_failed.connect(self._research_close_failed)

    def show_page(self, key: str) -> None:
        try:
            index = self._page_keys.index(key)
        except ValueError:
            return
        self.stack.setCurrentIndex(index)
        self.scan_button.setVisible(key != "research")
        button = self.sidebar.nav_buttons[key]
        button.blockSignals(True)
        button.setChecked(True)
        button.blockSignals(False)
        if key == "research":
            self.research_page.activate()
        else:
            self.research_page.deactivate()
        if key == "assets" and self.assets_tabs.currentWidget() is self.watchlist_scroll:
            self.watchlist_page.activate()
        else:
            self.watchlist_page.deactivate()
        self._activate_workflow_tab()

    def _activate_assets_tab(self, _index: int = 0) -> None:
        if self.stack.currentWidget() is not self.assets_tabs:
            return
        if self.assets_tabs.currentWidget() is self.portfolio_scroll:
            self.portfolio_page.activate()
        if self.assets_tabs.currentWidget() is self.watchlist_scroll:
            self.watchlist_page.activate()
        else:
            self.watchlist_page.deactivate()
            if self.assets_tabs.currentWidget() is self.instrument_scroll:
                self.instrument_page.refresh()

    def _show_instrument_overview(self, key: str) -> None:
        if not key:
            return
        self.assets_tabs.blockSignals(True)
        self.assets_tabs.setCurrentWidget(self.instrument_scroll)
        self.assets_tabs.blockSignals(False)
        self.show_page("assets")
        self.instrument_page.show_instrument(key)

    def _return_to_watchlist(self) -> None:
        self.assets_tabs.blockSignals(True)
        self.assets_tabs.setCurrentWidget(self.watchlist_scroll)
        self.assets_tabs.blockSignals(False)
        self.show_page("assets")

    def _set_instrument_return(self, key: str) -> None:
        self._instrument_return_key = key
        self.instrument_return_button.setText(f"返回 {key} 证券概览")
        self.instrument_return_button.setVisible(bool(key))

    def _overview_review(self, key: str) -> None:
        self._set_instrument_return(key)
        self._show_instrument_review(key)

    def _overview_events(self, key: str) -> None:
        self._set_instrument_return(key)
        self._show_instrument_events(key)

    def _overview_report(self, report_id: str) -> None:
        self._set_instrument_return(self.instrument_page.instrument)
        self._show_original_report(report_id)

    def _update_instrument_return(self, payload: object) -> None:
        if (not self._instrument_return_key or not isinstance(payload, dict)
                or payload.get("kind") != "report"
                or payload.get("id") != self.research_page._selected.get("report")):
            return
        key = self.research_page._report_instrument()
        if key:
            self._set_instrument_return(key)

    @staticmethod
    def _workflow_scroll(page: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        layout = page.layout()
        if layout is not None:
            layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        scroll.setWidget(page)
        return scroll

    def _activate_workflow_tab(self, _index: int = 0) -> None:
        current = (self.research_page.tabs.currentWidget()
                   if self.stack.currentWidget() is self.research_page else None)
        for page, container in ((self.review_page, self.review_scroll),
                                (self.event_page, self.event_scroll),
                                (self.progress_page, self.progress_scroll)):
            if container is current:
                page.activate()
            else:
                page.deactivate()

    def _show_instrument_review(self, key: str) -> None:
        self.review_page.set_instrument(key)
        self.research_page.tabs.setCurrentWidget(self.review_scroll)
        self.show_page("research")

    def _show_instrument_events(self, key: str) -> None:
        self.event_page.set_instrument(key)
        self.research_page.tabs.setCurrentWidget(self.event_scroll)
        self.show_page("research")

    def _show_report_review(self, report_id: str) -> None:
        if not report_id:
            return
        self.research_page.tabs.setCurrentWidget(self.review_scroll)
        self.show_page("research")
        self.review_page.set_report(report_id)

    def _show_original_report(self, report_id: str) -> None:
        if not report_id:
            return
        self.show_page("research")
        self.research_page._select_detail("report", report_id)
        for index in range(self.research_page.tabs.count()):
            panel = self.research_page.tabs.widget(index)
            if panel is not None and panel.isAncestorOf(self.research_page.report_table):
                self.research_page.tabs.setCurrentIndex(index)
                break

    def _snapshot_status(self, cached: bool) -> None:
        self.cached = cached
        snapshot = self.snapshot
        if cached:
            self.overall_badge.set_status(
                StatusColor.GRAY, "历史快照" if snapshot else "保护未知"
            )
            self.guardian_badge.set_status(StatusColor.RED, "Guardian 未确认")
        for panel in self.overview_page.panels:
            panel.cached.setVisible(cached and snapshot is not None)
        if snapshot:
            zone = snapshot.preferences.timezone
            source = "离线 fixture · " if snapshot.health.source == "fixture" else ""
            label = "缓存 · 当前保护未知" if cached else "完整快照"
            text = (
                f"{source}{label}    生成 {format_time(snapshot.cockpit.generated_at, zone, precise=True)}"
                f"    最近刷新成功 {format_time(self._refreshed_at, zone)}"
            )
        else:
            text = "当前保护未知 · 尚未收到完整回执"
        self.snapshot_notice.setText(text)
        self.snapshot_notice.setProperty("cached", cached)
        repolish(self.snapshot_notice)

    def set_snapshot(self, snapshot: DashboardSnapshot) -> None:
        if self.snapshot is not None:
            previous = self.snapshot.cockpit.generated_at
            if snapshot.cockpit.generated_at < previous or (
                self.cached and snapshot.cockpit.generated_at == previous
            ):
                return
        self.snapshot = snapshot
        self._refreshed_at = self._clock()
        self._snapshot_status(False)
        self.overall_badge.set_status(
            snapshot.cockpit.overall_color,
            f"可信沉默：{state_label(snapshot.cockpit.state)}",
        )
        self.guardian_badge.set_status(
            snapshot.health.color,
            f"Guardian {state_label(snapshot.health.state.value)}",
        )
        self.heartbeat_label.setText(
            "HEARTBEAT "
            + format_time(
                snapshot.health.last_heartbeat_at,
                snapshot.preferences.timezone,
                include_date=True,
            )
        )
        self.source_label.setText(f"SOURCE / {snapshot.health.source.upper()}")
        self.connection_label.setText(
            f"Guardian {snapshot.health.version} · PID {snapshot.health.pid or '—'}"
        )
        for page in (*self.pages, self.watchlist_page, self.review_page, self.event_page):
            page.set_snapshot(snapshot)
        self.statusBar().showMessage(
            f"已载入回执 {snapshot.cockpit.receipt_id} · "
            f"{format_time(snapshot.cockpit.generated_at, snapshot.preferences.timezone)}",
            5_000,
        )

    def _request_scan(self) -> None:
        self.client.request_scan()
        self.statusBar().showMessage("已请求 Guardian 运行一次扫描…")

    def _test_channel(self, channel: object) -> None:
        if isinstance(channel, ChannelKind):
            self.client.test_channel(channel)
            self.statusBar().showMessage(f"正在请求测试 {channel.value}…")

    def _save_preferences(self, preferences: object, revision: int) -> None:
        from .models import Preferences

        if isinstance(preferences, Preferences):
            self.client.update_preferences(preferences, revision=revision)
            self.statusBar().showMessage("正在由 Guardian 保存公开偏好…")

    def _set_busy(self, busy: bool) -> None:
        self._client_busy = busy
        self.refresh_button.setEnabled(not busy)
        self.scan_button.setEnabled(not busy)
        self.settings_page.set_busy(busy)
        if busy:
            self.connection_label.setText("Guardian 正在处理请求…")
        elif self._close_stop_accepted and not self._close_fresh_read_started:
            self._poll_close_confirmation()

    def _connection_changed(self, state: str) -> None:
        labels = {
            "fixture": "离线 fixture · 不访问网络",
            "connecting": "正在连接本地 Guardian…",
            "starting": "Guardian 未运行，正在启动并重连…",
            "connected": "Guardian 本地通道已连接",
            "disconnected": "Guardian 本地通道已断开",
            "error": "Guardian 本地通道异常",
        }
        self.connection_label.setText(labels.get(state, state))
        if state in {"disconnected", "error", "starting"}:
            self._snapshot_status(True)
        elif state == "connected" and self.cached:
            self.guardian_badge.set_status(StatusColor.GRAY, "已连接 · 待新快照")

    def _show_error(self, purpose: str, code: str) -> None:
        suffix = code.split(":", 1)[-1]
        message = SAFE_ERROR_MESSAGES.get(suffix, "Guardian 请求未完成")
        self.statusBar().showMessage(f"{message} · {purpose} · {suffix}", 10_000)
        if purpose in {"refresh", "transport", "startup"}:
            self._snapshot_status(True)

    def _show_action(self, receipt: object) -> None:
        if not isinstance(receipt, ActionReceipt):
            return
        state = "已接受" if receipt.accepted else "已拒绝"
        self.statusBar().showMessage(
            f"{state} · {receipt.message} · {receipt.request_id}", 8_000
        )
        if not receipt.action.startswith("research-"):
            QTimer.singleShot(250, self.client.refresh)

    def _show_configuration_saved(self, _payload: object) -> None:
        self.statusBar().showMessage("公开偏好已由 Guardian 保存", 6_000)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        compact_rail = event.size().width() < 1_120
        compact_overview = event.size().width() < 1_080
        self.sidebar.set_compact(compact_rail)
        self.overview_page.set_compact(compact_overview)
        self.guardian_badge.setVisible(not compact_rail)
        self.heartbeat_label.setVisible(event.size().width() >= 1_040)
        super().resizeEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized():
            self.statusBar().showMessage("Alpha Guard 继续由 Guardian 在后台值班")
        super().changeEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if not self._close_allowed:
            if self._close_wait is not None or self._close_dialog is not None:
                event.ignore()
                return
            if self.research_page.close_requires_confirmation or self._research_state in {"RUNNING", "STOPPING"}:
                event.ignore()
                self._show_research_close_dialog()
                return
            if self._research_state is None:
                event.ignore()
                if self._close_state_unverified:
                    self._show_unknown_research_close_dialog()
                    return
                self._close_wait = "inspect"
                self._close_timer.start(10_000)
                self.statusBar().showMessage("正在读取研究状态，确认是否仍在后台运行…")
                self.client.refresh_research()
                return
        self._close_timer.stop()
        self._close_poll.stop()
        self.research_page.deactivate()
        self.client.close()
        super().closeEvent(event)

    def _show_research_close_dialog(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("关闭窗口前确认研究跟踪")
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setText("研究仍在运行或正在启动。关闭窗口后，Guardian 会继续在后台处理。")
        dialog.setInformativeText("可以继续后台运行，或停止研究后再关闭；原有股票规则不受影响。")
        background = dialog.addButton("继续后台", QMessageBox.ButtonRole.AcceptRole)
        stop = dialog.addButton("停止研究后关闭", QMessageBox.ButtonRole.ActionRole)
        cancel = dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        self._close_dialog = dialog

        def finished(_result: int) -> None:
            clicked = dialog.clickedButton()
            self._close_dialog = None
            dialog.deleteLater()
            if clicked is background:
                self._close_allowed = True
                self.close()
            elif clicked is stop:
                self._close_wait = "launch" if self.research_page.launch_pending else "stop"
                self._close_stop_accepted = False
                self._close_fresh_read_started = False
                self._close_read_pending = False
                self._close_timer.start(30_000)
                self.research_page.setEnabled(False)
                self.statusBar().showMessage("正在停止研究；收到已停止状态后再关闭窗口…")
                if self._close_wait == "stop":
                    self.research_page.request_stop()

        dialog.finished.connect(finished)
        dialog.open()

    def _show_unknown_research_close_dialog(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("无法确认后台研究状态")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setText("目前无法确认研究状态。关闭窗口不会停止可能存在的后台研究。")
        dialog.setInformativeText("可以保持窗口打开以恢复连接，也可以只关闭这个窗口。")
        close = dialog.addButton("仍然关闭", QMessageBox.ButtonRole.AcceptRole)
        keep = dialog.addButton("保持打开", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(keep)
        self._close_dialog = dialog

        def finished(_result: int) -> None:
            self._close_dialog = None
            clicked = dialog.clickedButton()
            dialog.deleteLater()
            if clicked is close:
                self._close_allowed = True
                self.close()

        dialog.finished.connect(finished)
        dialog.open()

    def _research_state_received(self, value: object) -> None:
        runtime = value.get("runtime") if isinstance(value, dict) else None
        state = runtime.get("state") if isinstance(runtime, dict) else None
        if not isinstance(state, str) or state not in {"STOPPED", "RUNNING", "STOPPING"}:
            if self._close_wait is not None:
                self._abort_research_close("无法确认研究状态，窗口保持打开；请刷新状态后重试。")
            return
        self._research_state = state
        self._close_state_unverified = False
        if self._close_wait == "inspect":
            self._close_wait = None
            self._close_timer.stop()
            QTimer.singleShot(0, self.close)
        elif self._close_wait == "stop" and self._close_stop_accepted and self._close_read_pending:
            self._close_read_pending = False
            if state == "STOPPED":
                self._close_wait = None
                self._close_timer.stop()
                self._close_poll.stop()
                self._close_allowed = True
                QTimer.singleShot(0, self.close)

    def _research_close_action(self, receipt: object) -> None:
        if not isinstance(receipt, ActionReceipt):
            return
        if receipt.accepted and receipt.action in {"research-start", "research-once", "research-transcribe"} and "演示" not in receipt.message:
            self._research_state = "RUNNING"
        if self._close_wait == "launch" and receipt.action in {"research-start", "research-once", "research-transcribe"}:
            self._close_wait = "stop"
            self.research_page.request_stop()
            return
        if self._close_wait != "stop" or receipt.action != "research-stop":
            return
        if not receipt.accepted:
            self._abort_research_close("停止请求未被接受，窗口保持打开；请检查研究状态后重试。")
            return
        self._close_stop_accepted = True
        self._close_poll.start()
        self._poll_close_confirmation()

    def _poll_close_confirmation(self) -> None:
        if self._close_wait == "stop" and self._close_stop_accepted and not self._client_busy and not self._close_read_pending:
            self._close_fresh_read_started = True
            self._close_read_pending = True
            self.client.refresh_research()

    def _research_close_failed(self, purpose: str, _code: str) -> None:
        if self._close_wait is not None and purpose in {"research-get", "research-stop", "research-start", "research-once", "research-transcribe", "transport"}:
            self._abort_research_close("未能确认研究已停止，窗口保持打开；请检查 Guardian 连接后重试。")

    def _close_confirmation_timeout(self) -> None:
        self._abort_research_close("等待研究状态确认超时，窗口保持打开；请刷新状态后重试。")

    def _abort_research_close(self, message: str) -> None:
        self._research_state = None
        self._close_state_unverified = True
        self._close_wait = None
        self._close_stop_accepted = False
        self._close_fresh_read_started = False
        self._close_read_pending = False
        self._close_timer.stop()
        self._close_poll.stop()
        self.research_page.setEnabled(True)
        self.statusBar().showMessage(message)
