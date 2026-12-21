# -*- coding: utf-8 -*-
"""
workers.py —— 后台 QThread 工作线程。

所有网络/IO 密集操作都在这里执行，与 GUI 线程通过 Qt 信号槽通信
（跨线程信号自动排队，天然线程安全），保证界面不卡顿：
- ParseWorker         ：URL 规范化 + 视频信息提取 + 封面下载；
- DownloadWorker      ：执行下载，上报进度/状态/日志；
- CookiesImportWorker ：cookies 文件读取、校验、转换（后台完成）。
"""

from __future__ import annotations

import os
import threading
from typing import Optional

from PyQt5.QtCore import QThread, pyqtSignal
from yt_dlp.utils import DownloadCancelled

from ..browser_login import cookies_to_netscape
from ..cookies_manager import CookieFormatError, CookiesManager
from ..downloader import (
    Downloader, FormatOption, ImageItem, ParsedVideo, PlaylistData,
    PlaylistEntry,
)
from ..stats import GitHubSyncError, StatsManager
from ..utils import (
    detect_platform, fmt_bytes, fmt_speed, friendly_error,
    instagram_thumb_size, is_instagram_post_url, list_supported_sites,
    normalize_url,
)


def _cookie_desc(cookie_opts: Optional[dict]) -> str:
    """描述本次请求实际使用的 cookies 来源（用于失败诊断）。"""
    if not cookie_opts:
        return '无（本次未携带 cookies）'
    if cookie_opts.get('cookiesfrombrowser'):
        return f'浏览器 {cookie_opts["cookiesfrombrowser"][0]}（自动读取）'
    if cookie_opts.get('cookiefile'):
        return f'文件 {os.path.basename(cookie_opts["cookiefile"])}'
    return '未知'


def _format_failure(downloader: Downloader, exc: Exception,
                    cookie_opts: Optional[dict] = None,
                    url: str = '') -> str:
    """friendly_error + cookies 来源 + 域名覆盖提示 + 自动浏览器重试汇总。"""
    message = friendly_error(exc)
    message += f'\n\n本次使用的 cookies：{_cookie_desc(cookie_opts)}'
    hint = _cookie_coverage_hint(cookie_opts, url)
    if hint:
        message += '\n\n' + hint
    summary = downloader.retry_summary()
    if summary:
        message += '\n\n' + summary
    return message


def _cookie_coverage_hint(cookie_opts: Optional[dict], url: str) -> str:
    """当前 cookies 配置未覆盖目标域名时，给出可操作的中文提示。"""
    from ..cookies_manager import CookiesManager
    file_path = (cookie_opts or {}).get('cookiefile')
    if not file_path or not url:
        return ''
    name = os.path.splitext(os.path.basename(file_path))[0]
    try:
        manager = CookiesManager()
        profile = manager.get(name)
        matched = manager.find_for_domain(url)
    except Exception:
        return ''
    if profile is not None and manager.covers(profile, url):
        return ''                       # 当前配置已覆盖，无需提示
    if matched is not None and matched.name != name:
        return (f'提示：当前配置 {name} 未包含目标网站的 cookies，'
                f'但已有配置 {matched.name} 覆盖该网站。'
                '重新粘贴链接解析时会自动启用，'
                '或在 Cookies 下拉框手动选择。')
    return (f'提示：当前配置 {name} 未包含目标网站的 cookies，'
            '可能还没有登录该网站。'
            '请用“浏览器登录”在窗口里登录目标网站后重新导入 cookies。')


