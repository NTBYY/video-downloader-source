# -*- coding: utf-8 -*-
"""batch_dialog.py —— 批量下载对话框（v2.0）。

播放列表/合集解析后进入本对话框：勾选条目 → 统一/逐条选择清晰度 →
按顺序依次下载。每个任务的状态实时写入持久化队列（queue.json），
软件重启后可继续未完成的任务。

线程模型：同一时间只启动一个 DownloadWorker（顺序执行），
暂停/继续/取消作用于当前任务；日志通过信号转发给主窗口。
"""

from __future__ import annotations

import os
import time
from typing import List, Optional

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QProgressBar, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)
from yt_dlp.utils import DownloadCancelled

from ..cookies_manager import CookiesManager
from ..downloader import Downloader, PlaylistEntry
from ..queue import DownloadQueue, QueueItem
from ..stats import StatsManager
from ..utils import detect_platform, ensure_dir, fmt_bytes, fmt_duration
from .workers import DownloadWorker

# 批量下载统一提供的清晰度预设（与单视频下载语义一致：自动合并为单文件 mp4）
PRESET_FORMATS = [
    ('最佳画质（自动合并）', 'bestvideo*+bestaudio/best', 'video'),
    ('1080p（自动合并）', 'bestvideo[height<=1080]+bestaudio/best[height<=1080]',
     'video'),
    ('720p（自动合并）', 'bestvideo[height<=720]+bestaudio/best[height<=720]',
     'video'),
    ('480p（自动合并）', 'bestvideo[height<=480]+bestaudio/best[height<=480]',
     'video'),
    ('仅音频 MP3', 'bestaudio/best', 'audio'),
]


