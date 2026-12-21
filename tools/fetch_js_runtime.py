# -*- coding: utf-8 -*-
"""
fetch_js_runtime.py —— 构建用脚本：下载 Node.js（Windows x64）并解压
node.exe 到项目 js/bin 目录。

yt-dlp 需要 JavaScript 运行时来解开 YouTube 的签名/挑战（nsig），
否则 YouTube 只返回图片格式。打包时 node.exe 会随程序内置，
最终用户无需安装任何东西。

用法：python tools/fetch_js_runtime.py
"""

import io
import os
import sys
import urllib.request
import zipfile

# Node.js v22 LTS（满足 yt-dlp 对 node>=22 的要求）
NODE_URL = ('https://nodejs.org/dist/v22.17.0/'
            'node-v22.17.0-win-x64.zip')


def main() -> int:
    if sys.platform != 'win32':
        print('该脚本目前仅支持 Windows（也可手动把 node.exe 放入 js/bin/）。')
        return 1

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dest_dir = os.path.join(project_root, 'js', 'bin')
    os.makedirs(dest_dir, exist_ok=True)

    print(f'正在下载：{NODE_URL}')
    with urllib.request.urlopen(NODE_URL, timeout=600) as response:
        data = response.read()
    print(f'下载完成（{len(data) / 1024 / 1024:.1f} MB），正在解压 node.exe …')

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if os.path.basename(name) == 'node.exe':
                target = os.path.join(dest_dir, 'node.exe')
                with archive.open(name) as src, open(target, 'wb') as dst:
                    dst.write(src.read())
                print(f'已写入：{target}')
                break

    print('完成。现在可以执行：pyinstaller build.spec --noconfirm')
    return 0


if __name__ == '__main__':
    sys.exit(main())
