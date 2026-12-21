# -*- coding: utf-8 -*-
"""生成“支持的网站列表”文件（基于当前 yt-dlp 版本的真实提取器清单）。

用法：
    python tools/generate_site_list.py [输出路径]
默认输出到项目根目录的 SUPPORTED_SITES.txt 与 outputs/支持的网站列表.txt。
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict

from yt_dlp.extractor import gen_extractors


def collect() -> list:
    """返回去重、排序后的提取器名称（IE_NAME）。"""
    names = sorted({e.IE_NAME for e in gen_extractors() if e.IE_NAME})
    return names


def write_txt(path: str, names: list, version: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(f'# 视频下载器支持的网站列表\n')
        fh.write(f'# 共 {len(names)} 个站点/频道（基于 yt-dlp {version}）\n')
        fh.write('#' + '-' * 60 + '\n\n')
        for name in names:
            fh.write(name + '\n')


def main() -> None:
    import yt_dlp

    version = getattr(yt_dlp.version, '__version__', '?')
    names = collect()
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    targets = [
        sys.argv[1] if len(sys.argv) > 1 else None,
        os.path.join(project_root, 'SUPPORTED_SITES.txt'),
        os.path.join(project_root, 'outputs', '支持的网站列表.txt'),
    ]
    for target in dict.fromkeys(t for t in targets if t):
        write_txt(target, names, version)
        print(f'已生成：{target}（{len(names)} 项）')


if __name__ == '__main__':
    main()
