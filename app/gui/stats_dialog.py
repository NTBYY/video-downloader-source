# -*- coding: utf-8 -*-
"""stats_dialog.py —— 下载统计窗口（v2.0）。

顶部为汇总卡片（总下载数 / 总大小 / 成功率 / 今日下载），
下方为最近下载记录列表（支持搜索与状态筛选），
每条记录可打开所在文件夹或删除；右侧提供 GitHub 私有仓库同步。
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Optional

from PyQt5.QtCore import QUrl, Qt
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..stats import StatsManager
from ..utils import PLATFORM_NAMES, fmt_bytes
from .workers import StatsSyncWorker


class StatsDialog(QDialog):
    """下载历史与统计。"""

    def __init__(self, stats_manager: StatsManager, parent=None):
        super().__init__(parent)
        self.stats_manager = stats_manager
        self._records = []
        self._sync_worker: Optional[StatsSyncWorker] = None

        self.setWindowTitle('下载统计')
        self.resize(880, 620)
        self._build_ui()
        self._reload()

    # ---------- 界面 ----------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        cards = QGridLayout()
        cards.setHorizontalSpacing(16)
        self.total_label = QLabel('-')
        self.size_label = QLabel('-')
        self.rate_label = QLabel('-')
        self.today_label = QLabel('-')
        cards.addWidget(self._card('总下载数', self.total_label), 0, 0)
        cards.addWidget(self._card('总大小', self.size_label), 0, 1)
        cards.addWidget(self._card('成功率', self.rate_label), 0, 2)
        cards.addWidget(self._card('今日下载', self.today_label), 0, 3)
        root.addLayout(cards)

        filter_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText('搜索标题 / 平台 / 文件路径…')
        self.search_edit.textChanged.connect(self._populate)
        self.status_combo = QComboBox()
        self.status_combo.addItem('全部状态', 'all')
        self.status_combo.addItem('成功', 'success')
        self.status_combo.addItem('失败', 'failed')
        self.status_combo.currentIndexChanged.connect(self._populate)
        self.refresh_btn = QPushButton('刷新')
        self.refresh_btn.clicked.connect(self._reload)
        filter_row.addWidget(self.search_edit, 1)
        filter_row.addWidget(QLabel('状态：'))
        filter_row.addWidget(self.status_combo)
        filter_row.addWidget(self.refresh_btn)
        root.addLayout(filter_row)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ['时间', '标题', '平台', '格式', '大小', '状态', '文件路径'])
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            6, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemSelectionChanged.connect(self._refresh_buttons)
        root.addWidget(self.table, 1)

        row_actions = QHBoxLayout()
        self.open_btn = QPushButton('打开所在文件夹')
        self.open_btn.clicked.connect(self._on_open)
        self.delete_btn = QPushButton('删除记录')
        self.delete_btn.clicked.connect(self._on_delete)
        row_actions.addWidget(self.open_btn)
        row_actions.addWidget(self.delete_btn)
        row_actions.addStretch(1)
        root.addLayout(row_actions)

        sync_box = QVBoxLayout()
        sync_title = QHBoxLayout()
        sync_title.addWidget(QLabel('GitHub 私有仓库同步（多设备互通）'))
        sync_title.addStretch(1)
        self.sync_now_btn = QPushButton('立即同步')
        self.sync_now_btn.clicked.connect(self._on_sync_now)
        self.sync_setting_btn = QPushButton('同步设置…')
        self.sync_setting_btn.clicked.connect(self._on_sync_settings)
        sync_title.addWidget(self.sync_now_btn)
        sync_title.addWidget(self.sync_setting_btn)
        sync_box.addLayout(sync_title)
        self.sync_log = QPlainTextEdit()
        self.sync_log.setReadOnly(True)
        self.sync_log.setMaximumHeight(90)
        sync_box.addWidget(self.sync_log)
        root.addLayout(sync_box)

        self._refresh_buttons()

    @staticmethod
    def _card(title: str, value_label: QLabel) -> QWidget:
        wrap = QWidget()
        box = QVBoxLayout()
        title_label = QLabel(title)
        title_label.setStyleSheet('color: #666;')
        value_label.setStyleSheet('font-size: 20px; font-weight: bold;')
        box.addWidget(title_label)
        box.addWidget(value_label)
        wrap.setLayout(box)
        return wrap

    # ---------- 数据 ----------

    def _reload(self) -> None:
        self._records = self.stats_manager.list_records()
        summary = self.stats_manager.summary()
        self.total_label.setText(str(summary['total']))
        self.size_label.setText(fmt_bytes(summary['total_size']))
        rate = (summary['success'] / summary['total'] * 100.0
                if summary['total'] else 0.0)
        self.rate_label.setText(f'{rate:.0f}%')
        self.today_label.setText(str(summary['today']))
        self._populate()

    def _filtered_records(self):
        keyword = self.search_edit.text().strip().lower()
        status = self.status_combo.currentData()
        for record in self._records:
            if status != 'all' and record.get('status') != status:
                continue
            if not keyword:
                yield record
                continue
            haystack = ' '.join(str(record.get(k) or '') for k in (
                'title', 'platform', 'path', 'fmt_label', 'video_id')).lower()
            if keyword in haystack:
                yield record

    def _populate(self) -> None:
        self.table.setRowCount(0)
        for record in self._filtered_records():
            row = self.table.rowCount()
            self.table.insertRow(row)
            ts = record.get('ts') or 0
            time_text = (datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')
                         if ts else '-')
            self.table.setItem(row, 0, QTableWidgetItem(time_text))
            self.table.setItem(
                row, 1, QTableWidgetItem(record.get('title') or '-'))
            platform = record.get('platform') or ''
            self.table.setItem(
                row, 2,
                QTableWidgetItem(PLATFORM_NAMES.get(platform, platform or '-')))
            self.table.setItem(
                row, 3, QTableWidgetItem(record.get('fmt_label') or '-'))
            self.table.setItem(
                row, 4, QTableWidgetItem(fmt_bytes(record.get('size'))))
            status = record.get('status')
            status_item = QTableWidgetItem('成功' if status == 'success'
                                           else '失败')
            status_item.setForeground(
                Qt.green if status == 'success' else Qt.red)
            self.table.setItem(row, 5, status_item)
            self.table.setItem(
                row, 6, QTableWidgetItem(record.get('path') or '-'))
            self.table.item(row, 0).setData(Qt.UserRole, record.get('id'))

    # ---------- 行操作 ----------

    def _selected_record(self) -> Optional[dict]:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        record_id = self.table.item(rows[0].row(), 0).data(Qt.UserRole)
        return next((r for r in self._records if r.get('id') == record_id),
                    None)

    def _on_open(self) -> None:
        record = self._selected_record()
        if not record:
            return
        path = record.get('path') or ''
        target = os.path.dirname(path) if os.path.isfile(path) else path
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _on_delete(self) -> None:
        record = self._selected_record()
        if not record:
            return
        answer = QMessageBox.question(
            self, '删除记录',
            f'确定删除统计记录“{record.get("title")}”吗？'
            f'（不会删除下载的文件）')
        if answer != QMessageBox.Yes:
            return
        self.stats_manager.remove(record['id'])
        self._reload()

    # ---------- 同步 ----------

    def _on_sync_now(self) -> None:
        if self._sync_worker is not None:
            return
        config = self.stats_manager.load_config()
        if not config.get('enabled'):
            answer = QMessageBox.question(
                self, '同步未开启',
                '统计同步尚未开启，是否现在打开同步设置？')
            if answer == QMessageBox.Yes:
                self._on_sync_settings()
            return
        self.sync_log.appendPlainText('正在同步到 GitHub…')
        self.sync_now_btn.setEnabled(False)
        worker = StatsSyncWorker(self.stats_manager, self)
        worker.succeeded.connect(self._on_sync_succeeded)
        worker.failed.connect(self._on_sync_failed)
        worker.finished.connect(self._on_sync_finished)
        worker.finished.connect(worker.deleteLater)
        self._sync_worker = worker
        worker.start()

    def _on_sync_succeeded(self, message: str) -> None:
        self.sync_log.appendPlainText(f'✓ {message}')

    def _on_sync_failed(self, message: str) -> None:
        self.sync_log.appendPlainText(f'✗ {message}')

    def _on_sync_finished(self) -> None:
        self._sync_worker = None
        self.sync_now_btn.setEnabled(True)

    def _on_sync_settings(self) -> None:
        config = self.stats_manager.load_config()
        dialog = QDialog(self)
        dialog.setWindowTitle('统计同步设置')
        dialog.setMinimumWidth(480)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            '开启后，下载统计会自动保存到你的 GitHub 私有仓库，'
            '多台电脑互通（需联网并配置一次 Token）。'))

        enable = QCheckBox('启用自动同步')
        enable.setChecked(bool(config.get('enabled')))
        layout.addWidget(enable)

        layout.addWidget(QLabel('仓库名（私有仓库，如 NTBYY/video-downloader-stats）：'))
        repo_edit = QLineEdit(config.get('repo') or '')
        layout.addWidget(repo_edit)

        layout.addWidget(QLabel(
            'GitHub Token（只需仓库读写权限，保存在本机配置文件中）：'))
        token_edit = QLineEdit(config.get('token') or '')
        token_edit.setEchoMode(QLineEdit.Password)
        layout.addWidget(token_edit)

        hint = QLabel(
            'Token 获取：GitHub → Settings → Developer settings → '
            'Personal access tokens → Generate new token（勾选 repo 权限）')
        hint.setWordWrap(True)
        hint.setStyleSheet('color: #666;')
        layout.addWidget(hint)

        buttons = QHBoxLayout()
        save_btn = QPushButton('保存')
        cancel_btn = QPushButton('取消')
        buttons.addStretch(1)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(save_btn)
        layout.addLayout(buttons)

        def on_save():
            self.stats_manager.save_config(
                repo=repo_edit.text().strip(),
                token=token_edit.text().strip(),
                enabled=enable.isChecked())
            self.sync_log.appendPlainText(
                '同步设置已保存' if enable.isChecked()
                else '已关闭同步')
            dialog.accept()

        save_btn.clicked.connect(on_save)
        cancel_btn.clicked.connect(dialog.reject)
        dialog.exec_()

    def _refresh_buttons(self) -> None:
        has_selection = bool(self.table.selectionModel()
                             and self.table.selectionModel().selectedRows())
        self.open_btn.setEnabled(has_selection)
        self.delete_btn.setEnabled(has_selection)
