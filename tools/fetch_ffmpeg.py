# -*- coding: utf-8 -*-
"""
fetch_ffmpeg.py —— 构建用脚本：下载 Windows 静态版 ffmpeg 并解压
ffmpeg.exe / ffprobe.exe 到项目 ffmpeg/bin 目录。

仅打包/开发机的构建步骤需要执行（需要联网）；最终用户不需要。
用法：python tools/fetch_ffmpeg.py
"""

import io
import os
import sys
import urllib.request
import zipfile

# gyan.dev 提供的 Windows 静态构建（release essentials，含 ffmpeg/ffprobe）
FFMPEG_URL = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'


def main() -> int:
    if sys.platform != 'win32':
        print('该脚本目前仅支持 Windows（gyan.dev 仅提供 Windows 静态构建）。'
              '其它平台请自行安装 ffmpeg/ffprobe 后放入 ffmpeg/bin/。')
        return 1

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dest_dir = os.path.join(project_root, 'ffmpeg', 'bin')
    os.makedirs(dest_dir, exist_ok=True)

    print(f'正在下载：{FFMPEG_URL}')
    with urllib.request.urlopen(FFMPEG_URL, timeout=600) as response:
        data = response.read()
    print(f'下载完成（{len(data) / 1024 / 1024:.1f} MB），正在解压 ffmpeg/ffprobe …')

    wanted = {'ffmpeg.exe', 'ffprobe.exe'}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if os.path.basename(name) in wanted:
                target = os.path.join(dest_dir, os.path.basename(name))
                with archive.open(name) as src, open(target, 'wb') as dst:
                    dst.write(src.read())
                print(f'已写入：{target}')

    print('完成。现在可以执行：pyinstaller build.spec --noconfirm')
    return 0


if __name__ == '__main__':
    sys.exit(main())