class BatchDialog(QDialog):
    """批量下载窗口：勾选 → 排队 → 顺序下载，队列实时持久化。"""

    log = pyqtSignal(str)
    stats_updated = pyqtSignal()

    def __init__(self, queue: DownloadQueue, downloader: Downloader,
                 cookies_manager: CookiesManager, stats_manager: StatsManager,
                 out_dir: str = '', parent=None):
        super().__init__(parent)
        self.queue = queue
        self.downloader = downloader
        self.cookies_manager = cookies_manager
        self.stats_manager = stats_manager
        self.out_dir = out_dir
        self._worker: Optional[DownloadWorker] = None
        self._current_item: Optional[QueueItem] = None
        self._finished = 0
        self._closing = False

        self.setWindowTitle('批量下载（播放列表/合集）')
        self.resize(860, 560)
        self._build_ui()
        self._reload_table()

    # ---------- 界面 ----------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        self.summary_label = QLabel('队列：0 个任务，已完成 0/0')
        root.addWidget(self.summary_label)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ['下载', '标题', '时长', '清晰度', '状态'])
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        root.addWidget(self.table, 1)

        controls = QHBoxLayout()
        self.select_all_btn = QPushButton('全选')
        self.select_all_btn.clicked.connect(self._on_select_all)
        self.invert_btn = QPushButton('反选')
        self.invert_btn.clicked.connect(self._on_invert)
        self.clear_btn = QPushButton('删除已完成')
        self.clear_btn.clicked.connect(self._on_clear_finished)
        self.out_dir_btn = QPushButton('输出目录…')
        self.out_dir_btn.clicked.connect(self._on_choose_dir)
        controls.addWidget(self.select_all_btn)
        controls.addWidget(self.invert_btn)
        controls.addWidget(self.clear_btn)
        controls.addWidget(self.out_dir_btn)
        controls.addStretch(1)
        root.addLayout(controls)

        actions = QHBoxLayout()
        self.start_btn = QPushButton('开始下载所选')
        self.start_btn.clicked.connect(self._on_start)
        self.pause_btn = QPushButton('暂停')
        self.pause_btn.clicked.connect(self._on_toggle_pause)
        self.cancel_btn = QPushButton('取消当前')
        self.cancel_btn.clicked.connect(self._on_cancel_current)
        self.open_dir_btn = QPushButton('打开输出文件夹')
        self.open_dir_btn.clicked.connect(self._on_open_dir)
        self.close_btn = QPushButton('关闭')
        self.close_btn.clicked.connect(self.close)
        actions.addWidget(self.start_btn)
        actions.addWidget(self.pause_btn)
        actions.addWidget(self.cancel_btn)
        actions.addWidget(self.open_dir_btn)
        actions.addStretch(1)
        actions.addWidget(self.close_btn)
        root.addLayout(actions)
        self._refresh_buttons()

    # ---------- 数据装载 ----------

    def add_entries(self, entries: List[PlaylistEntry],
                    out_dir: str, cookie: str = '') -> None:
        """把新解析的播放列表条目加入队列并显示。"""
        target = out_dir or self.out_dir
        for entry in entries:
            item = self.queue.add(
                url=entry.url,
                video_id=entry.id,
                title=entry.title,
                fmt_label=PRESET_FORMATS[0][0],
                fmt=PRESET_FORMATS[0][1],
                duration=entry.duration,
                out_dir=target,
                cookie=cookie,
            )
            self.log.emit(f'已加入队列：{entry.title}')
        self._reload_table()

    def _reload_table(self) -> None:
        self.table.setRowCount(0)
        items = self.queue.items()
        for item in items:
            self._insert_row(item)
        succeeded = sum(1 for i in items if i.status == 'succeeded')
        self._finished = succeeded
        self._update_summary()
        self._refresh_buttons()

    def _insert_row(self, item: QueueItem) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)

        check = QTableWidgetItem()
        check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
        check.setCheckState(
            Qt.Checked if item.status in ('pending', 'failed') else Qt.Unchecked)
        self.table.setItem(row, 0, check)

        self.table.setItem(row, 1, QTableWidgetItem(item.title))
        self.table.setItem(
            row, 2,
            QTableWidgetItem(fmt_duration(item.duration)
                             if item.duration else '-'))

        combo = QComboBox()
        for label, _fmt, _kind in PRESET_FORMATS:
            combo.addItem(label)
        index = next((i for i, (label, fmt, _k) in enumerate(PRESET_FORMATS)
                      if fmt == item.fmt), 0)
        combo.setCurrentIndex(index)
        combo.setEnabled(item.status in ('pending', 'failed'))
        self.table.setCellWidget(row, 3, combo)

        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setTextVisible(True)
        if item.status == 'succeeded':
            bar.setValue(100)
            bar.setFormat('已完成')
        elif item.status == 'downloading':
            bar.setFormat('下载中…')
        elif item.status == 'failed':
            bar.setFormat('失败')
            bar.setToolTip(item.error)
        else:
            bar.setFormat('待下载')
        self.table.setCellWidget(row, 4, bar)

    # ---------- 下载控制 ----------

    def _selected_items(self) -> List[QueueItem]:
        """返回勾选且未完成的任务。"""
        selected = []
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            if check is None or check.checkState() != Qt.Checked:
                continue
            item = self.queue.items()[row]
            if item.status in ('pending', 'failed'):
                selected.append(item)
        return selected

    def _row_of_item(self, item_id: str) -> Optional[int]:
        for row, item in enumerate(self.queue.items()):
            if item.id == item_id:
                return row
        return None

    def _update_item(self, item_id: str, status: str, error: str = '',
                     size: int = 0) -> None:
        self.queue.update(item_id, status=status, error=error, size=size)
        row = self._row_of_item(item_id)
        if row is not None:
            bar = self.table.cellWidget(row, 4)
            combo = self.table.cellWidget(row, 3)
            if isinstance(bar, QProgressBar):
                if status == 'succeeded':
                    bar.setValue(100)
                    bar.setFormat('已完成')
                elif status == 'downloading':
                    bar.setFormat('下载中…')
                elif status == 'failed':
                    bar.setValue(0)
                    bar.setFormat('失败')
                    bar.setToolTip(error)
                elif status == 'pending':
                    bar.setValue(0)
                    bar.setFormat('待下载')
            if isinstance(combo, QComboBox):
                combo.setEnabled(status in ('pending', 'failed'))

    def _on_start(self) -> None:
        if self._worker is not None:
            return
        selected = self._selected_items()
        if not selected:
            QMessageBox.information(
                self, '提示', '请先勾选要下载的条目（失败的条目重新勾选可重试）')
            return
        for item in selected:
            self._update_item(item.id, 'pending', error='')
        self._start_next()

    def _start_next(self) -> None:
        if self._worker is not None:
            return
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            if check is None or check.checkState() != Qt.Checked:
                continue
            item = self.queue.items()[row]
            if item.status != 'pending':
                continue
            self._start_item(item)
            return
        # 没有更多任务：当前无进行中的下载时视为整批结束
        self._refresh_buttons()

    def _start_item(self, item: QueueItem) -> None:
        combo = self.table.cellWidget(self._row_of_item(item.id), 3)
        fmt_label = PRESET_FORMATS[0][0]
        fmt = item.fmt
        kind = 'video'
        if isinstance(combo, QComboBox):
            fmt_label, fmt, kind = PRESET_FORMATS[combo.currentIndex()]
        self.queue.update(
            item.id, status='downloading',
            fmt_label=fmt_label, fmt=fmt, kind=kind, error='')
        self._update_item(item.id, 'downloading')
        self._current_item = item
        self.log.emit(f'开始下载：{item.title}（{fmt_label}）')

        cookie_opts = self.queue.cookie_opts(item)
        if item.cookie.startswith('file:'):
            profile = self.cookies_manager.get(
                item.cookie.split(':', 1)[1])
            if profile:
                cookie_opts.update(profile.ydl_opts())

        out_dir = item.out_dir or self.out_dir
        try:
            ensure_dir(out_dir)
        except OSError as exc:
            self._update_item(item.id, 'failed', error=str(exc))
            self._record_stats(item, status='failed', error=str(exc))
            self._start_next()
            return

        worker = DownloadWorker(
            self.downloader, item.url, self._fmt_option(fmt, kind),
            out_dir, item.video_id, cookie_opts, self,
            title=item.title,
        )
        worker.progress.connect(
            lambda percent, text, iid=item.id: self._on_progress(iid, percent))
        worker.log.connect(self.log.emit)
        worker.succeeded.connect(
            lambda path, iid=item.id: self._on_item_succeeded(iid, path))
        worker.cancelled.connect(lambda iid=item.id: self._on_item_cancelled(iid))
        worker.failed.connect(
            lambda msg, iid=item.id: self._on_item_failed(iid, msg))
        self._worker = worker
        self._refresh_buttons()
        worker.start()

    @staticmethod
    def _fmt_option(fmt: str, kind: str):
        from ..downloader import FormatOption
        return FormatOption(label=fmt, fmt=fmt, kind=kind)

    def _on_progress(self, item_id: str, percent: float) -> None:
        row = self._row_of_item(item_id)
        if row is None:
            return
        bar = self.table.cellWidget(row, 4)
        if isinstance(bar, QProgressBar):
            if percent < 0:
                bar.setFormat('下载中…')
            else:
                bar.setValue(int(percent))
                bar.setFormat(f'%p%')

    def _on_item_succeeded(self, item_id: str, path: str) -> None:
        item = self.queue.get(item_id)
        size = 0
        if item:
            size = os.path.getsize(path) if os.path.isfile(path) else 0
            self._update_item(item_id, 'succeeded', size=size)
            self._record_stats(item, status='success', path=path, size=size)
            self.log.emit(f'下载完成：{item.title} → {path}')
            self._finished += 1
        self._finish_current()
        self._start_next()

    def _on_item_failed(self, item_id: str, message: str) -> None:
        item = self.queue.get(item_id)
        if item:
            self._update_item(item_id, 'failed', error=message)
            self._record_stats(item, status='failed', error=message)
            self.log.emit(f'下载失败：{item.title}（{message}）')
        self._finish_current()
        self._start_next()

    def _on_item_cancelled(self, item_id: str) -> None:
        item = self.queue.get(item_id)
        if item:
            self._update_item(item_id, 'pending', error='')
            self.log.emit(f'已取消：{item.title}（可重新勾选后继续）')
        self._finish_current()
        if not self._closing:
            self._start_next()

    def _finish_current(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
        self._worker = None
        self._current_item = None
        self.downloader.resume()
        self.pause_btn.setText('暂停')
        self._update_summary()
        self._refresh_buttons()

    def _record_stats(self, item: QueueItem, *, status: str,
                      path: str = '', size: int = 0,
                      error: str = '') -> None:
        try:
            self.stats_manager.add(
                title=item.title,
                platform=detect_platform(item.url),
                video_id=item.video_id,
                url=item.url,
                fmt_label=item.fmt_label,
                status=status,
                path=path,
                size=size,
                error=error,
                duration=item.duration,
            )
            self.stats_updated.emit()
        except Exception:                     # noqa: BLE001 —— 统计失败不影响下载
            pass

    # ---------- 按钮 ----------

    def _on_select_all(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.queue.items()[row]
            if item.status in ('pending', 'failed'):
                check = self.table.item(row, 0)
                if check is not None:
                    check.setCheckState(Qt.Checked)

    def _on_invert(self) -> None:
        for row in range(self.table.rowCount()):
            item = self.queue.items()[row]
            if item.status not in ('pending', 'failed'):
                continue
            check = self.table.item(row, 0)
            if check is not None:
                check.setCheckState(
                    Qt.Unchecked if check.checkState() == Qt.Checked
                    else Qt.Checked)

    def _on_clear_finished(self) -> None:
        removed = self.queue.clear_finished()
        if removed:
            self.log.emit(f'已清理 {removed} 条已完成记录')
        self._reload_table()

    def _on_choose_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, '选择输出目录', self.out_dir)
        if directory:
            self.out_dir = os.path.abspath(directory)

    def _on_open_dir(self) -> None:
        from PyQt5.QtCore import QUrl
        from PyQt5.QtGui import QDesktopServices
        target = self.out_dir
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _on_toggle_pause(self) -> None:
        if self._worker is None:
            return
        if self.downloader.is_paused():
            self.downloader.resume()
            self.pause_btn.setText('暂停')
            self.log.emit('已继续下载')
        else:
            self.downloader.pause()
            self.pause_btn.setText('继续')
            self.log.emit('已暂停当前任务')

    def _on_cancel_current(self) -> None:
        if self._worker is None:
            return
        self.downloader.cancel()
        self.cancel_btn.setEnabled(False)

    def _update_summary(self) -> None:
        items = self.queue.items()
        total = len(items)
        self.summary_label.setText(
            f'队列：{total} 个任务，已完成 {self._finished}/{total}'
            f'　（失败任务重新勾选可重试）')

    def _refresh_buttons(self) -> None:
        running = self._worker is not None
        self.start_btn.setEnabled(not running)
        self.pause_btn.setEnabled(running)
        self.cancel_btn.setEnabled(running)
        self.select_all_btn.setEnabled(not running)
        self.invert_btn.setEnabled(not running)
        self.clear_btn.setEnabled(not running)

    def closeEvent(self, event) -> None:
        if self._worker is not None:
            answer = QMessageBox.question(
                self, '退出', '仍有任务在下载，关闭将取消当前任务'
                             '（队列会保留，重启后可继续）。确定关闭吗？')
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self._closing = True
            self.downloader.cancel()
        event.accept()
