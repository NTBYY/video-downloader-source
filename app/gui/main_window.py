# -*- coding: utf-8 -*-
"""
main_window.py —— 主窗口：控件布局、信号槽与线程调度。

布局结构（自上而下）：
┌───────────────────────────────────────────────────────┐
│ [URL 输入框...............................] [解析]    │
│ 下载目录：[只读路径.................] [选择…]        │
│ Cookies：[导入 Cookies…] [配置下拉▼] [移除]         │
│ ┌──────────┐ 标题（大字，自动换行）                  │
│ │ 缩略图    │ 作者 / 时长 / 平台                      │
│ └──────────┘                                          │
│ 格式/清晰度：[下拉▼] [开始下载] [暂停] [取消] [打开] │
│ [██████████████░░░░] 进度条                           │
│ 状态：速度 / 剩余时间                                  │
│ 日志（只读多行文本框）                                 │
└───────────────────────────────────────────────────────┘

线程通信：所有耗时任务放在 QThread 中执行，结果/进度通过 Qt 信号
（跨线程自动排队）回到 GUI 线程更新控件，界面不会卡顿。
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import datetime
from typing import Optional

from PyQt5.QtCore import Qt, QUrl
from PyQt5.QtGui import QDesktopServices, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QGroupBox,
    QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from ..cookies_manager import (
    CookiesManager, browser_label, get_supported_browsers, looks_like_cookies,
)
from ..browser_login import kill_stale_browser_processes
from ..downloader import Downloader, ParsedVideo, PlaylistData
from ..queue import DownloadQueue
from ..stats import StatsManager
from ..utils import (
    PLATFORM_NAMES, app_data_dir, default_download_dir, ensure_dir,
    extract_url, fmt_bytes, fmt_duration,
)
from .batch_dialog import BatchDialog
from .stats_dialog import StatsDialog
from .workers import (
    BrowserLoginWorker, CookiesImportWorker, DownloadWorker,
    FileProbeWorker, ParseWorker, SiteListWorker, StatsSyncWorker,
)


# cookies 状态胶囊配色（v2.0：绿=可用 / 黄=临近过期 / 红=失效）
_COOKIE_STYLES = {
    'ok': ('background:#e8f5e9;color:#2e7d32;'
           'border:1px solid #a5d6a7;border-radius:9px;padding:2px 10px;'),
    'warn': ('background:#fff8e1;color:#f57f17;'
             'border:1px solid #ffe082;border-radius:9px;padding:2px 10px;'),
    'expired': ('background:#ffebee;color:#c62828;'
                'border:1px solid #ef9a9a;border-radius:9px;padding:2px 10px;'),
    'invalid': ('background:#eceff1;color:#607d8b;'
                'border:1px solid #cfd8dc;border-radius:9px;padding:2px 10px;'),
    'browser': ('background:#e3f2fd;color:#1565c0;'
                'border:1px solid #90caf9;border-radius:9px;padding:2px 10px;'),
    'none': ('background:#f5f5f5;color:#9e9e9e;'
             'border:1px solid #e0e0e0;border-radius:9px;padding:2px 10px;'),
}


class SupportedSitesDialog(QDialog):
    """“支持的网站”对话框：后台扫描 yt-dlp 提取器，支持名称过滤。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('支持的网站列表')
        self.resize(520, 640)
        self._sites: list = []

        root = QVBoxLayout(self)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText('输入站点名称过滤（如 youtube / bilibili / instagram）…')
        self.filter_edit.textChanged.connect(self._populate)
        self.count_label = QLabel('正在加载支持的网站列表…')
        self.list_widget = QListWidget()
        root.addWidget(self.filter_edit)
        root.addWidget(self.count_label)
        root.addWidget(self.list_widget, 1)

        self._worker = SiteListWorker(self)
        self._worker.succeeded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _on_loaded(self, sites: list) -> None:
        self._sites = sites
        self.count_label.setText(f'共 {len(sites)} 个站点/频道（基于 yt-dlp，随版本更新）')
        self._populate('')

    def _on_failed(self, message: str) -> None:
        self.count_label.setText(f'加载失败：{message}')

    def _populate(self, text: str) -> None:
        self.list_widget.clear()
        keyword = text.strip().lower()
        for name in self._sites:
            if not keyword or keyword in name.lower():
                self.list_widget.addItem(name)


