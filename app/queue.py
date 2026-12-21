# -*- coding: utf-8 -*-
"""queue.py —— 下载队列持久化（v2.0）。

批量下载（播放列表/合集）的每一条任务都会写入
`%APPDATA%\\VideoDownloader\\queue.json`，软件重启后自动恢复，
可继续未完成（pending / failed）的任务，实现“重启后续传”。

同一时间只下载一个任务，避免同时写入多个文件导致磁盘/网络竞争；
每个任务的状态变更都会立即写盘，防止异常退出丢失队列。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import List, Optional

from .utils import app_data_dir, ensure_dir

QUEUE_FILE = 'queue.json'


@dataclass
class QueueItem:
    """队列中的一条下载任务。"""
    id: str
    url: str
    video_id: str
    title: str
    fmt_label: str
    fmt: str
    kind: str = 'video'            # 'video' | 'audio'
    height: Optional[int] = None
    duration: Optional[float] = None
    out_dir: str = ''
    cookie: str = ''               # 'browser:edge' / 'file:cookies_1' / ''
    status: str = 'pending'        # pending|downloading|succeeded|failed
    added_at: float = field(default_factory=time.time)
    error: str = ''
    size: int = 0


class DownloadQueue:
    """下载队列：内存 + JSON 文件持久化。"""

    def __init__(self, store_dir: Optional[str] = None):
        self.store_dir = ensure_dir(
            store_dir or os.path.join(app_data_dir(), 'queue'))
        self._path = os.path.join(self.store_dir, QUEUE_FILE)
        self._items: List[QueueItem] = self._load()

    # ---------- 查询 ----------

    def items(self) -> List[QueueItem]:
        return list(self._items)

    def unfinished(self) -> List[QueueItem]:
        """待下载（pending）或失败（failed）的任务，用于重启后恢复。"""
        return [i for i in self._items if i.status in ('pending', 'failed')]

    def get(self, item_id: str) -> Optional[QueueItem]:
        for item in self._items:
            if item.id == item_id:
                return item
        return None

    # ---------- 变更 ----------

    def add(self, *, url: str, video_id: str, title: str, fmt_label: str,
            fmt: str, kind: str = 'video', height: Optional[int] = None,
            duration: Optional[float] = None, out_dir: str = '',
            cookie: str = '') -> QueueItem:
        item = QueueItem(
            id=uuid.uuid4().hex,
            url=url,
            video_id=video_id,
            title=title or '(未知标题)',
            fmt_label=fmt_label,
            fmt=fmt,
            kind=kind,
            height=height,
            duration=duration,
            out_dir=out_dir,
            cookie=cookie,
        )
        self._items.append(item)
        self._save()
        return item

    def update(self, item_id: str, **changes) -> Optional[QueueItem]:
        item = self.get(item_id)
        if item is None:
            return None
        for key, value in changes.items():
            if hasattr(item, key):
                setattr(item, key, value)
        self._save()
        return item

    def remove(self, item_id: str) -> bool:
        before = len(self._items)
        self._items = [i for i in self._items if i.id != item_id]
        if len(self._items) != before:
            self._save()
            return True
        return False

    def clear_finished(self) -> int:
        """删除已成功（succeeded）的任务，返回删除数量。"""
        before = len(self._items)
        self._items = [i for i in self._items if i.status != 'succeeded']
        removed = before - len(self._items)
        if removed:
            self._save()
        return removed

    def reset(self) -> None:
        self._items.clear()
        self._save()

    def cookie_opts(self, item: QueueItem) -> dict:
        """把队列项里保存的 cookie 快照还原为 yt-dlp 参数。

        cookie 字段格式：'browser:<名>' 或 'file:<配置名>' 或 ''。
        'file' 需要 CookiesManager 提供配置；由调用方传 profile。
        """
        if item.cookie.startswith('browser:'):
            name = item.cookie.split(':', 1)[1]
            if name:
                return {'cookiesfrombrowser': (name, None, None, None)}
        return {}

    # ---------- 持久化 ----------

    def _load(self) -> List[QueueItem]:
        try:
            with open(self._path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            items = []
            for raw in data:
                if not isinstance(raw, dict) or not raw.get('id'):
                    continue
                item = QueueItem(**{k: v for k, v in raw.items()
                                    if k in QueueItem.__dataclass_fields__})
                items.append(item)
            return items
        except (OSError, json.JSONDecodeError, TypeError):
            return []

    def _save(self) -> None:
        tmp = self._path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump([asdict(i) for i in self._items], fh,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, self._path)