class ParseWorker(QThread):
    """解析线程：提取视频信息并生成格式清单。"""
    succeeded = pyqtSignal(object)      # ParsedVideo
    playlist_succeeded = pyqtSignal(object)   # PlaylistData（v2.0 批量模式）
    failed = pyqtSignal(str)
    log = pyqtSignal(str)

    def __init__(self, downloader: Downloader, text: str,
                 cookie_opts: Optional[dict] = None, parent=None):
        super().__init__(parent)
        self._downloader = downloader
        self._text = text
        self._cookie_opts = cookie_opts or {}

    def _extract_instagram(self, url: str):
        """Instagram 单帖富解析：返回 (info, images, playlist_index, total)。

        info 可能是选中的视频条目，也可能是纯图片帖的帖子信息；
        images 为帖子中全部图片（含视频帖里附带的图片条目）。
        """
        images: List[ImageItem] = []
        raw = self._downloader.extract_instagram_raw(
            url, self._cookie_opts, self.log.emit)
        if raw is None:
            # 单图帖：Instagram 提取器认为“没有视频”，走最大尺寸图片接口兜底
            image = self._downloader.resolve_instagram_single_image(url)
            return {
                'id': image.id,
                'title': 'Instagram 帖子',
                'webpage_url': url,
                'thumbnail': image.url,
                'uploader': 'Instagram',
                'duration': None,
                'formats': [],
            }, [image], None, 1

        entries = raw.get('entries')
        if entries is None:
            # 单条内容：通常是单个视频（reel/单视频帖）
            return raw, [], None, 1

        video_entry, video_index = None, None
        for index, entry in enumerate(entries, start=1):
            if entry.get('formats'):
                if video_entry is None:
                    video_entry, video_index = entry, index
                continue
            thumbs = entry.get('thumbnails') or []
            if not thumbs:
                continue
            # 候选列表按“大→小”返回，需按 URL 里的 s{宽}x{高} 取最大那张
            best = max(thumbs, key=lambda t: instagram_thumb_size(t.get('url')))
            if best.get('url'):
                images.append(ImageItem(
                    id=str(entry.get('id') or f'item{index}'),
                    url=best['url'],
                    width=instagram_thumb_size(best['url']),
                    height=0,
                ))

        total = len(entries)
        if video_entry is None:
            # 整帖只有图片
            return {
                'id': raw.get('id'),
                'title': raw.get('title') or 'Instagram 帖子',
                'webpage_url': raw.get('webpage_url') or url,
                'thumbnail': images[0].url if images else None,
                'uploader': (raw.get('uploader')
                             or raw.get('channel') or 'Instagram'),
                'duration': None,
                'formats': [],
            }, images, None, total
        self.log.emit(
            f'该帖子共 {total} 项内容：{len(images)} 张图片 + 视频，'
            f'已自动选择第 {video_index} 项视频（第 1 个含视频的条目）')
        return video_entry, images, video_index, total

    def run(self):
        url = ''
        try:
            self.log.emit('正在解析链接…')
            url = normalize_url(self._text)          # 后台展开抖音短链
            self.log.emit(f'解析目标：{url}')
            platform = detect_platform(url)
            is_ig_post = (
                platform == 'instagram' and is_instagram_post_url(url))
            images: List[ImageItem] = []
            if is_ig_post:
                try:
                    info, images, playlist_index, total = (
                        self._extract_instagram(url))
                except Exception:
                    # 富解析失败（如被限流）时回退到旧流程（含浏览器 cookies 重试）
                    self.log.emit('Instagram 富解析失败，改用常规流程重试…')
                    info = self._downloader.extract(
                        url, self._cookie_opts, self.log.emit,
                        allow_playlist=True)
                    playlist_index = None
                    if info.get('_type') not in (None, 'video'):
                        entry, index = self._downloader.pick_playlist_video(info)
                        if entry is None:
                            raise ValueError(
                                '该 Instagram 帖子里没有任何视频（可能只有图片），无法下载')
                        info = entry
                        playlist_index = index
            else:
                # v2.0：允许展开播放列表/合集，进入批量下载模式
                info = self._downloader.extract(
                    url, self._cookie_opts, self.log.emit,
                    allow_playlist=True, playlist=True)
                playlist_index = None
                if info.get('_type') == 'playlist' and info.get('entries'):
                    entries: List[PlaylistEntry] = []
                    for index, entry in enumerate(
                            info['entries'], start=1):
                        if not entry:
                            continue
                        entries.append(PlaylistEntry(
                            index=index,
                            id=str(entry.get('id') or f'item{index}'),
                            title=entry.get('title') or f'条目 {index}',
                            duration=entry.get('duration'),
                            url=entry.get('webpage_url')
                            or entry.get('url') or url,
                            uploader=entry.get('uploader')
                            or entry.get('channel') or '',
                        ))
                    playlist = PlaylistData(
                        id=str(info.get('id') or ''),
                        title=info.get('title') or '播放列表',
                        entries=entries,
                        raw=info,
                    )
                    if not entries:
                        raise ValueError(
                            '该播放列表没有可下载的条目'
                            '（可能全部需要登录或已失效）')
                    self.playlist_succeeded.emit(playlist)
                    return
                if info.get('_type') not in (None, 'video'):
                    raise ValueError(
                        '暂不支持该链接类型，请粘贴单个视频链接')

            # 格式清单：视频格式 + （如有）整帖图片
            formats = (
                self._downloader.build_format_options(info)
                if info.get('formats') else [])
            if images:
                formats.append(FormatOption(
                    f'下载全部图片（{len(images)} 张）', '', kind='images'))
            if not formats:
                raise ValueError('该 Instagram 帖子里没有任何可下载的视频或图片')

            thumb_url = (info.get('thumbnail')
                         or (images[0].url if images else None))
            thumbnail = self._downloader.fetch_thumbnail(
                {'thumbnail': thumb_url})
            video = ParsedVideo(
                id=str(info.get('id') or ''),
                title=info.get('title') or '未知标题',
                duration=info.get('duration'),
                thumbnail_url=thumb_url or '',
                thumbnail_data=thumbnail,
                webpage_url=info.get('webpage_url') or url,
                uploader=info.get('uploader') or info.get('channel') or '未知作者',
                platform=platform,
                format_options=formats,
                raw=info,
                playlist_index=playlist_index,
                images=images,
            )
            self.succeeded.emit(video)
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self.failed.emit(
                _format_failure(
                    self._downloader, exc, self._cookie_opts, url))