class MainWindow(QMainWindow):
    """速影 SwiftClip —— 视频下载器主窗口（v2.0）。"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle('速影 SwiftClip v2.1.2 —— 视频下载器（基于 yt-dlp）')
        self.resize(920, 720)

        self.downloader = Downloader()
        self.cookies_manager = CookiesManager(
            os.path.join(app_data_dir(), 'cookies'))
        self.stats_manager = StatsManager()
        self.queue = DownloadQueue()

        self._workers = []                    # 持有 QThread 引用，防止被回收
        self.current_video: Optional[ParsedVideo] = None
        self.last_output_dir: Optional[str] = None
        self._busy = False                    # 解析/导入等短任务进行中
        self._downloading = False             # 下载进行中
        self._login_session = None            # 内置浏览器登录会话
        self._login_worker = None             # 登录工作线程

        self._build_ui()
        self._build_menus()
        self._reload_cookie_profiles()
        self._refresh_buttons()

        self._refresh_stats_bar()
        self._check_resume_queue()
        self._startup_stats_sync()

        if not self.downloader.ffmpeg_dir:
            self.statusBar().showMessage(
                '警告：未找到内置 ffmpeg，多轨合并可能失败'
                '（请使用打包版，或将 ffmpeg.exe/ffprobe.exe 放入 ffmpeg/bin）')
        else:
            self.statusBar().showMessage('就绪（已内置 ffmpeg，可自动合并音视频）')

    def _build_menus(self) -> None:
        """菜单栏：统计 / 队列 / 帮助。"""
        stats_menu = self.menuBar().addMenu('统计')
        stats_action = stats_menu.addAction('下载统计…')
        stats_action.triggered.connect(self._on_show_stats)
        queue_action = stats_menu.addAction('下载队列…')
        queue_action.triggered.connect(self._on_show_queue)

        help_menu = self.menuBar().addMenu('帮助')
        sites_action = help_menu.addAction('支持的网站列表…')
        sites_action.triggered.connect(self._on_show_sites)
        cookies_help_action = help_menu.addAction('获取 Cookies 教程…')
        cookies_help_action.triggered.connect(self._show_cookies_help)
        clear_login_action = help_menu.addAction('清除内置浏览器登录…')
        clear_login_action.triggered.connect(self._on_clear_browser_login)

    def _on_show_sites(self) -> None:
        """打开“支持的网站列表”对话框。"""
        SupportedSitesDialog(self).exec_()

    # ---------- 界面构建 ----------

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(8)

        # 1. URL 输入 + 解析
        url_row = QHBoxLayout()
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText(
            '粘贴视频链接或分享口令（支持 YouTube / 抖音 / B站 / '
            'Instagram / X / Weverse 等 1000+ 网站）')
        self.url_input.returnPressed.connect(self._on_parse)
        self.parse_btn = QPushButton('解析')
        self.parse_btn.clicked.connect(self._on_parse)
        url_row.addWidget(self.url_input, 1)
        url_row.addWidget(self.parse_btn)
        root.addLayout(url_row)

        # 2. 下载路径
        path_row = QHBoxLayout()
        path_row.addWidget(QLabel('下载目录：'))
        self.dir_edit = QLineEdit(default_download_dir())
        self.dir_edit.setReadOnly(True)
        self.dir_btn = QPushButton('选择…')
        self.dir_btn.clicked.connect(self._on_choose_dir)
        path_row.addWidget(self.dir_edit, 1)
        path_row.addWidget(self.dir_btn)
        root.addLayout(path_row)

        # 3. Cookies（浏览器自动读取为默认方式；文件导入为高级选项）
        cookie_row = QHBoxLayout()
        cookie_row.addWidget(QLabel('Cookies：'))
        self.browser_combo = QComboBox()
        self.browser_combo.setToolTip(
            '选择浏览器后，软件自动读取其登录态用于解析和下载，'
            '无需手动导出 cookies 文件（需先在该浏览器登录目标网站）')
        self.browser_combo.addItem('不使用浏览器（公开视频无需登录）', None)
        for name in get_supported_browsers():
            self.browser_combo.addItem(f'{browser_label(name)}（自动读取）', name)
        self.browser_combo.currentIndexChanged.connect(self._on_cookie_changed)
        self.browser_login_btn = QPushButton('浏览器登录…')
        self.browser_login_btn.setToolTip(
            '一键内置登录：打开软件专属的浏览器窗口，登录后自动导入 cookies。'
            '绕开 Chrome/Edge 加密保护，无需手动导出粘贴')
        self.browser_login_btn.clicked.connect(self._on_browser_login)
        self.cookie_paste_btn = QPushButton('粘贴导入…')
        self.cookie_paste_btn.setToolTip(
            '把复制的 cookies 内容直接粘贴到这里，软件自动保存到内置目录，'
            '无需创建任何文件')
        self.cookie_paste_btn.clicked.connect(self._on_paste_cookies)
        self.cookie_btn = QPushButton('导入文件…')
        self.cookie_btn.setToolTip('高级选项：导入 cookies.txt 或 JSON 文件')
        self.cookie_btn.clicked.connect(self._on_import_cookies)
        self.cookie_combo = QComboBox()
        self.cookie_combo.setToolTip('已导入的 cookies 文件配置')
        self.cookie_combo.currentIndexChanged.connect(self._on_cookie_changed)
        self.cookie_remove_btn = QPushButton('移除')
        self.cookie_remove_btn.clicked.connect(self._on_remove_cookie)
        cookie_row.addWidget(self.browser_combo, 1)
        cookie_row.addWidget(self.browser_login_btn)
        cookie_row.addWidget(self.cookie_paste_btn)
        cookie_row.addWidget(self.cookie_btn)
        cookie_row.addWidget(self.cookie_combo, 1)
        cookie_row.addWidget(self.cookie_remove_btn)
        # v2.0：cookies 状态胶囊（绿=可用 / 黄=临近过期 / 红=失效）
        self.cookie_status_label = QLabel('未使用')
        self.cookie_status_label.setStyleSheet(_COOKIE_STYLES['none'])
        cookie_row.addWidget(self.cookie_status_label)
        root.addLayout(cookie_row)

        # 4. 视频信息区（缩略图 + 文字）
        info_group = QGroupBox('视频信息')
        info_layout = QHBoxLayout(info_group)
        self.thumb_label = QLabel('暂无缩略图')
        self.thumb_label.setFixedSize(320, 180)
        self.thumb_label.setFrameShape(QFrame.StyledPanel)
        self.thumb_label.setAlignment(Qt.AlignCenter)
        info_text = QVBoxLayout()
        self.title_label = QLabel('尚未解析视频')
        self.title_label.setWordWrap(True)
        font = self.title_label.font()
        font.setPointSize(11)
        font.setBold(True)
        self.title_label.setFont(font)
        self.meta_label = QLabel('作者：-　时长：-　平台：-')
        self.meta_label.setWordWrap(True)
        info_text.addWidget(self.title_label)
        info_text.addWidget(self.meta_label)
        info_text.addStretch(1)
        info_layout.addWidget(self.thumb_label)
        info_layout.addLayout(info_text, 1)
        root.addWidget(info_group)

        # 5. 格式选择 + 操作按钮
        action_row = QHBoxLayout()
        action_row.addWidget(QLabel('格式/清晰度：'))
        self.format_combo = QComboBox()
        self.format_combo.setMinimumWidth(320)
        self.format_detail_btn = QPushButton('格式详情')
        self.format_detail_btn.setToolTip(
            '查看当前所选格式的分辨率 / 帧率 / 编码 / 预计大小（v2.0）')
        self.format_detail_btn.clicked.connect(self._on_format_detail)
        self.start_btn = QPushButton('开始下载')
        self.start_btn.clicked.connect(self._on_start)
        self.pause_btn = QPushButton('暂停')
        self.pause_btn.clicked.connect(self._on_toggle_pause)
        self.cancel_btn = QPushButton('取消')
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.open_dir_btn = QPushButton('打开所在文件夹')
        self.open_dir_btn.clicked.connect(self._on_open_dir)
        action_row.addWidget(self.format_combo, 1)
        action_row.addWidget(self.format_detail_btn)
        action_row.addWidget(self.start_btn)
        action_row.addWidget(self.pause_btn)
        action_row.addWidget(self.cancel_btn)
        action_row.addWidget(self.open_dir_btn)
        root.addLayout(action_row)

        # 6. 进度条 + 状态文字
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label = QLabel('等待任务…')
        root.addWidget(self.progress_bar)
        root.addWidget(self.status_label)

        # 7. 日志区
        log_group = QGroupBox('下载日志')
        log_layout = QVBoxLayout(log_group)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        log_layout.addWidget(self.log_view)
        root.addWidget(log_group, 1)

        self._append_log('程序就绪。粘贴链接 → 解析 → 选择格式 → 开始下载。')

    # ---------- 解析 ----------

    def _on_parse(self) -> None:
        text = self.url_input.text().strip()
        if not text:
            QMessageBox.warning(self, '提示', '请先粘贴视频链接')
            return
        # 小优化：粘贴链接时自动启用覆盖该域名的已导入 cookies
        self._auto_match_cookie(text)
        self._set_busy(True)
        self._append_log('开始解析…')
        worker = ParseWorker(
            self.downloader, text, self._current_cookie_opts(), self)
        worker.succeeded.connect(self._on_parse_succeeded)
        worker.playlist_succeeded.connect(self._on_parse_playlist)
        worker.failed.connect(self._on_parse_failed)
        worker.log.connect(self._append_log)
        self._track_worker(worker)

    def _on_parse_succeeded(self, video: ParsedVideo) -> None:
        self.current_video = video
        self.title_label.setText(video.title)
        platform_name = PLATFORM_NAMES.get(video.platform, video.platform)
        self.meta_label.setText(
            f'作者：{video.uploader}　时长：{fmt_duration(video.duration)}'
            f'　平台：{platform_name}')
        pixmap = QPixmap()
        if video.thumbnail_data and pixmap.loadFromData(video.thumbnail_data):
            self.thumb_label.setPixmap(pixmap.scaled(
                self.thumb_label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            self.thumb_label.setText('无缩略图')
        self.format_combo.clear()
        for option in video.format_options:
            self.format_combo.addItem(option.label, option)
        self.progress_bar.setValue(0)
        self.status_label.setText(
            f'解析完成（{len(video.format_options)} 个可选格式），'
            '选择后点击“开始下载”')
        self._append_log(f'解析成功：{video.title}')
        self._refresh_buttons()

    def _on_parse_playlist(self, playlist: PlaylistData) -> None:
        """解析结果是播放列表/合集 → 打开批量下载窗口。"""
        self.current_video = None
        self.title_label.setText(playlist.title)
        self.meta_label.setText(
            f'播放列表/合集：共 {len(playlist.entries)} 个条目'
            f'　（可在批量窗口勾选后依次下载）')
        self.thumb_label.setText('批量模式')
        self.format_combo.clear()
        self.progress_bar.setValue(0)
        self.status_label.setText(
            f'解析完成：{playlist.title}（{len(playlist.entries)} 个条目），'
            '请勾选后开始下载')
        self._append_log(
            f'解析到播放列表：{playlist.title}'
            f'（{len(playlist.entries)} 个条目）')
        self._refresh_buttons()
        dialog = BatchDialog(
            self.queue, self.downloader, self.cookies_manager,
            self.stats_manager,
            out_dir=self.dir_edit.text().strip() or default_download_dir(),
            parent=self)
        dialog.log.connect(self._append_log)
        dialog.stats_updated.connect(self._refresh_stats_bar)
        dialog.stats_updated.connect(self._sync_stats_async)
        dialog.add_entries(
            playlist.entries,
            out_dir=self.dir_edit.text().strip() or default_download_dir(),
            cookie=self._current_cookie_snapshot())
        dialog.exec_()

    def _on_parse_failed(self, message: str) -> None:
        self._append_log(f'解析失败：{message}')
        self.status_label.setText('解析失败')
        self._show_failure_dialog('解析失败', message)
        self._refresh_buttons()

    def _on_format_detail(self) -> None:
        """显示当前所选格式的技术详情（分辨率/帧率/编码/大小）。"""
        option = self.format_combo.currentData()
        if option is None:
            QMessageBox.information(self, '格式详情', '请先解析视频')
            return
        detail = getattr(option, 'detail', '') or '暂无详细信息'
        QMessageBox.information(
            self, '格式详情',
            f'格式：{option.label}\n\n技术参数：\n{detail}')

    # ---------- 下载 ----------

    def _on_start(self) -> None:
        if not self.current_video:
            QMessageBox.warning(self, '提示', '请先解析一个视频')
            return
        format_option = self.format_combo.currentData()
        if format_option is None:
            QMessageBox.warning(self, '提示', '请先选择一个格式')
            return
        out_dir = self.dir_edit.text().strip() or default_download_dir()
        try:
            ensure_dir(out_dir)            # 下载前检查/创建目录
        except OSError as exc:
            QMessageBox.warning(self, '无法创建目录', str(exc))
            return
        self._set_downloading(True)
        self._append_log(f'开始下载：{self.current_video.title}')
        self._append_log(
            f'输出目录：{out_dir}　格式：{format_option.label}')
        worker = DownloadWorker(
            self.downloader,
            self.current_video.webpage_url,
            format_option,
            out_dir,
            self.current_video.id,
            self._current_cookie_opts(),
            self,
            playlist_index=self.current_video.playlist_index,
            images=self.current_video.images,
            title=self.current_video.title,
        )
        worker.progress.connect(self._on_progress)
        worker.log.connect(self._append_log)
        worker.succeeded.connect(self._on_download_succeeded)
        worker.cancelled.connect(self._on_download_cancelled)
        worker.failed.connect(self._on_download_failed)
        self._track_worker(worker)

    def _on_progress(self, percent: float, text: str) -> None:
        if percent < 0:
            self.progress_bar.setRange(0, 0)        # 总量未知 → 滚动进度
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(int(percent))
        self.status_label.setText(text)

    def _on_download_succeeded(self, path: str) -> None:
        self._set_downloading(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.status_label.setText('下载完成')
        self.last_output_dir = (
            os.path.dirname(path) if os.path.isfile(path) else path)
        self._append_log(f'下载完成：{path}')
        size = os.path.getsize(path) if os.path.isfile(path) else 0
        self._record_download_stats(status='success', path=path, size=size)
        # v2.0：后台用内置 ffprobe 读取成品文件信息，再弹完成对话框
        probe_worker = FileProbeWorker(self.downloader, path, self)
        probe_worker.succeeded.connect(self._on_file_probed)
        self._track_worker(probe_worker)
        self._refresh_buttons()

    def _on_file_probed(self, info: dict) -> None:
        """探测完成后展示成品文件属性。"""
        path = info.get('path') or ''
        lines = [f'文件已保存到：\n{path}', '']
        if info.get('exists'):
            lines.append(f'大小：{fmt_bytes(info.get("size"))}')
            if info.get('container'):
                lines.append(f'容器：{info["container"]}')
            if info.get('duration'):
                lines.append(f'时长：{fmt_duration(info["duration"])}')
            width, height = info.get('width'), info.get('height')
            if width and height:
                lines.append(f'分辨率：{width}×{height}')
            if info.get('fps'):
                lines.append(f'帧率：{info["fps"]}fps')
            if info.get('vcodec'):
                lines.append(f'视频编码：{info["vcodec"]}')
            if info.get('acodec'):
                lines.append(f'音频编码：{info["acodec"]}')
        else:
            lines.append('（无法读取文件信息）')
        self._append_log('成品文件信息：'
                         + ' / '.join(lines[2:]) if len(lines) > 2 else '')
        QMessageBox.information(self, '下载完成', '\n'.join(lines))

    def _on_download_cancelled(self) -> None:
        self._set_downloading(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setText('已取消')
        self._append_log('下载已取消，临时文件已清理。')

    def _on_download_failed(self, message: str) -> None:
        self._set_downloading(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setText('下载失败')
        self._append_log(f'下载失败：{message}')
        self._record_download_stats(status='failed', error=message)
        self._show_failure_dialog('下载失败', message)

    def _record_download_stats(self, *, status: str, path: str = '',
                               size: int = 0, error: str = '') -> None:
        """把本次单视频下载写入统计（失败不影响主流程）。"""
        try:
            video = self.current_video
            if video is None:
                return
            self.stats_manager.add(
                title=video.title,
                platform=video.platform,
                video_id=video.id,
                url=video.webpage_url,
                fmt_label=(self.format_combo.currentData().label
                           if self.format_combo.currentData() else ''),
                status=status,
                path=path,
                size=size,
                error=error,
                duration=video.duration,
            )
            self._refresh_stats_bar()
            self._sync_stats_async()
        except Exception:                     # noqa: BLE001 —— 统计失败不影响下载
            pass

    def _show_failure_dialog(self, title: str, message: str) -> None:
        """失败弹窗：除确认外提供“获取 Cookies 教程”入口。"""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.setStandardButtons(QMessageBox.Ok)
        help_btn = box.addButton('获取 Cookies 教程', QMessageBox.ActionRole)
        box.exec_()
        if box.clickedButton() is help_btn:
            self._show_cookies_help()

    def _show_cookies_help(self) -> None:
        """显示获取 cookies 的分步教程（浏览器导出 → 粘贴导入）。"""
        box = QMessageBox(self)
        box.setWindowTitle('获取 Cookies 教程')
        box.setIcon(QMessageBox.Information)
        box.setText(
            '① 内置浏览器登录（最推荐，一键获取）\n'
            '　 点“浏览器登录…”→ 在打开的独立窗口里登录目标网站\n'
            '　 → 登录完点“完成并导入”→ cookies 自动保存\n'
            '　 （登录一次长期有效，过期后再来一次即可）\n\n'
            '① 浏览器自动读取（最简单）\n'
            '　 - 推荐 Firefox：登录目标网站后，'
            '在 Cookies 下拉框选择 Firefox\n'
            '　 - Chrome/Edge：先完全关闭浏览器，再选择对应浏览器\n\n'
            '② 粘贴导入（最可靠，适合 YouTube 风控）\n'
            '　 1. 用 Chrome/Edge 打开 YouTube 并登录\n'
            '　 2. 安装扩展 “Get cookies.txt LOCALLY”\n'
            '　 3. 在 YouTube 页面点扩展图标 → Copy cookies\n'
            '　 4. 回到软件点“粘贴导入…”→ 粘贴 → 确定\n\n'
            '③ 导入文件\n'
            '　 扩展导出 cookies.txt 后，点“导入文件…”选择该文件即可')
        box.setStandardButtons(QMessageBox.Ok)
        open_btn = box.addButton('打开扩展下载页', QMessageBox.ActionRole)
        box.exec_()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl(
                'https://chromewebstore.google.com/search/'
                'get%20cookies.txt%20locally'))

    # ---------- 暂停 / 取消 ----------

    def _on_toggle_pause(self) -> None:
        if not self._downloading:
            return
        if self.downloader.is_paused():
            self.downloader.resume()
            self.pause_btn.setText('暂停')
            self._append_log('已继续下载')
        else:
            self.downloader.pause()
            self.pause_btn.setText('继续')
            self._append_log('已暂停（软暂停：停止从网络拉取数据）')

    def _on_cancel(self) -> None:
        self.downloader.cancel()
        self.cancel_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.status_label.setText('正在取消…')

    # ---------- Cookies ----------

    def _auto_match_cookie(self, text: str) -> None:
        """粘贴链接时自动匹配 cookies：优先域名匹配；显式选择且已覆盖时不打扰。"""
        if self.browser_combo.currentData() is not None:
            return          # 用户显式选择了浏览器，不覆盖
        matched = self.cookies_manager.find_for_domain(text)
        if matched is None:
            return
        current = self.cookie_combo.currentData()
        if current is not None:
            if current.name == matched.name:
                return
            if self.cookies_manager.covers(current, text):
                return      # 用户选的配置已覆盖该域名，尊重选择
        index = self.cookie_combo.findData(matched)
        if index >= 0:
            self.cookie_combo.setCurrentIndex(index)
            self._append_log(
                f'已自动启用 cookies 配置：{matched.name}（域名匹配）')

    def _on_paste_cookies(self) -> None:
        # 小优化：若剪贴板里已复制了 cookies，自动填入，省去一次手动粘贴
        clipboard = QApplication.clipboard().text()
        prefill = clipboard if looks_like_cookies(clipboard) else ''
        hint = (
            '把复制的 cookies 内容粘贴到下面（支持 Netscape cookies.txt'
            ' 或 JSON 格式，任选一种）：\n\n'
            '软件会自动保存到内置 cookies 目录，'
            '不需要你创建或指定任何文件夹。')
        if prefill:
            hint = ('检测到剪贴板中已有 cookies 内容并自动填入，'
                    '直接点“确定”即可导入：\n\n' + hint)
        text, ok = QInputDialog.getMultiLineText(
            self, '粘贴导入 Cookies', hint, prefill)
        if not ok or not text.strip():
            return
        self._set_busy(True)
        self._append_log('正在解析粘贴的 cookies 内容…')
        worker = CookiesImportWorker(
            self.cookies_manager, text=text, parent=self)
        worker.succeeded.connect(self._on_cookie_imported)
        worker.failed.connect(self._on_cookie_import_failed)
        self._track_worker(worker)

    def _on_import_cookies(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, '选择 cookies 文件', '',
            'Cookies 文件 (*.txt *.json);;所有文件 (*.*)')
        if not path:
            return
        self._set_busy(True)
        self._append_log(f'正在导入 cookies：{path}')
        worker = CookiesImportWorker(self.cookies_manager, path, self)
        worker.succeeded.connect(self._on_cookie_imported)
        worker.failed.connect(self._on_cookie_import_failed)
        self._track_worker(worker)

    def _on_cookie_imported(self, profile) -> None:
        # 导入文件/粘贴后自动切回“文件模式”，避免浏览器下拉仍占用优先级
        if self.browser_combo.currentData() is not None:
            self.browser_combo.setCurrentIndex(0)
        self._reload_cookie_profiles(profile.name)
        summary = f'已导入 {profile.total_cookies} 条 cookie'
        if profile.valid_cookies == 0:
            summary += '，但全部已过期（仅会话 cookie 或已失效）'
        else:
            summary += f'，其中 {profile.valid_cookies} 条未过期'
        self._append_log(summary)
        QMessageBox.information(
            self, 'cookies 导入成功',
            f'{summary}。\n后续解析与下载将自动携带。')

    def _on_cookie_import_failed(self, message: str) -> None:
        self._append_log(f'cookies 导入失败：{message}')
        QMessageBox.warning(self, 'cookies 导入失败', message)

    def _on_cookie_changed(self) -> None:
        browser = self.browser_combo.currentData()
        profile = self.cookie_combo.currentData()
        self._refresh_cookie_status(browser, profile)
        if browser:
            self.statusBar().showMessage(
                f'自动携带 {browser_label(browser)} 的登录态（无需 cookies 文件）')
        elif profile and profile.valid_cookies == 0:
            self.statusBar().showMessage(
                '当前 cookies 可能已过期，若下载失败请重新导出导入')
        elif profile:
            self.statusBar().showMessage(f'已启用 cookies：{profile.name}')
        else:
            self.statusBar().showMessage('当前未使用 cookies')
        self._refresh_buttons()

    def _refresh_cookie_status(self, browser=None, profile=None) -> None:
        """更新 cookies 状态胶囊（v2.0）：绿=可用 / 黄=临近过期 / 红=失效。"""
        if browser is None:
            browser = self.browser_combo.currentData()
        if profile is None:
            profile = self.cookie_combo.currentData()
        if browser:
            self.cookie_status_label.setText(
                f'● {browser_label(browser)} 自动读取')
            self.cookie_status_label.setStyleSheet(_COOKIE_STYLES['browser'])
            self.cookie_status_label.setToolTip(
                '使用浏览器登录态自动读取（无需文件）。\n'
                'Chrome/Edge 128+ 加密保护可能导致读取失败，'
                '推荐 Firefox 或“粘贴导入”。')
            return
        if profile is None:
            self.cookie_status_label.setText('未使用')
            self.cookie_status_label.setStyleSheet(_COOKIE_STYLES['none'])
            self.cookie_status_label.setToolTip('当前未使用 cookies')
            return
        status, label = profile.status()
        self.cookie_status_label.setText(
            f'● {label}（有效 {profile.valid_cookies}'
            f'/{profile.total_cookies}）')
        self.cookie_status_label.setStyleSheet(_COOKIE_STYLES.get(
            status, _COOKIE_STYLES['none']))
        domains = '、'.join(profile.domains[:8]) or '无'
        if len(profile.domains) > 8:
            domains += f' 等 {len(profile.domains)} 个域名'
        imported = (datetime.fromtimestamp(profile.imported_at)
                    .strftime('%Y-%m-%d %H:%M') if profile.imported_at else '-')
        self.cookie_status_label.setToolTip(
            f'配置：{profile.name}\n'
            f'导入时间：{imported}\n'
            f'格式：{profile.fmt}　条数：{profile.valid_cookies}'
            f'/{profile.total_cookies}\n'
            f'覆盖域名：{domains}')

    def _on_remove_cookie(self) -> None:
        profile = self.cookie_combo.currentData()
        if profile is None:
            return
        answer = QMessageBox.question(
            self, '移除 cookies', f'确定移除 cookies 配置“{profile.name}”吗？')
        if answer != QMessageBox.Yes:
            return
        self.cookies_manager.delete(profile.name)
        self._reload_cookie_profiles()
        self._append_log(f'已移除 cookies：{profile.name}')

    # ---------- 内置浏览器登录（v2.0） ----------

    def _on_browser_login(self) -> None:
        """打开内置浏览器登录流程：独立窗口登录 → 自动导入 cookies。"""
        if self._login_worker is not None:
            return
        box = QMessageBox(self)
        box.setWindowTitle('内置浏览器登录')
        box.setIcon(QMessageBox.Question)
        box.setText(
            '将打开一个“软件专属”的浏览器窗口（独立配置目录，'
            '不影响你平时使用的浏览器）。\n\n'
            '请先在窗口里打开目标网站（如 YouTube / 抖音 / Weverse），'
            '登录并播放目标视频 3~5 秒，'
            '再回来点“完成并导入”，软件会自动保存 cookies。')
        open_btn = box.addButton('打开浏览器', QMessageBox.AcceptRole)
        box.addButton('取消', QMessageBox.RejectRole)
        box.exec_()
        if box.clickedButton() is not open_btn:
            return

        from ..browser_login import BrowserLoginSession
        session = BrowserLoginSession()
        start_url = extract_url(self.url_input.text()) or ''
        self._login_session = session
        worker = BrowserLoginWorker(
            self.cookies_manager, session, start_url, self)
        worker.ready.connect(self._on_browser_login_ready)
        worker.succeeded.connect(self._on_browser_login_succeeded)
        worker.failed.connect(self._on_browser_login_failed)
        worker.finished.connect(self._on_login_finished)
        self._login_worker = worker
        self._set_busy(True)
        self._refresh_buttons()
        worker.start()

    def _on_browser_login_ready(self, message: str) -> None:
        """浏览器已打开：等待用户登录完成后确认导入。"""
        self._append_log(message)
        target = extract_url(self.url_input.text())
        site = '目标网站' + (f'（{target}）' if target else '')
        box = QMessageBox(self)
        box.setWindowTitle('请完成登录')
        box.setIcon(QMessageBox.Information)
        box.setText(message + f'\n\n请先在窗口里打开并登录{site}；'
                    '登录后播放目标视频 3~5 秒，再点“完成并导入”。\n'
                    '如果之前登录过，现在直接点“完成并导入”即可。')
        ok_btn = box.addButton('完成并导入', QMessageBox.AcceptRole)
        box.addButton('取消', QMessageBox.RejectRole)
        box.exec_()
        worker = self._login_worker
        if worker is None:
            return
        if box.clickedButton() is ok_btn:
            worker.confirm()
        else:
            worker.abort()

    def _on_browser_login_succeeded(self, profile) -> None:
        if self.browser_combo.currentData() is not None:
            self.browser_combo.setCurrentIndex(0)
        self._reload_cookie_profiles(profile.name)
        summary = f'已导入 {profile.total_cookies} 条 cookie'
        if profile.valid_cookies == 0:
            summary += '（全部为会话 cookie，重开浏览器会自动更新）'
        else:
            summary += f'，其中 {profile.valid_cookies} 条未过期'
        target_text = self.url_input.text()
        if target_text and not self.cookies_manager.covers(
                profile, target_text):
            summary += ('\n\n注意：本次导入的 cookies 未包含当前链接的网站，'
                        '可能还没有在该窗口里登录这个网站。')
        self._append_log(
            f'内置浏览器登录完成：{summary}，登录态已保存，后续自动携带。')
        QMessageBox.information(
            self, '登录成功',
            summary + '。\n后续解析与下载会自动携带这些 cookies。')

    def _on_browser_login_failed(self, message: str) -> None:
        self._append_log(f'内置浏览器登录失败：{message}')
        QMessageBox.warning(self, '内置浏览器登录失败', message)

    def _on_login_finished(self) -> None:
        worker = self._login_worker
        self._login_worker = None
        self._login_session = None
        self._set_busy(False)
        if worker is not None:
            worker.deleteLater()

    def _on_clear_browser_login(self) -> None:
        """清除内置浏览器保存的登录态与对应 cookies 配置。"""
        answer = QMessageBox.question(
            self, '清除内置登录',
            '将删除内置浏览器保存的登录态和已导入的 cookies。\n'
            '（不影响你平时使用的浏览器）确定清除吗？')
        if answer != QMessageBox.Yes:
            return
        for profile in self.cookies_manager.list_profiles():
            if profile.name.startswith('内置登录'):
                self.cookies_manager.delete(profile.name)
        root = os.path.join(app_data_dir(), 'browser_profiles')
        if os.path.isdir(root):
            killed = kill_stale_browser_processes(root)
            if killed:
                self._append_log(f'已结束 {killed} 个残留的浏览器进程')
            time.sleep(1)            # 等待进程退出、释放目录锁
            shutil.rmtree(root, ignore_errors=True)
        self._reload_cookie_profiles()
        self._append_log('已清除内置浏览器登录数据')
        QMessageBox.information(
            self, '已完成', '内置浏览器登录数据已清除。')

    def _current_cookie_opts(self) -> dict:
        """返回当前 cookies 方案对应的 yt-dlp 参数。

        优先使用浏览器自动读取（cookiesfrombrowser）；
        否则使用已导入的文件配置（cookiefile）。
        """
        browser = self.browser_combo.currentData()
        if browser:
            # 参数格式：(浏览器名, profile, keyring, container)
            return {'cookiesfrombrowser': (browser, None, None, None)}
        profile = self.cookie_combo.currentData()
        return profile.ydl_opts() if profile else {}

    def _current_cookie_snapshot(self) -> str:
        """把当前 cookies 方案保存为可持久化的快照字符串。"""
        browser = self.browser_combo.currentData()
        if browser:
            return f'browser:{browser}'
        profile = self.cookie_combo.currentData()
        return f'file:{profile.name}' if profile else ''

    def _reload_cookie_profiles(self, select_name: Optional[str] = None) -> None:
        # 启动/导入后重新扫描已保存文件，刷新有效期与域名（启动时检查一次）
        for profile in self.cookies_manager.list_profiles():
            self.cookies_manager.analyze(profile.name)
        self.cookie_combo.blockSignals(True)
        self.cookie_combo.clear()
        self.cookie_combo.addItem('不使用 cookies', None)
        for profile in self.cookies_manager.list_profiles():
            status, _ = profile.status()
            status_text = {'ok': '可用', 'warn': '临近过期',
                           'expired': '已失效', 'invalid': '无数据'}.get(
                status, '')
            label = (
                f'{profile.name}（{profile.fmt}，'
                f'有效 {profile.valid_cookies}/{profile.total_cookies}'
                + (f' · {status_text}' if status_text else '') + '）')
            self.cookie_combo.addItem(label, profile)
            if select_name and profile.name == select_name:
                self.cookie_combo.setCurrentIndex(self.cookie_combo.count() - 1)
        self.cookie_combo.blockSignals(False)
        self._on_cookie_changed()

    # ---------- 其它控件 ----------

    def _on_choose_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, '选择下载目录',
            self.dir_edit.text() or default_download_dir())
        if directory:
            self.dir_edit.setText(os.path.abspath(directory))

    def _on_open_dir(self) -> None:
        target = self.last_output_dir or self.dir_edit.text()
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    # ---------- 统计与队列（v2.0） ----------

    def _on_show_stats(self) -> None:
        """打开下载统计窗口。"""
        StatsDialog(self.stats_manager, self).exec_()
        self._refresh_stats_bar()

    def _on_show_queue(self) -> None:
        """打开下载队列窗口（可继续未完成任务）。"""
        dialog = BatchDialog(
            self.queue, self.downloader, self.cookies_manager,
            self.stats_manager,
            out_dir=self.dir_edit.text().strip() or default_download_dir(),
            parent=self)
        dialog.log.connect(self._append_log)
        dialog.stats_updated.connect(self._refresh_stats_bar)
        dialog.stats_updated.connect(self._sync_stats_async)
        dialog.exec_()

    def _refresh_stats_bar(self) -> None:
        """底部状态栏显示累计下载数（统计入口在菜单栏）。"""
        try:
            summary = self.stats_manager.summary()
            self.statusBar().showMessage(
                f'已下载 {summary["success"]} 个视频'
                f'（今日 {summary["today"]} 个）'
                f'　统计：菜单栏 → 统计 → 下载统计')
        except Exception:                     # noqa: BLE001 —— 统计异常不影响使用
            pass

    def _check_resume_queue(self) -> None:
        """启动时检测未完成的下载队列，提示是否继续。"""
        unfinished = self.queue.unfinished()
        if not unfinished:
            return
        answer = QMessageBox.question(
            self, '继续未完成的下载',
            f'上次有 {len(unfinished)} 项下载未完成，'
            '是否现在打开队列继续？')
        if answer == QMessageBox.Yes:
            self._on_show_queue()

    def _sync_stats_async(self) -> None:
        """后台把本地统计同步到 GitHub 私有仓库（静默失败）。"""
        if not self.stats_manager.sync_configured():
            return
        worker = StatsSyncWorker(self.stats_manager, self)
        worker.succeeded.connect(
            lambda msg: self._append_log(f'统计同步：{msg}'))
        worker.failed.connect(
            lambda msg: self._append_log(f'统计同步失败：{msg}'))
        self._track_worker(worker)

    def _startup_stats_sync(self) -> None:
        """软件启动时后台拉取一次远端统计（若已配置同步）。"""
        self._sync_stats_async()

    # ---------- 状态与线程管理 ----------

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._refresh_buttons()

    def _set_downloading(self, downloading: bool) -> None:
        self._downloading = downloading
        if not downloading:
            self.downloader.resume()
            self.pause_btn.setText('暂停')
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        busy = self._busy or self._downloading
        self.url_input.setEnabled(not busy)
        self.parse_btn.setEnabled(not busy)
        self.dir_btn.setEnabled(not busy)
        self.cookie_paste_btn.setEnabled(not busy)
        self.cookie_btn.setEnabled(not busy)
        self.browser_login_btn.setEnabled(
            not busy and self._login_worker is None)
        self.browser_combo.setEnabled(not busy)
        file_mode = self.browser_combo.currentData() is None
        self.cookie_combo.setEnabled(not busy and file_mode)
        self.cookie_remove_btn.setEnabled(
            not busy and file_mode and self.cookie_combo.currentData() is not None)
        self.format_combo.setEnabled(bool(self.current_video) and not busy)
        self.format_detail_btn.setEnabled(
            bool(self.current_video) and not busy
            and self.format_combo.currentData() is not None)
        self.start_btn.setEnabled(bool(self.current_video) and not busy)
        self.pause_btn.setEnabled(self._downloading)
        self.cancel_btn.setEnabled(self._downloading)
        self.open_dir_btn.setEnabled(bool(self.last_output_dir))

    def _track_worker(self, worker) -> None:
        """启动线程并持有引用；结束后自动清理。"""
        self._workers.append(worker)
        worker.finished.connect(lambda w=worker: self._on_worker_finished(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_worker_finished(self, worker) -> None:
        if worker in self._workers:
            self._workers.remove(worker)
        self._set_busy(False)

    def _append_log(self, text: str) -> None:
        timestamp = datetime.now().strftime('%H:%M:%S')
        self.log_view.appendPlainText(f'[{timestamp}] {text}')

    def closeEvent(self, event) -> None:
        if self._downloading:
            answer = QMessageBox.question(
                self, '退出', '下载正在进行，退出将取消下载。确定退出吗？')
            if answer != QMessageBox.Yes:
                event.ignore()
                return
            self.downloader.cancel()
        if self._login_worker is not None:
            self._login_worker.abort()
        if self._login_session is not None:
            self._login_session.close()
        event.accept()
