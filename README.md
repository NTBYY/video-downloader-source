# 速影 SwiftClip

速影 SwiftClip 是一个面向 Windows 10/11 的桌面视频与图片下载工具，基于 Python、PyQt5 和 yt-dlp 构建。当前公开源码版本为 **v2.1.2**，完全免费，不包含激活、付费或联网授权校验。

> 本项目仅用于下载免费、公开、可直接观看的内容，不提供 DRM、会员或付费内容的绕过。

## 主要功能

- 解析网页视频链接并选择分辨率、编码或仅音频
- 最佳画质视频与音频自动合并为单个 MP4
- 下载进度、速度、剩余时间、暂停、继续与取消
- 播放列表和合集批量下载，队列持久化并支持重启续传
- 本地下载统计，可选同步到用户自己的 GitHub 私有仓库
- 下载完成后通过 ffprobe 展示分辨率、编码、时长和文件大小
- Cookies 粘贴导入、文件导入、主动选择浏览器读取，以及内置浏览器登录
- 内置 ffmpeg、ffprobe 和 Node.js 运行时，打包版无需额外安装依赖
- 支持 YouTube、哔哩哔哩、抖音、Instagram、X/Twitter、Weverse 等 yt-dlp 可处理的站点
- 完整支持站点清单见 [SUPPORTED_SITES.txt](SUPPORTED_SITES.txt)

## 下载安装包

公开安装包发布在：

<https://github.com/NTBYY/video-downloader/releases>

安装包未做代码签名，Windows 可能提示“未知发布者”。请确认下载来源后选择“更多信息 -> 仍要运行”。

## 从源码运行

环境要求：Windows 10/11、Python 3.9 或更高版本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\fetch_ffmpeg.py
.\.venv\Scripts\python.exe tools\fetch_js_runtime.py
.\.venv\Scripts\python.exe main.py
```

也可以双击 `启动软件.bat`。

## Cookies 使用方式

软件提供三种方式：

1. **内置浏览器登录**：在软件中打开独立浏览器窗口，登录目标网站后自动抓取 cookies。
2. **粘贴导入**：粘贴 Netscape `cookies.txt` 或 JSON 内容，软件会转换并保存到本地应用数据目录。
3. **读取浏览器或导入文件**：在界面中主动选择浏览器，或导入已有 cookies 文件。

程序不会在后台自动扫描所有系统浏览器。Chrome/Edge 的 cookies 加密或数据库锁定可能导致读取失败，此时优先使用内置浏览器登录或粘贴导入。

## 打包

先准备运行时文件：

```powershell
.\.venv\Scripts\python.exe tools\fetch_ffmpeg.py
.\.venv\Scripts\python.exe tools\fetch_js_runtime.py
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
```

生成 PyInstaller 目录版：

```powershell
.\.venv\Scripts\python.exe -m PyInstaller build.spec --noconfirm --distpath outputs\dist-v2
```

安装 Inno Setup 6 后生成安装包：

```powershell
iscc installer.iss
```

`tools\update_build.ps1` 提供了一步构建脚本；若本机已安装 Inno Setup 6，它会自动定位 `ISCC.exe`。安装包输出到 `outputs\installer\`。

## 项目结构

```text
video-downloader/
├── main.py
├── app/
│   ├── browser_login.py
│   ├── cookies_manager.py
│   ├── downloader.py
│   ├── queue.py
│   ├── stats.py
│   ├── utils.py
│   └── gui/
├── tools/
│   ├── fetch_ffmpeg.py
│   ├── fetch_js_runtime.py
│   ├── generate_site_list.py
│   ├── make_icon.py
│   ├── test_download.py
│   └── update_build.ps1
├── build.spec
├── installer.iss
├── requirements.txt
├── requirements-build.txt
└── release_notes_v2.1.2.md
```

## 版本说明

当前版本变化见 [release_notes_v2.1.2.md](release_notes_v2.1.2.md)。

## 使用边界

- 只处理免费、公开、可直接观看的内容
- 不实现 DRM、会员权限、付费内容或其他访问控制的绕过
- 请遵守目标网站服务条款和所在地法律法规
- 不要使用本项目下载或传播侵权内容

## 许可证

本项目采用 [MIT License](LICENSE)。
