# -*- coding: utf-8 -*-
"""生成“速影 SwiftClip”应用图标。

风格（已确认方案 A）：科技蓝渐变 + “播放键 × 下载箭头”融合，
圆角方形，专业稳重。产物：
  - app.ico   多尺寸（16/24/32/48/64/128/256/512，PNG 压缩，Vista+ 兼容）
  - app.png   512×512（供下载页/README 使用）

用法：python tools/make_icon.py
"""

from __future__ import annotations

import io
import os
import struct
import sys

from PyQt5.QtCore import QBuffer, QIODevice, QPoint, Qt
from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter, QPolygon
from PyQt5.QtWidgets import QApplication


def _draw_icon(painter: QPainter, size: int) -> None:
    """在指定尺寸的画布上绘制图标（坐标按 size 等比缩放）。"""
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.TextAntialiasing)

    # 圆角方形 + 科技蓝渐变背景
    gradient = QLinearGradient(0, 0, size, size)
    gradient.setColorAt(0.0, QColor('#29a3ff'))
    gradient.setColorAt(0.55, QColor('#1e88e5'))
    gradient.setColorAt(1.0, QColor('#0d47a1'))
    painter.setBrush(gradient)
    painter.setPen(Qt.NoPen)
    radius = int(size * 0.22)
    painter.drawRoundedRect(0, 0, size, size, radius, radius)

    # 顶部柔和高光，增强质感
    highlight = QLinearGradient(0, 0, 0, size * 0.55)
    highlight.setColorAt(0.0, QColor(255, 255, 255, 46))
    highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setBrush(highlight)
    painter.drawRoundedRect(0, 0, size, size, radius, radius)

    # 下载箭头（先画在底层，箭头柄从三角下方延伸到接近底边）
    pen = painter.pen()
    pen.setColor(QColor('#ffffff'))
    pen.setWidthF(size * 0.052)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    cx = size * 0.5
    shaft_top = size * 0.56
    arrow_bottom = size * 0.78
    painter.drawLine(
        QPoint(int(cx), int(shaft_top)),
        QPoint(int(cx), int(arrow_bottom)))
    head = QPolygon([
        QPoint(int(cx - size * 0.16), int(arrow_bottom - size * 0.13)),
        QPoint(int(cx + size * 0.16), int(arrow_bottom - size * 0.13)),
        QPoint(int(cx), int(arrow_bottom + size * 0.05)),
    ])
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor('#ffffff'))
    painter.drawPolygon(head)

    # 播放三角（位于上部，尖端向下与下载箭头呼应，形成“播放+下载”融合）
    painter.setBrush(QColor('#ffffff'))
    tri = QPolygon([
        QPoint(int(cx - size * 0.18), int(size * 0.17)),
        QPoint(int(cx - size * 0.18), int(size * 0.50)),
        QPoint(int(cx + size * 0.24), int(size * 0.335)),
    ])
    painter.drawPolygon(tri)


def _render(size: int) -> QImage:
    image = QImage(size, size, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    _draw_icon(painter, size)
    painter.end()
    return image


def _png_bytes(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, 'PNG'):
        raise RuntimeError('QImage 保存 PNG 失败')
    data = bytes(buffer.data())
    buffer.close()
    return data


def _write_ico(path: str, pngs: dict) -> None:
    """把多尺寸 PNG 打包成 ICO（PNG 压缩格式，Windows Vista+ 支持）。"""
    sizes = sorted(pngs)
    count = len(sizes)
    header = struct.pack('<HHH', 0, 1, count)
    entries = b''
    offset = 6 + 16 * count
    for size in sizes:
        data = pngs[size]
        dim = 0 if size >= 256 else size
        entries += struct.pack(
            '<BBBBHHII', dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    with open(path, 'wb') as fh:
        fh.write(header + entries)
        for size in sizes:
            fh.write(pngs[size])


def main() -> int:
    app = QApplication(sys.argv)          # 离屏环境也允许
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    pngs = {}
    for size in (16, 24, 32, 48, 64, 128, 256, 512):
        pngs[size] = _png_bytes(_render(size))

    ico_path = os.path.join(project_root, 'app.ico')
    _write_ico(ico_path, pngs)
    print('saved:', ico_path)

    png_path = os.path.join(project_root, 'app.png')
    _render(512).save(png_path, 'PNG')
    print('saved:', png_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
