# -*- coding: utf-8 -*-
"""下载功能冒烟测试：解析 -> 选格式 -> 下载 -> ffmpeg 合并 -> ffprobe 校验。

用法：
    python tools/test_download.py [URL] [--out-dir DIR] [--fmt 'worst']
    URL 缺省时使用 B 站公开测试视频。
"""

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.downloader import Downloader  # noqa: E402

DEFAULT_URL = 'https://www.bilibili.com/video/BV1xx411c7mD'


def main() -> int:
    ap = argparse.ArgumentParser(description='视频下载冒烟测试')
    ap.add_argument('url', nargs='?', default=DEFAULT_URL)
    ap.add_argument('--out-dir', default='test_downloads')
    ap.add_argument('--fmt', default=None,
                    help='直接指定 yt-dlp 格式串（如 worst/best），缺省自动选最小分辨率')
    args = ap.parse_args()

    dl = Downloader()
    print(f'==> 解析: {args.url}')
    info = dl.extract(args.url, log_cb=lambda m: print('   [log]', m))

    title = info.get('title') or '(无标题)'
    print(f'==> 标题: {title}')
    print(f'    作者: {info.get("uploader")}  时长: {info.get("duration")}s  平台: {info.get("extractor_key")}')

    fmt_options = dl.build_format_options(info)
    if not fmt_options:
        print('!! 未生成任何格式选项', file=sys.stderr)
        return 1

    if args.fmt:
        from app.downloader import FormatOption
        fmt_opt = FormatOption(label=f'自定义 {args.fmt}', fmt=args.fmt)
    else:
        videos = [o for o in fmt_options if o.kind == 'video']
        fmt_opt = min(videos, key=lambda o: (o.height or 9999))
        print(f'==> 选中最小分辨率格式: {fmt_opt.label} ({fmt_opt.fmt})')

    def on_progress(p: dict) -> None:
        if p.get('status') == 'downloading':
            pct = p.get('_percent_str', '').strip()
            print(f'\r    进度: {pct}', end='', flush=True)
        elif p.get('status') == 'finished':
            print('\r    下载完成，合并中...            ')

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    print(f'==> 下载到: {out_dir}')
    result = dl.download(args.url, fmt_opt, out_dir,
                         video_id=info.get('id', ''),
                         progress_cb=on_progress,
                         log_cb=lambda m: print('   [log]', m))
    print(f'==> 输出: {result}')

    # ffprobe 校验文件完整性
    files = [os.path.join(out_dir, f) for f in os.listdir(out_dir)]
    files = [f for f in files if os.path.isfile(f) and not f.endswith(('.part', '.ytdl'))]
    if not files:
        print('!! 未找到输出文件', file=sys.stderr)
        return 1
    ffprobe = os.path.join(dl.ffmpeg_dir, 'ffprobe.exe')
    for f in files:
        print(f'==> 校验: {os.path.basename(f)} ({os.path.getsize(f) / 1e6:.1f} MB)')
        r = subprocess.run(
            [ffprobe, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1', f],
            capture_output=True, text=True,
        )
        print('   duration:', (r.stdout or r.stderr).strip() or '读取失败')
    print('==> 测试完成')
    return 0


if __name__ == '__main__':
    sys.exit(main())
