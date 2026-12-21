# -*- coding: utf-8 -*-
"""
utils.py —— 通用工具：URL 提取/规范化、平台识别、路径与格式化辅助。

注意：凡是涉及网络请求的函数（expand_short_url / normalize_url），
都必须在后台线程中调用，不能阻塞 GUI 主线程。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from typing import Optional

import requests

# 各平台 URL 特征（仅用于信息展示，不影响 yt-dlp 的实际解析）
_PLATFORM_PATTERNS = [
    ('douyin', re.compile(
        r'(?:^|[/.])(?:www\.)?(?:v\.)?douyin\.com|(?:^|[/.])iesdouyin\.com',
        re.I)),
    ('youtube', re.compile(
        r'(?:^|[/.])(?:www\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com)',
        re.I)),
    ('bilibili', re.compile(
        r'(?:^|[/.])(?:www\.)?(?:bilibili\.com|b23\.tv)', re.I)),
    ('tiktok', re.compile(r'(?:^|[/.])(?:www\.)?tiktok\.com', re.I)),
    ('kuaishou', re.compile(r'(?:^|[/.])(?:www\.)?kuaishou\.com', re.I)),
    ('weibo', re.compile(r'(?:^|[/.])(?:www\.)?weibo\.(?:com|cn)', re.I)),
    ('xigua', re.compile(r'(?:^|[/.])(?:www\.)?ixigua\.com', re.I)),
    ('twitter', re.compile(
        r'(?:^|[/.])(?:www\.)?(?:twitter\.com|x\.com)', re.I)),
    ('instagram', re.compile(r'(?:^|[/.])(?:www\.)?instagram\.com', re.I)),
    ('weverse', re.compile(
        r'(?:^|[/.])(?:www\.|m\.)?weverse\.io', re.I)),
]

PLATFORM_NAMES = {
    'douyin': '抖音',
    'youtube': 'YouTube',
    'bilibili': '哔哩哔哩',
    'tiktok': 'TikTok',
    'kuaishou': '快手',
    'weibo': '微博',
    'xigua': '西瓜视频',
    'twitter': 'X / Twitter',
    'instagram': 'Instagram',
    'weverse': 'Weverse',
    'other': '其他网站',
}

# 同一站点常见的不同域名（cookies 域名匹配用，避免 youtu.be 之类误判）
DOMAIN_ALIASES = {
    'youtube.com': {'youtube.com', 'youtu.be', 'youtube-nocookie.com'},
    'bilibili.com': {'bilibili.com', 'b23.tv'},
    'douyin.com': {'douyin.com', 'iesdouyin.com'},
    'twitter.com': {'twitter.com', 'x.com'},
    'instagram.com': {'instagram.com', 'instagr.am'},
    'weverse.io': {'weverse.io'},
}

# 浏览器中文展示名（其余浏览器直接显示原名）
BROWSER_LABELS = {
    'chrome': 'Chrome',
    'edge': 'Edge',
    'firefox': 'Firefox',
    'chromium': 'Chromium',
    'brave': 'Brave',
    'opera': 'Opera',
    'vivaldi': 'Vivaldi',
    'whale': 'Whale',
    'safari': 'Safari',
}

# 浏览器名 → 对应进程名（Windows）
_BROWSER_PROCESSES = [
    ('chrome', 'chrome'),
    ('edge', 'msedge'),
    ('firefox', 'firefox'),
    ('brave', 'brave'),
    ('chromium', 'chromium'),
    ('opera', 'opera'),
    ('vivaldi', 'vivaldi'),
    ('whale', 'whale'),
]

_URL_RE = re.compile(r'https?://\S+', re.I)
_DOUYIN_SHORT_RE = re.compile(r'^https?://v\.douyin\.com/', re.I)
_IESDOUYIN_SHARE_RE = re.compile(
    r'https?://(?:www\.)?iesdouyin\.com/share/video/(?P<id>\d+)', re.I)
_INSTAGRAM_POST_RE = re.compile(
    r'^https?://(?:www\.)?instagram\.com(?:/[^/?#]+)?'
    r'/(?:p|tv|reels?)/[^/?#]+', re.I)
_TRAILING_CHARS = '.,;:!?，。；！？)]}》' + '\"\'\u201d\u2019'

_SITES_CACHE = None
_SITES_LOCK = threading.Lock()

def list_supported_sites() -> list:
    """返回当前 yt-dlp 支持的全部站点提取器名称（去重、排序，带缓存）。

    首次调用需要扫描 yt-dlp 的提取器（约 1~2 秒），应在后台线程执行；
    “支持 1000+ 网站”中的数量即以此清单为准。
    """
    global _SITES_CACHE
    with _SITES_LOCK:
        if _SITES_CACHE is None:
            from yt_dlp.extractor import gen_extractors
            _SITES_CACHE = sorted(
                {e.IE_NAME for e in gen_extractors() if e.IE_NAME})
        return list(_SITES_CACHE)


def extract_url(text: str) -> Optional[str]:
    """从任意文本（包括抖音分享口令）中提取第一个 http(s) 链接。"""
    match = _URL_RE.search(text or '')
    if not match:
        return None
    return match.group(0).rstrip(_TRAILING_CHARS)


def detect_platform(url: str) -> str:
    """根据 URL 域名识别平台，用于信息展示。"""
    for name, pattern in _PLATFORM_PATTERNS:
        if pattern.search(url or ''):
            return name
    return 'other'


def is_instagram_post_url(url: str) -> bool:
    """判断是否为 Instagram 单帖链接（/p/、/reel/、/reels/、/tv/）。

    多图/多视频帖会被 yt-dlp 提取成 playlist；只有单帖链接才允许
    在解析阶段“挑第一个视频条目”，用户主页/标签等真实合集仍拒绝。
    """
    return bool(_INSTAGRAM_POST_RE.match(url or ''))


def instagram_shortcode(url: str) -> Optional[str]:
    """从 Instagram 单帖链接中取出短码（用于 /media/?size=l 等兜底接口）。"""
    match = _INSTAGRAM_POST_RE.match(url or '')
    if not match:
        return None
    return match.group(0).rstrip('/').rsplit('/', 1)[-1]


def instagram_thumb_size(url: str) -> int:
    """从 Instagram 图片 URL 的 s{宽}x{高} 标记解析宽度，用于挑选最大尺寸候选。"""
    match = re.search(r's(\d+)x\d+', url or '')
    return int(match.group(1)) if match else 0


def expand_short_url(url: str, timeout: int = 15) -> str:
    """展开 v.douyin.com 短链，得到重定向后的完整视频页 URL。

    抖音短链服务会 302 跳转到 www.douyin.com/video/<id>，
    展开后才能被 yt-dlp 的 DouyinIE 正确识别。
    """
    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/126.0.0.0 Safari/537.36'),
    }
    response = requests.get(
        url, headers=headers, allow_redirects=True, stream=True, timeout=timeout)
    try:
        response.raise_for_status()
        return response.url
    finally:
        response.close()


def _canonicalize_douyin(url: str) -> str:
    """把 iesdouyin.com/share/video/<id> 规整为 douyin.com/video/<id>。"""
    match = _IESDOUYIN_SHARE_RE.match(url)
    if match:
        return f'https://www.douyin.com/video/{match.group("id")}'
    return url


def normalize_url(text: str) -> str:
    """把用户输入规范化为可交给 yt-dlp 的最终链接。

    - 从分享口令文本中提取 URL；
    - 抖音 v.douyin.com 短链展开为完整链接；
    - iesdouyin.com 分享链接规整为 douyin.com/video/<id>。
    """
    url = extract_url(text)
    if not url:
        raise ValueError('未检测到有效的 http(s) 链接，请检查输入内容')
    if _DOUYIN_SHORT_RE.match(url):
        try:
            url = expand_short_url(url)
        except Exception:
            # 展开失败（如短链已失效）时保留原链接，交给 yt-dlp 再试
            pass
    return _canonicalize_douyin(url)


def ensure_dir(path: str) -> str:
    """检查目录是否存在，不存在则递归创建；返回绝对路径。"""
    os.makedirs(path, exist_ok=True)
    return os.path.abspath(path)


def app_data_dir() -> str:
    """跨平台的应用数据目录（存放 cookies 等配置）。"""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    elif sys.platform == 'darwin':
        base = os.path.expanduser('~/Library/Application Support')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'VideoDownloader')


def default_download_dir() -> str:
    """默认下载目录：用户“下载”目录下的 VideoDownloader 子目录。"""
    return os.path.join(os.path.expanduser('~'), 'Downloads', 'VideoDownloader')


def find_ffmpeg_dir() -> Optional[str]:
    """按优先级查找 ffmpeg 所在目录（目录内需同时含 ffmpeg 与 ffprobe）。

    1) PyInstaller 打包后：sys._MEIPASS/ffmpeg/bin（随 exe 内置）
    2) 开发模式：项目根目录下的 ffmpeg/bin
    3) 系统 PATH 中的 ffmpeg
    """
    candidates = []
    bundle_root = getattr(sys, '_MEIPASS', None)
    if bundle_root:
        candidates.append(os.path.join(bundle_root, 'ffmpeg', 'bin'))
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(project_root, 'ffmpeg', 'bin'))
    for directory in candidates:
        if _is_ffmpeg_dir(directory):
            return directory
    found = shutil.which('ffmpeg')
    if found:
        return os.path.dirname(found)
    return None


def find_js_runtime() -> Optional[str]:
    """返回可用的 JavaScript 运行时（node.exe）绝对路径，供 yt-dlp 解算签名。

    优先级：打包内置 js/bin/node.exe → 项目 js/bin/node.exe → 系统 PATH。
    YouTube 的视频格式需要 JS 运行时解开签名/挑战（nsig），
    否则 yt-dlp 只返回图片格式（“Only images are available”）。
    """
    candidates = []
    bundle_root = getattr(sys, '_MEIPASS', None)
    if bundle_root:
        candidates.append(os.path.join(bundle_root, 'js', 'bin', 'node.exe'))
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(project_root, 'js', 'bin', 'node.exe'))
    for path in candidates:
        if os.path.isfile(path):
            return path
    for name in ('node.exe' if sys.platform == 'win32' else 'node', 'deno'):
        found = shutil.which(name)
        if found:
            return found
    return None


def _is_ffmpeg_dir(directory: str) -> bool:
    exe_name = 'ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg'
    probe_name = 'ffprobe.exe' if sys.platform == 'win32' else 'ffprobe'
    return (
        os.path.isfile(os.path.join(directory, exe_name))
        and os.path.isfile(os.path.join(directory, probe_name))
    )


def fmt_duration(seconds) -> str:
    """把秒数格式化为 时:分:秒 / 分:秒。"""
    if not seconds:
        return '未知'
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f'{hours}:{minutes:02d}:{secs:02d}' if hours else f'{minutes}:{secs:02d}'


def fmt_bytes(num) -> str:
    """字节数 → 人类可读大小。"""
    try:
        num = float(num)
    except (TypeError, ValueError):
        return '未知'
    if num <= 0:
        return '0 B'
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    for unit in units:
        if num < 1024 or unit == units[-1]:
            return f'{num:.1f} {unit}' if unit != 'B' else f'{int(num)} B'
        num /= 1024.0
    return f'{num:.1f} TB'


def fmt_speed(bytes_per_sec) -> str:
    return f'{fmt_bytes(bytes_per_sec)}/s' if bytes_per_sec else '未知'


def friendly_error(exc: Exception) -> str:
    """把底层异常翻译成用户友好的中文提示（日志仍保留原始异常信息）。"""
    message = str(exc) or exc.__class__.__name__
    text = message.lower()
    if isinstance(exc, ValueError):
        return message
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return f'网络连接失败，请检查网络后重试：{message}'
    if 'unsupported url' in text or 'not a valid url' in text or 'invalid url' in text:
        return f'链接无效或该网站暂不支持：{message}'
    if 'fresh cookies' in text:
        return ('抖音要求较新的 cookies（不一定需要登录）。请先在浏览器中打开该视频一次，'
                '再导出 cookies 导入本软件后重试：' + message)
    if any(word in text for word in ('drm', 'widevine', 'playready',
                                     'encrypted media')):
        return ('该内容受 DRM/版权保护，本软件不支持下载付费或加密内容：'
                + message)
    if 'weverse' in text and any(word in text for word in (
            'membership', 'paid', 'purchase', 'not available', 'forbidden')):
        return ('该 Weverse 内容不是免费公开内容（可能需要会员/购买/登录），'
                '本软件只支持免费公开视频和直播：' + message)
    if 'no video in this post' in text:
        return ('该 Instagram 帖子里没有任何视频（可能只有图片），无法下载：' + message)
    if 'only images are available' in text:
        return ('该链接只提供图片格式，没有可下载的视频（常见于风控后的 YouTube）：'
                '请在“Cookies”处选择已登录的浏览器自动读取，或“粘贴导入”cookies 后重试：'
                + message)
    if 'not a bot' in text or 'sign in to confirm' in text:
        return ('网站检测到机器人访问（多为 YouTube 风控）：可在“Cookies”处'
                '选择已登录的浏览器自动读取登录态，或“粘贴导入”cookies 后重试：'
                + message)
    if 'failed to decrypt' in text or 'dpapi' in text:
        return ('无法解密浏览器 cookies：新版 Chrome/Edge 对 cookies 启用了'
                '加密保护（App-Bound Encryption），自动读取会失败；'
                '请改用“粘贴导入”或 Firefox：' + message)
    if ('cookie' in text and ('browser' in text or 'database' in text
                              or 'keyring' in text)):
        if 'could not copy' in text:
            return ('浏览器正在运行导致 cookies 数据库被锁定：'
                    '请先关闭该浏览器（或改用 Firefox / “粘贴导入”）后重试：'
                    + message)
        return ('读取浏览器 cookies 失败（请先关闭该浏览器或改用其它浏览器，'
                '也可用“导入文件”方式）：' + message)
    if 'ffmpeg' in text or 'ffprobe' in text or 'postprocessing' in text:
        return ('缺少 ffmpeg 组件或音视频合并失败。请使用打包版（已内置 ffmpeg），'
                '或将 ffmpeg.exe/ffprobe.exe 放入 ffmpeg/bin：' + message)
    if 'cookie' in text:
        return f'cookies 无效或已过期，请重新导出并导入：{message}'
    if 'login' in text or 'log in' in text or 'sign in' in text or 'member' in text:
        return ('该视频需要登录/会员权限：可在“Cookies”处选择已登录的浏览器'
                '自动读取登录态，或导入 cookies 文件后再试：' + message)
    if 'timed out' in text or 'timeout' in text:
        return f'请求超时，请稍后重试：{message}'
    if 'http error 403' in text or 'http error 404' in text:
        return f'访问被拒绝或内容不存在（可尝试导入 cookies）：{message}'
    if ('no video formats' in text or 'requested format is not available' in text
            or 'requested format not available' in text):
        return ('未找到可下载的格式（可能是网站风控限制了格式，如 YouTube）：'
                '可在“Cookies”处选择已登录的浏览器自动读取，'
                '或“粘贴导入”cookies 后重试：' + message)
    return f'操作失败：{message}'


def get_running_browsers() -> list:
    """返回当前正在运行的浏览器名列表（Windows 用 tasklist 检测）。

    用途：Chromium 系浏览器运行时会把 cookies 数据库锁定，
    导致 yt-dlp 无法读取（issue #7271）；提前告知用户可减少困惑。
    """
    if sys.platform != 'win32':
        return []
    try:
        output = subprocess.run(
            ['tasklist', '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=10,
            creationflags=0x08000000,   # CREATE_NO_WINDOW：避免弹出控制台
        ).stdout.lower()
    except Exception:
        return []
    return [name for name, proc in _BROWSER_PROCESSES if f'{proc}.exe' in output]