class DownloadWorker(QThread):
    """下载线程：执行下载并实时上报进度。"""
    progress = pyqtSignal(float, str)   # (百分比, 状态文字)；百分比 <0 表示总量未知
    log = pyqtSignal(str)
    succeeded = pyqtSignal(str)         # 输出文件路径
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, downloader: Downloader, url: str,
                 fmt_option: FormatOption, out_dir: str, video_id: str,
                 cookie_opts: Optional[dict] = None, parent=None,
                 playlist_index: Optional[int] = None,
                 images: Optional[List[ImageItem]] = None,
                 title: str = ''):
        super().__init__(parent)
        self._downloader = downloader
        self._url = url
        self._fmt_option = fmt_option
        self._out_dir = out_dir
        self._video_id = video_id
        self._cookie_opts = cookie_opts or {}
        self._playlist_index = playlist_index
        self._images = images or []
        self._title = title

    def run(self):
        def on_progress(data: dict) -> None:
            status = data.get('status')
            if status == 'images':
                cur = data.get('current') or 0
                total = data.get('total') or 0
                percent = (cur / total * 100.0) if total else -1.0
                self.progress.emit(percent, f'正在下载图片 {cur}/{total}')
            elif status == 'downloading':
                done = data.get('downloaded_bytes') or 0
                total = (data.get('total_bytes')
                         or data.get('total_bytes_estimate') or 0)
                percent = (done / total * 100.0) if total else -1.0
                text = (
                    f'已下载 {fmt_bytes(done)} / {fmt_bytes(total)}'
                    f'　速度 {fmt_speed(data.get("speed"))}')
                if data.get('eta') is not None:
                    text += f'　剩余约 {int(data["eta"])} 秒'
                self.progress.emit(percent, text)
            elif status == 'finished':
                self.progress.emit(100.0, '下载完成，正在合并音视频/后处理…')
            elif status == 'post_process':
                self.progress.emit(100.0, '正在合并视频与音频…')
            elif status == 'paused':
                self.progress.emit(-1.0, '已暂停（点击“继续”恢复）')

        try:
            if self._fmt_option.kind == 'images':
                # Instagram 图片下载：逐张直链下载，不走 yt-dlp/ffmpeg
                self.log.emit(f'开始下载 {len(self._images)} 张图片…')
                path = self._downloader.download_images(
                    self._images, self._title, self._out_dir,
                    on_progress, self.log.emit)
                self.succeeded.emit(path)
                return
            self.log.emit('开始下载…')
            path = self._downloader.download(
                self._url, self._fmt_option, self._out_dir, self._video_id,
                self._cookie_opts, on_progress, self.log.emit,
                playlist_index=self._playlist_index,
            )
            self.succeeded.emit(path)
        except DownloadCancelled:
            self.cancelled.emit()
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            if self._downloader.cancel_requested():
                self.cancelled.emit()
            else:
                self.failed.emit(
                    _format_failure(self._downloader, exc, self._cookie_opts))


