# -*- mode: python ; coding: utf-8 -*-
"""
build.spec —— PyInstaller 打包配置。

将 yt-dlp、PyQt5、requests 等依赖与静态 ffmpeg/ffprobe 一并打入程序，
实现“开箱即用”：最终用户无需安装 Python、ffmpeg 或任何第三方组件。

用法（Windows，先执行 python tools/fetch_ffmpeg.py 下载 ffmpeg）：
    pyinstaller build.spec --noconfirm

产物（onemanifest 单目录版，整体分发即可）：
    dist/VideoDownloader/VideoDownloader.exe
"""

from PyInstaller.building.build_main import Analysis, COLLECT, EXE, PYZ
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# 静态 ffmpeg（与 ffprobe 一起内置），路径相对于项目根目录。
# Downloader 会通过 sys._MEIPASS/ffmpeg/bin 自动找到它们（见 app/utils.py）。
FFMPEG_BINARIES = [
    ('ffmpeg/bin/ffmpeg.exe', 'ffmpeg/bin'),
    ('ffmpeg/bin/ffprobe.exe', 'ffmpeg/bin'),
]

# 内置 Node.js 运行时：yt-dlp 需要它解开 YouTube 的签名/挑战（nsig）。
# Downloader 会通过 sys._MEIPASS/js/bin/node.exe 自动找到（见 app/utils.py）。
JS_BINARIES = [
    ('js/bin/node.exe', 'js/bin'),
]

# yt-dlp-ejs：YouTube 挑战求解脚本（.js 数据文件），随程序一并打包
EJS_DATAS = collect_data_files('yt_dlp_ejs')
EJS_HIDDEN_IMPORTS = collect_submodules('yt_dlp_ejs')

# curl_cffi：yt-dlp 用它做浏览器指纹“伪装”（impersonate），
# Instagram / YouTube 等站点的反爬校验依赖它；随程序一并打包。
CURL_HIDDEN_IMPORTS = collect_submodules('curl_cffi')
CURL_DATAS = collect_data_files('curl_cffi')

# certifi CA 证书：显式收集，避免打包后 HTTPS 请求找不到证书文件。
CERTIFI_DATAS = collect_data_files('certifi')

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=FFMPEG_BINARIES + JS_BINARIES,
    datas=EJS_DATAS + CURL_DATAS + CERTIFI_DATAS,
    hiddenimports=EJS_HIDDEN_IMPORTS + CURL_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='VideoDownloader',
    icon='app.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,               # 未安装 UPX 时避免报错
    console=False,           # GUI 程序：不显示控制台窗口
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name='VideoDownloader',
)
