# -*- coding: utf-8 -*-
"""
downloader.py —— 基于 yt-dlp 的核心下载封装。

核心能力：
- extract()：调用 yt_dlp.YoutubeDL.extract_info(url, download=False) 提取视频信息；
- build_format_options()：把 info['formats'] 整理为界面可选的格式清单；
- download()：调用 yt-dlp 的 download() 执行下载，通过 progress_hooks
  实时上报进度，并支持取消 / 软暂停；
- 默认格式为 bestvideo*+bestaudio/best，配合 merge_output_format='mp4'
  与内置 ffmpeg，把视频与音频合并输出为单一 mp4 文件（不会音视频分离）。

线程模型：Downloader 实例由 GUI 线程持有；download() 在 QThread 中执行；
cancel()/pause()/resume() 通过 threading.Event 与下载线程通信（线程安全）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from typing import Callable, Dict, List, Optional

import requests
import yt_dlp
from yt_dlp.utils import DownloadCancelled, DownloadError

from .utils import (
    ensure_dir, find_ffmpeg_dir, find_js_runtime, fmt_bytes,
    instagram_shortcode,
)

DEFAULT_FILENAME_TEMPLATE = '%(title).80B [%(id)s].%(ext)s'
_BROWSER_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
)
_ANSI_RE = re.compile(chr(27) + r'\[[0-9;]*m')


def _safe_filename(name: str) -> str:
    """把标题整理成 Windows 文件名片段（去非法字符/控制字符/首尾空白）。"""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', ' ', name).strip().rstrip('.')
    return cleaned[:120] or None


def _guess_image_ext(url: str) -> str:
    """根据图片 URL 路径猜扩展名，识别失败默认 jpg。"""
    path = urlsplit(url or '').path or ''
    ext = os.path.splitext(path)[1].lstrip('.').lower()
    return ext if ext in ('jpg', 'jpeg', 'png', 'webp', 'gif', 'heic') else 'jpg'


# 默认格式排序偏好：分辨率优先，其次 mp4/m4a 容器、H.264/AAC 编码、非分段流
DEFAULT_FORMAT_SORT = ['res', 'ext:mp4:m4a', 'codec:h264:aac', 'proto']

# 分辨率 → 用户熟悉的画质名称
_QUALITY_NAMES = {
    4320: '8K',
    2160: '4K',
    1440: '2K',
    1080: '1080p',
    720: '720p',
    480: '480p',
    360: '360p',
    240: '240p',
    144: '144p',
}

# YouTube 兼容模式：默认客户端失败后依次尝试的播放器客户端
YOUTUBE_RETRY_CLIENTS = [
    ('web_safari', ['web_safari', 'web']),
    ('tv', ['tv']),
    ('ios', ['ios']),
]

# 触发“自动用浏览器 cookies 重试”的错误特征
_AUTH_HINTS = (
    'sign in to confirm',
    'not a bot',
    'requested format is not available',
    'requested format not available',
    'no video formats',
    'fresh cookies',
    'sign in',
    'nsig',
    'po_token',
    'unable to download video',
)

# 浏览器 cookies 本地读取失败的特征（数据库被锁定/未找到/无法解密等）
_COOKIE_READ_HINTS = (
    'could not copy',
    'could not find',
    'cookies database',
    'cookie database',
    'failed to decrypt',
    'dpapi',
    'unsupported platform',
)


@dataclass(frozen=True)
class FormatOption:
    """界面上一个可选的格式项。"""
    label: str                  # 显示文字
    fmt: str                    # 传给 yt-dlp 的 format 参数
    kind: str = 'video'         # 'video'（音视频合并）| 'audio'（仅音频）| 'images'
    height: Optional[int] = None
    detail: str = ''            # 技术详情（分辨率/帧率/编码/大小），v2.0 新增


@dataclass(frozen=True)
class ImageItem:
    """Instagram 帖子中的一张图片。"""
    id: str                     # 该条媒体短码
    url: str                    # 图片直链（最大尺寸候选）
    width: int = 0
    height: int = 0


@dataclass
class ParsedVideo:
    """解析结果（供 GUI 展示与下载）。"""
    id: str
    title: str
    duration: Optional[int]
    thumbnail_url: str
    thumbnail_data: Optional[bytes]
    webpage_url: str
    uploader: str
    platform: str
    format_options: List[FormatOption]
    raw: dict
    playlist_index: Optional[int] = None   # Instagram 多图/多视频帖中选中条目的序号
    images: List[ImageItem] = field(default_factory=list)


@dataclass
class PlaylistEntry:
    """播放列表/合集中的一个条目（批量下载用）。"""
    index: int
    id: str
    title: str
    duration: Optional[float]
    url: str
    uploader: str = ''


@dataclass
class PlaylistData:
    """批量下载模式的解析结果（播放列表/合集）。"""
    id: str
    title: str
    entries: List[PlaylistEntry]
    raw: dict


class _GuiLogger:
    """把 yt-dlp 的日志输出转发给 GUI 日志回调，并记录最近一条错误。"""

    def __init__(self, callback: Callable[[str], None]):
        self._callback = callback
        self.last_error = ''

    def debug(self, msg):
        self._callback(f'[yt-dlp] {msg}')

    def warning(self, msg):
        self._callback(f'[yt-dlp 警告] {msg}')

    def error(self, msg):
        self.last_error = _ANSI_RE.sub('', str(msg))
        self._callback(f'[yt-dlp 错误] {msg}')


class Downloader:
    """yt-dlp 封装：解析、格式选择、下载、进度、取消/暂停。"""

    def __init__(self, ffmpeg_dir: Optional[str] = None):
        self.ffmpeg_dir = ffmpeg_dir or find_ffmpeg_dir()
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()            # 默认未暂停
        self._tracked_files: List[str] = []
        self._last_output: Optional[str] = None
        self._last_used_browser: Optional[str] = None
        self._retry_notes: List[str] = []

    # ---------- 状态控制（供 GUI 线程调用，线程安全） ----------

    def cancel(self) -> None:
        """请求取消当前下载（同时唤醒可能处于暂停中的下载线程）。"""
        self._cancel_event.set()
        self._pause_event.set()

    def pause(self) -> None:
        """请求软暂停：进度回调中阻塞下载线程，停止从网络拉取数据。"""
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    def _reset_state(self) -> None:
        self._cancel_event.clear()
        self._pause_event.set()
        self._tracked_files.clear()
        self._last_output = None

    # ---------- 信息提取 ----------

    def extract(self, url: str, cookie_opts: Optional[dict] = None,
                log_cb: Optional[Callable[[str], None]] = None,
                allow_playlist: bool = False,
                playlist: bool = False) -> dict:
        """提取视频信息（不下载），返回 yt-dlp 的 info dict。

        allow_playlist=True 时开启 ignoreerrors：
        用于 Instagram 单帖链接（/p/ /reel/ /tv/），这类链接可能被 yt-dlp
        识别为多图/多视频“合集”，其中纯图片条目会提取失败；开启
        ignoreerrors 后失败条目被跳过（置为 None），视频条目保留，
        便于后续 pick_playlist_video() 挑选。

        playlist=True 时关闭 noplaylist（允许展开播放列表/合集），
        用于 v2.0 的批量下载模式。
        """
        def run(opts: dict):
            if allow_playlist:
                opts['ignoreerrors'] = True
            if playlist:
                opts['noplaylist'] = False
            with yt_dlp.YoutubeDL(opts) as ydl:
                result = ydl.extract_info(url, download=False)
            if result is None:
                last_logger = getattr(self, '_last_logger', None)
                message = (last_logger.last_error if last_logger
                           else '') or '无法解析该链接'
                raise DownloadError(message)
            return result
        return self._with_browser_retry(
            run, cookie_opts, log_cb, url=url)

    @staticmethod
    def pick_playlist_video(info: dict):
        """从（可能含图片/失效条目的）合集里挑出第一个可下载的视频条目。

        返回 (entry_info_dict, index)，index 从 1 开始（对应 yt-dlp 的
        playlist_items 参数）；找不到返回 (None, None)。
        """
        entries = info.get('entries') or []
        for index, entry in enumerate(entries, start=1):
            if entry and entry.get('formats'):
                return entry, index
        return None, None

    def extract_instagram_raw(self, url: str,
                              cookie_opts: Optional[dict] = None,
                              log_cb: Optional[Callable[[str], None]] = None):
        """直接调用 yt-dlp 的 Instagram 提取器，返回帖子原始数据。

        与常规 extract_info 不同：这里绕过 yt-dlp 对“无视频格式条目”的
        检查（纯图片条目会被它判为错误），因此能拿到整帖所有条目的
        thumbnails（图片直链）与 video formats。单图帖会抛
        “no video in this post”，返回 None 交给上层走 /media/?size=l 兜底。
        """
        from yt_dlp.extractor.instagram import InstagramIE

        try:
            opts = self._base_opts(cookie_opts, None, log_cb)
            with yt_dlp.YoutubeDL(opts) as ydl:
                return InstagramIE(ydl).extract(url)
        except Exception as exc:
            if 'no video in this post' in str(exc).lower():
                return None
            raise

    def resolve_instagram_single_image(self, url: str,
                                       timeout: int = 30) -> ImageItem:
        """单图帖兜底：通过 /media/?size=l 接口拿到最大尺寸图片直链。"""
        shortcode = instagram_shortcode(url)
        if not shortcode:
            raise ValueError('无法识别 Instagram 帖子链接')
        target = f'https://www.instagram.com/p/{shortcode}/media/?size=l'
        resp = requests.get(
            target, headers={'User-Agent': _BROWSER_UA},
            allow_redirects=True, timeout=timeout)
        resp.raise_for_status()
        return ImageItem(id=shortcode, url=resp.url)

    def fetch_thumbnail(self, info: dict, timeout: int = 15) -> Optional[bytes]:
        """下载封面图字节流（失败返回 None，不阻塞主流程）。"""
        thumb_url = info.get('thumbnail') or ''
        if not thumb_url and info.get('thumbnails'):
            thumb_url = info['thumbnails'][-1].get('url', '')
        if not thumb_url:
            return None
        try:
            try:
                from curl_cffi import requests as curl_requests
                resp = curl_requests.get(
                    thumb_url, timeout=timeout, impersonate='chrome',
                    headers={'User-Agent': 'Mozilla/5.0'})
            except Exception:
                resp = requests.get(
                    thumb_url, timeout=timeout,
                    headers={'User-Agent': 'Mozilla/5.0'})
            resp.raise_for_status()
            return resp.content
        except Exception:
            return None

    def build_format_options(self, info: dict) -> List[FormatOption]:
        """根据 info['formats'] 生成界面格式清单。

        第 0 项固定为“最佳画质+最佳音质自动合并”（保证单文件 mp4 输出）；
        随后按高度从高到低列出指定分辨率（同样自动合并）；最后是仅音频 MP3。
        每项附带技术详情（分辨率/帧率/编码/预计大小），供“格式详情”展示。
        """
        options: List[FormatOption] = [
            FormatOption(
                '最佳画质（视频+音频自动合并为 MP4）',
                'bestvideo*+bestaudio/best',
                detail=self._format_detail(self._best_video_format(info))
                or '自动选择最高分辨率并合并最佳音质'),
        ]
        heights = sorted(
            {int(f.get('height')) for f in info.get('formats', [])
             if f.get('height')},
            reverse=True,
        )
        for height in heights:
            fmt = self._pick_format_for_height(info, height)
            quality = _QUALITY_NAMES.get(height)
            label = (f'{quality} / {height}p' if quality and quality != f'{height}p'
                     else f'{height}p')
            options.append(FormatOption(
                f'{label}（自动合并最佳音质）',
                f'bestvideo[height<={height}]+bestaudio/best[height<={height}]',
                height=height,
                detail=self._format_detail(fmt),
            ))
        options.append(FormatOption(
            '仅音频（MP3 192kbps）', 'bestaudio/best', kind='audio',
            detail='仅提取音轨，转码为 MP3 192kbps'))
        return options

    @staticmethod
    def _best_video_format(info: dict) -> dict:
        """从 formats 中挑分辨率最高（同高取高帧率）的视频格式。"""
        videos = [f for f in info.get('formats', [])
                  if f.get('height') and f.get('vcodec')
                  and f.get('vcodec') != 'none']
        if not videos:
            return {}
        return max(videos, key=lambda f: (
            int(f.get('height') or 0), int(f.get('fps') or 0)))

    @staticmethod
    def _pick_format_for_height(info: dict, height: int) -> dict:
        """在指定高度内挑一个典型格式（用于展示详情）。"""
        candidates = [
            f for f in info.get('formats', [])
            if int(f.get('height') or 0) == height
            and f.get('vcodec') and f.get('vcodec') != 'none']
        if not candidates:
            return {}
        return max(candidates, key=lambda f: (
            int(f.get('fps') or 0), int(f.get('filesize')
                                        or f.get('filesize_approx') or 0)))

    @staticmethod
    def _format_detail(fmt: dict) -> str:
        """把单个格式的元数据整理成一行技术详情。"""
        if not fmt:
            return ''
        parts = []
        width = fmt.get('width')
        height = fmt.get('height')
        if width and height:
            parts.append(f'{width}×{height}')
        fps = fmt.get('fps')
        if fps:
            parts.append(f'{int(fps)}fps')
        vcodec = fmt.get('vcodec')
        if vcodec and vcodec != 'none':
            parts.append(vcodec.upper())
        acodec = fmt.get('acodec')
        if acodec and acodec != 'none':
            parts.append(acodec.upper())
        size = fmt.get('filesize') or fmt.get('filesize_approx')
        if size:
            parts.append(f'约 {fmt_bytes(size)}')
        return ' · '.join(parts)

    # ---------- yt-dlp 参数构造 ----------

    def _base_opts(self, cookie_opts: Optional[dict] = None,
                   progress_cb: Optional[Callable[[dict], None]] = None,
                   log_cb: Optional[Callable[[str], None]] = None) -> dict:
        """构造 yt-dlp 基础参数（解析与下载共用）。"""
        opts = {
            # 单视频模式：不展开播放列表
            'noplaylist': True,
            # 日志通过 logger 转发到 GUI，控制台静音
            'quiet': True,
            'no_warnings': False,
            # 网络容错
            'socket_timeout': 20,
            'retries': 3,
            'fragment_retries': 3,
            'concurrent_fragment_downloads': 4,
            # 格式排序偏好（与 format 参数配合，见 build_format_options）
            'format_sort': list(DEFAULT_FORMAT_SORT),
            # 打包版优先使用 Windows 系统证书，并优先走 urllib 网络栈：
            # 避免个别机器上 certifi 缺失或 curl_cffi TLS 指纹被重置。
            'compat_opts': {'no-certifi'},
            # 合并输出为 mp4，确保视频+音频是单一文件
            'merge_output_format': 'mp4',
            'windowsfilenames': sys.platform == 'win32',
        }
        # 优先使用 curl_cffi 的浏览器指纹网络栈；它比 requests/urllib
        # 更稳定，也能避免后两者因证书路径问题产生的无意义报错。
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            opts['impersonate'] = ImpersonateTarget.from_str('chrome')
        except Exception:
            pass
        # 内置/静态 ffmpeg：打包时随程序附带，用户无需安装
        if self.ffmpeg_dir:
            opts['ffmpeg_location'] = self.ffmpeg_dir
        # 内置 JS 运行时：解开 YouTube 的签名/挑战（配合 yt-dlp-ejs 求解脚本）
        js_runtime = find_js_runtime()
        if js_runtime:
            opts['js_runtimes'] = {'deno': {}, 'node': {'path': js_runtime}}
        if cookie_opts:
            opts.update(cookie_opts)         # 例如 {'cookiefile': '...'}
        if log_cb:
            self._last_logger = _GuiLogger(log_cb)
            opts['logger'] = self._last_logger
        if progress_cb:
            opts['progress_hooks'] = [self._make_progress_hook(progress_cb)]
        return opts

    def _make_progress_hook(self, callback: Callable[[dict], None]):
        """构造 progress_hooks 回调：上报进度，并支持暂停与取消。

        暂停：在回调中阻塞下载线程（Event.wait），下载循环随之停顿，
        属于“软暂停”，恢复后继续拉取；
        取消：抛出来自 yt-dlp 的 DownloadCancelled 异常中断下载，
        并清理未完成的临时文件。
        """
        def hook(progress: dict) -> None:
            if not self._pause_event.wait(0.2):
                callback({'status': 'paused'})
                self._pause_event.wait()     # 暂停中，直到 resume()/cancel()
            if self._cancel_event.is_set():
                self._cleanup_tracked_files()
                raise DownloadCancelled('用户取消了下载')
            filename = progress.get('filename')
            if filename and filename not in self._tracked_files:
                self._tracked_files.append(filename)
            if progress.get('status') == 'finished':
                self._last_output = progress.get('filename')
            callback(progress)
        return hook

    # ---------- 下载 ----------

    def download(self, url: str, fmt_option: FormatOption, out_dir: str,
                 video_id: str, cookie_opts: Optional[dict] = None,
                 progress_cb: Optional[Callable[[dict], None]] = None,
                 log_cb: Optional[Callable[[str], None]] = None,
                 filename_template: str = DEFAULT_FILENAME_TEMPLATE,
                 playlist_index: Optional[int] = None) -> str:
        """执行下载；成功返回输出文件路径（找不到时返回输出目录）。

        playlist_index：Instagram 多图/多视频帖里选中的条目序号（从 1 起）。
        通过 yt-dlp 的 playlist_items 只下载该条目，并开启 ignoreerrors，
        避免同帖中其它纯图片条目把下载打断。
        """
        ensure_dir(out_dir)                   # 下载路径存在性检查 + 自动创建
        self._reset_state()

        def run(opts: dict) -> None:
            opts['format'] = fmt_option.fmt
            opts['outtmpl'] = {'default': os.path.join(out_dir, filename_template)}
            if playlist_index:
                opts['playlist_items'] = str(playlist_index)
                opts['ignoreerrors'] = True
            if fmt_option.kind == 'audio':
                # 仅音频：下载后用 ffmpeg 转成 MP3
                opts['postprocessors'] = [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }]
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])

        try:
            self._with_browser_retry(run, cookie_opts, log_cb,
                                     progress_cb=progress_cb, url=url)
        except DownloadCancelled:
            raise
        except Exception:
            # 失败/重试可能残留半成品，清理后把错误抛给上层
            self._cleanup_tracked_files()
            raise
        if self._cancel_event.is_set():
            self._cleanup_tracked_files()
            raise DownloadCancelled('用户取消了下载')
        return self._find_output(out_dir, video_id) or out_dir

    # ---------- 图片下载（Instagram） ----------

    def download_images(self, images: List[ImageItem], title: str,
                        out_dir: str,
                        progress_cb: Optional[Callable[[dict], None]] = None,
                        log_cb: Optional[Callable[[str], None]] = None) -> str:
        """把 Instagram 帖子的图片逐张下载到 out_dir；返回输出目录。

        直接走 HTTP 流式下载（不依赖 ffmpeg），支持暂停/取消，
        进度按“第 N / 共 M 张”上报。文件名带序号与条目短码，保证顺序。
        """
        ensure_dir(out_dir)                   # 下载路径存在性检查 + 自动创建
        if not images:
            raise ValueError('没有可下载的图片')
        prefix = _safe_filename(title or 'Instagram 帖子') or 'Instagram'
        total = len(images)
        succeeded = 0
        for index, image in enumerate(images, start=1):
            if not self._pause_event.wait(0.2):
                if progress_cb:
                    progress_cb({'status': 'paused'})
                self._pause_event.wait()      # 暂停中，直到 resume()/cancel()
            if self._cancel_event.is_set():
                raise DownloadCancelled('用户取消了下载')
            ext = _guess_image_ext(image.url)
            filename = f'{prefix} ({index:02d}) [{image.id}].{ext}'
            path = os.path.join(out_dir, filename)
            downloaded = False
            for attempt in range(3):          # 单张失败自动重试，最多 3 次
                if self._cancel_event.is_set():
                    raise DownloadCancelled('用户取消了下载')
                if log_cb and attempt == 0:
                    log_cb(f'正在下载图片 {index}/{total}：{filename}')
                elif log_cb and attempt > 0:
                    log_cb(f'图片 {index}/{total} 下载失败，自动重试第 {attempt} 次…')
                try:
                    resp = requests.get(
                        image.url, headers={
                            'User-Agent': _BROWSER_UA,
                            'Referer': 'https://www.instagram.com/',
                        }, stream=True, timeout=60)
                    try:
                        resp.raise_for_status()
                        with open(path, 'wb') as fh:
                            for chunk in resp.iter_content(
                                    chunk_size=64 * 1024):
                                fh.write(chunk)
                    finally:
                        resp.close()
                    downloaded = True
                    break
                except Exception as exc:      # 网络/CDN 临时错误
                    if log_cb:
                        log_cb(f'图片 {index}/{total} 下载失败：{exc}')
            if not downloaded:
                if log_cb:
                    log_cb(f'图片 {index}/{total} 多次重试仍失败，已跳过')
                continue
            succeeded += 1
            if progress_cb:
                progress_cb({
                    'status': 'images',
                    'current': index,
                    'total': total,
                })
        if succeeded == 0:
            raise RuntimeError('全部图片下载失败，请检查网络后重试')
        if log_cb and succeeded < total:
            log_cb(f'图片下载完成：成功 {succeeded}/{total}'
                   f'（{total - succeeded} 张失败已跳过）')
        return out_dir

    # ---------- 成品文件信息（v2.0：下载完成后 ffprobe 探测） ----------

    def probe_file(self, path: str) -> dict:
        """用内置 ffprobe 读取成品文件属性。

        返回：{path, exists, size, container, duration, width, height,
        fps, vcodec, acodec}；探测失败时缺失字段留空，不影响主流程。
        """
        result: dict = {'path': path, 'exists': False, 'size': 0}
        if not path or not os.path.isfile(path):
            return result
        result['exists'] = True
        result['size'] = os.path.getsize(path)
        if not self.ffmpeg_dir:
            return result
        probe = os.path.join(
            self.ffmpeg_dir,
            'ffprobe.exe' if sys.platform == 'win32' else 'ffprobe')
        if not os.path.isfile(probe):
            return result
        try:
            proc = subprocess.run(
                [probe, '-v', 'error', '-print_format', 'json',
                 '-show_format', '-show_streams', path],
                capture_output=True, timeout=30,
                encoding='utf-8', errors='replace',
                creationflags=0x08000000,   # CREATE_NO_WINDOW
            )
            data = json.loads(proc.stdout or '{}')
        except Exception:
            return result
        fmt = data.get('format') or {}
        result['container'] = fmt.get('format_name') or ''
        duration = fmt.get('duration')
        result['duration'] = float(duration) if duration else None
        video = next((s for s in data.get('streams', [])
                      if s.get('codec_type') == 'video'), None)
        audio = next((s for s in data.get('streams', [])
                      if s.get('codec_type') == 'audio'), None)
        if video:
            result['width'] = video.get('width')
            result['height'] = video.get('height')
            result['vcodec'] = video.get('codec_name') or ''
            fps = (video.get('avg_frame_rate') or '').split('/')
            if len(fps) == 2:
                try:
                    result['fps'] = round(
                        float(fps[0]) / float(fps[1]), 1) if float(fps[1]) else None
                except ValueError:
                    result['fps'] = None
        if audio:
            result['acodec'] = audio.get('codec_name') or ''
        return result

    # ---------- 失败诊断与 YouTube 兼容重试 ----------

    @classmethod
    def _is_auth_or_cookie_error(cls, exc: Exception) -> bool:
        """该错误是否与登录态/风控/cookies 读取有关。"""
        if isinstance(exc, DownloadCancelled):
            return False
        text = str(exc).lower()
        return (any(hint in text for hint in _AUTH_HINTS)
                or any(hint in text for hint in _COOKIE_READ_HINTS))

    @staticmethod
    def _diagnose_error(exc: Exception) -> str:
        """把底层错误翻译成一条可操作的中文诊断。"""
        text = str(exc).lower()
        if 'failed to decrypt' in text or 'dpapi' in text:
            return ('系统 Chrome/Edge 的 cookies 使用了加密保护，无法读取。'
                    '这不是你操作的问题，请改用“浏览器登录”或“粘贴导入”。')
        if 'could not copy' in text or 'cookies database' in text:
            return ('系统浏览器正在运行，cookies 数据库被锁定。'
                    '请改用“浏览器登录”或“粘贴导入”，不必反复关闭浏览器。')
        if 'fresh cookies' in text:
            return ('抖音要求新鲜 cookies：请用“浏览器登录”打开该视频，'
                    '播放 3~5 秒后再点“完成并导入”。')
        if 'sign in to confirm' in text or 'not a bot' in text:
            return ('YouTube 要求验证登录态：请确认内置浏览器里已登录，'
                    '并播放该视频几秒后重新导入 cookies。'
                    '若仍失败，通常是账号或网络被风控，可换账号/网络再试。')
        if 'po_token' in text or 'po token' in text:
            return ('YouTube 要求 PO Token。请更新到最新版软件；'
                    '若仍失败，说明该视频当前需要更严格的验证。')
        if 'login' in text or 'sign in' in text or 'member' in text:
            return '该内容需要登录或有观看权限，请用“浏览器登录”导入对应网站的账号 cookies。'
        return ''

    def retry_summary(self) -> str:
        """返回本次失败的诊断提示（不再罗列无用的浏览器扫描结果）。"""
        return '\n'.join(self._retry_notes)

    @staticmethod
    def _is_youtube_url(url: str) -> bool:
        try:
            host = (urlsplit(url or '').hostname or '').lower()
        except ValueError:
            return False
        return any(host == name or host.endswith('.' + name) for name in (
            'youtube.com', 'youtu.be', 'youtube-nocookie.com'))

    def _with_browser_retry(self, run, cookie_opts: Optional[dict],
                            log_cb: Optional[Callable[[str], None]],
                            progress_cb: Optional[Callable[[dict], None]] = None,
                            url: str = ''):
        """执行一次请求；失败时给出诊断，YouTube 再尝试备用播放器客户端。

        不再自动扫描 Chrome/Edge/Firefox 等系统浏览器：这些浏览器在
        Windows 上普遍无法读取（加密/锁定），自动扫描只会制造失败噪音。
        """
        self._retry_notes = []
        try:
            return run(self._base_opts(cookie_opts, progress_cb, log_cb))
        except DownloadCancelled:
            raise
        except Exception as exc:
            first_error = exc
            diagnosis = self._diagnose_error(exc)
            if diagnosis:
                self._retry_notes.append(diagnosis)
            text = str(exc).lower()
            if 'filenotfounderror' in text or 'no such file or directory' in text:
                try:
                    import tempfile
                    import traceback
                    trace_path = os.path.join(
                        tempfile.gettempdir(), 'swiftclip_error_trace.txt')
                    with open(trace_path, 'a', encoding='utf-8') as fh:
                        fh.write('\n--- FileNotFoundError ---\n')
                        traceback.print_exc(file=fh)
                except OSError:
                    pass
                if log_cb:
                    log_cb('检测到证书文件异常，启用兼容证书模式重试…')
                try:
                    opts = self._base_opts(cookie_opts, progress_cb, log_cb)
                    opts['nocheckcertificate'] = True
                    opts['compat_opts'] = set(opts.get('compat_opts', ())) | {
                        'prefer-legacy-http-handler'}
                    return run(opts)
                except DownloadCancelled:
                    raise
                except Exception as inner:
                    first_error = inner
                    inner_diagnosis = self._diagnose_error(inner)
                    if inner_diagnosis:
                        self._retry_notes.append(inner_diagnosis)
            if not (self._is_youtube_url(url)
                    and self._is_auth_or_cookie_error(first_error)):
                raise

        last_error = first_error
        for label, clients in YOUTUBE_RETRY_CLIENTS:
            if self._cancel_event.is_set():
                raise DownloadCancelled('用户取消了下载')
            if log_cb:
                log_cb(f'YouTube 兼容模式：改用 {label} 客户端重试…')
            try:
                opts = self._base_opts(cookie_opts, progress_cb, log_cb)
                opts['extractor_args'] = {
                    'youtube': {'player_client': list(clients)}}
                result = run(opts)
                if log_cb:
                    log_cb(f'YouTube 兼容模式：{label} 客户端解析成功')
                return result
            except DownloadCancelled:
                raise
            except Exception as exc:
                last_error = exc
                continue
        raise last_error

    # ---------- 内部工具 ----------

    def _find_output(self, out_dir: str, video_id: str) -> Optional[str]:
        """在输出目录中定位本次下载的文件（按文件名中的 [id] 匹配）。"""
        try:
            names = [
                n for n in os.listdir(out_dir)
                if f'[{video_id}]' in n and not n.endswith('.part')
            ]
        except OSError:
            return None
        if not names:
            return None
        names.sort(
            key=lambda n: os.path.getmtime(os.path.join(out_dir, n)),
            reverse=True)
        return os.path.join(out_dir, names[0])

    def _cleanup_tracked_files(self) -> None:
        """取消下载后清理残留的 .part / 半成品文件。"""
        for path in list(self._tracked_files):
            for candidate in (path, path + '.part'):
                try:
                    if candidate and os.path.isfile(candidate):
                        os.remove(candidate)
                except OSError:
                    pass
        self._tracked_files.clear()