class CookiesImportWorker(QThread):
    """cookies 导入线程：文件读取或粘贴文本的校验/转换均在后台完成。"""
    succeeded = pyqtSignal(object)      # CookieProfile
    failed = pyqtSignal(str)

    def __init__(self, manager: CookiesManager, source_path: Optional[str] = None,
                 text: Optional[str] = None, parent=None):
        super().__init__(parent)
        self._manager = manager
        self._source_path = source_path
        self._text = text

    def run(self):
        try:
            if self._text is not None:
                profile = self._manager.import_text(self._text)
            else:
                profile = self._manager.import_file(self._source_path)
            self.succeeded.emit(profile)
        except (CookieFormatError, FileNotFoundError) as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self.failed.emit(friendly_error(exc))


class SiteListWorker(QThread):
    """后台扫描 yt-dlp 提取器，生成支持的网站清单（首次约 1~2 秒）。"""
    succeeded = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)

    def run(self):
        try:
            self.succeeded.emit(list_supported_sites())
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self.failed.emit(friendly_error(exc))


class FileProbeWorker(QThread):
    """下载完成后用内置 ffprobe 读取成品文件属性（不阻塞界面）。"""
    succeeded = pyqtSignal(object)      # dict

    def __init__(self, downloader: Downloader, path: str, parent=None):
        super().__init__(parent)
        self._downloader = downloader
        self._path = path

    def run(self):
        try:
            self.succeeded.emit(self._downloader.probe_file(self._path))
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self.succeeded.emit({
                'path': self._path,
                'exists': False,
                'error': str(exc),
            })


class StatsSyncWorker(QThread):
    """后台把本地下载统计同步到 GitHub 私有仓库。"""
    succeeded = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, manager: StatsManager, parent=None):
        super().__init__(parent)
        self._manager = manager

    def run(self):
        try:
            self.succeeded.emit(self._manager.sync())
        except GitHubSyncError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self.failed.emit(friendly_error(exc))


class BrowserLoginWorker(QThread):
    """内置浏览器登录线程：启动独立浏览器窗口，等待用户登录后提取并导入 cookies。"""
    ready = pyqtSignal(str)           # 浏览器已打开（提示文字）
    succeeded = pyqtSignal(object)    # CookieProfile
    failed = pyqtSignal(str)

    def __init__(self, manager: CookiesManager,
                 session, start_url: str = '', parent=None):
        super().__init__(parent)
        self._manager = manager
        self._session = session
        self._start_url = start_url
        self._confirmed = threading.Event()
        self._abort = threading.Event()

    def confirm(self) -> None:
        """用户已登录完成，通知线程提取 cookies。"""
        self._confirmed.set()

    def abort(self) -> None:
        """用户取消：关闭浏览器，静默结束线程。"""
        self._abort.set()
        self._confirmed.set()

    def run(self):
        try:
            self._session.start(self._start_url)
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self._session.close()
            self.failed.emit(str(exc))
            return
        self.ready.emit(
            f'{self._session.browser_name} 已打开（软件专属窗口）…')
        while not self._confirmed.wait(0.2):
            if self._abort.is_set():
                self._session.close()
                return
        if self._abort.is_set():
            self._session.close()
            return
        try:
            cookies = self._session.collect_cookies()
            if not cookies:
                raise RuntimeError(
                    '浏览器中没有获取到 cookies，'
                    '请确认已在窗口里登录过目标网站')
            profile = self._manager.import_text(
                cookies_to_netscape(cookies), name='内置登录')
            self._session.close()
            self.succeeded.emit(profile)
        except Exception as exc:                     # noqa: BLE001 —— 统一兜底
            self._session.close()
            self.failed.emit(friendly_error(exc))
