# -*- coding: utf-8 -*-
"""
main.py —— 视频下载器程序入口（基于 yt-dlp + PyQt5）。

运行：python main.py
打包：pyinstaller build.spec --noconfirm（详见 README.md）
"""

import sys


def _prepare_ca_bundle() -> None:
    """修复打包版找不到 certifi CA 文件的问题。

    某些 PyInstaller 环境里 certifi.where() 会指向不存在的路径，
    导致 requests/urllib 的所有 HTTPS 请求报 FileNotFoundError。
    这里在导入 yt-dlp 之前把 certifi 指向随程序打包的 cacert.pem。
    """
    import os
    import tempfile
    try:
        import certifi
    except Exception:
        return
    where = certifi.where()
    candidates = []
    bundle = getattr(sys, '_MEIPASS', '')
    if bundle:
        candidates.append(os.path.join(bundle, 'certifi', 'cacert.pem'))
    candidates.append(os.path.join(
        os.path.dirname(sys.executable), '_internal', 'certifi', 'cacert.pem'))
    candidates.append(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'certifi', 'cacert.pem'))
    for path in candidates:
        if path and os.path.isfile(path):
            certifi.where = lambda: path
            os.environ['REQUESTS_CA_BUNDLE'] = path
            os.environ['SSL_CERT_FILE'] = path
            try:
                diag = os.path.join(tempfile.gettempdir(), 'swiftclip_ca_diag.txt')
                with open(diag, 'w', encoding='utf-8') as fh:
                    fh.write(f'original={where}\nusing={path}\n')
            except OSError:
                pass
            return


_prepare_ca_bundle()

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from app.gui.main_window import MainWindow


def main() -> int:
    # 高分屏适配（必须在创建 QApplication 之前设置）
    try:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    except AttributeError:
        pass

    app = QApplication(sys.argv)
    app.setApplicationName('VideoDownloader')       # 内部标识（数据目录等保持稳定）
    app.setApplicationDisplayName('速影 SwiftClip')  # 用户可见名称（任务栏/关于等）
    app.setOrganizationName('SwiftClip')

    window = MainWindow()
    window.show()
    return app.exec_()


if __name__ == '__main__':
    sys.exit(main())
