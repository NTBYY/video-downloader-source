# -*- coding: utf-8 -*-
"""stats.py —— 下载统计：本地记录 + GitHub 私有仓库自动同步（v2.0）。

每次下载完成/失败都会写入本地记录（默认保留最近 1000 条）。
若用户配置了 GitHub 私有仓库与 Token（“统计”页 → 同步设置），
软件会在后台自动拉取/合并/推送同一份 stats.json，实现多设备互通。

同步使用 GitHub Contents API（无需安装 git / gh CLI），
失败不影响本地使用：只记录日志，不打断下载流程。
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from typing import Dict, List, Optional

import requests

from .utils import app_data_dir, ensure_dir

STATS_DIR_NAME = 'stats'
STATS_FILE = 'records.json'
CONFIG_FILE = 'config.json'
MAX_RECORDS = 1000
DEFAULT_REPO = 'video-downloader-stats'
_API = 'https://api.github.com'
_TIMEOUT = 20


class GitHubSyncError(Exception):
    """GitHub 统计同步失败（信息可直接展示给用户）。"""


class StatsManager:
    """下载统计记录的增删查、汇总与云端同步。"""

    def __init__(self, store_dir: Optional[str] = None):
        self.store_dir = ensure_dir(
            store_dir or os.path.join(app_data_dir(), STATS_DIR_NAME))
        self._records_path = os.path.join(self.store_dir, STATS_FILE)
        self._config_path = os.path.join(self.store_dir, CONFIG_FILE)
        self._lock = threading.Lock()
        self._records: List[dict] = self._load_records()

    # ---------- 本地记录 ----------

    def add(self, *, title: str = '', platform: str = '', video_id: str = '',
            url: str = '', fmt_label: str = '', status: str = 'success',
            path: str = '', size: int = 0, error: str = '',
            duration: Optional[float] = None) -> dict:
        """写入一条下载记录（成功或失败），返回该记录。"""
        record = {
            'id': uuid.uuid4().hex,
            'ts': time.time(),
            'title': title or '(未知标题)',
            'platform': platform,
            'video_id': video_id,
            'url': url,
            'fmt_label': fmt_label,
            'status': 'success' if status == 'success' else 'failed',
            'path': path,
            'size': int(size or 0),
            'error': error,
            'duration': duration,
        }
        with self._lock:
            self._records.append(record)
            # 默认保留最近 1000 条
            if len(self._records) > MAX_RECORDS:
                self._records = self._records[-MAX_RECORDS:]
            self._save_records()
        return record

    def remove(self, record_id: str) -> bool:
        with self._lock:
            before = len(self._records)
            self._records = [
                r for r in self._records if r.get('id') != record_id]
            changed = len(self._records) != before
            if changed:
                self._save_records()
            return changed

    def list_records(self) -> List[dict]:
        """全部记录，最新的在前。"""
        return sorted(
            list(self._records), key=lambda r: r.get('ts', 0), reverse=True)

    def summary(self) -> dict:
        """汇总：总下载数 / 成功数 / 失败数 / 总大小 / 今日下载。"""
        now = time.time()
        day_start = now - now % 86400
        total_size = 0
        today = 0
        for record in self._records:
            if record.get('status') == 'success':
                total_size += int(record.get('size') or 0)
                if record.get('ts', 0) >= day_start:
                    today += 1
        success = sum(
            1 for r in self._records if r.get('status') == 'success')
        failed = len(self._records) - success
        return {
            'total': len(self._records),
            'success': success,
            'failed': failed,
            'total_size': total_size,
            'today': today,
        }

    # ---------- 同步配置 ----------

    def load_config(self) -> dict:
        try:
            with open(self._config_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def save_config(self, *, repo: Optional[str] = None,
                    token: Optional[str] = None,
                    enabled: Optional[bool] = None) -> dict:
        config = self.load_config()
        if repo is not None:
            config['repo'] = repo.strip() or DEFAULT_REPO
        if token is not None:
            config['token'] = (token or '').strip()
        if enabled is not None:
            config['enabled'] = bool(enabled)
        with self._lock:
            with open(self._config_path, 'w', encoding='utf-8') as fh:
                json.dump(config, fh, ensure_ascii=False, indent=2)
        return config

    def sync_configured(self) -> bool:
        config = self.load_config()
        return bool(config.get('enabled') and config.get('token')
                    and config.get('repo'))

    # ---------- GitHub 私有仓库同步 ----------

    def sync(self) -> str:
        """拉取远端统计 → 按 id 去重合并 → 推送回私有仓库。

        返回给用户看的摘要文本；失败抛 GitHubSyncError。
        """
        config = self.load_config()
        if not config.get('enabled'):
            return '同步未开启（统计页 → 同步设置可开启）'
        token = (config.get('token') or '').strip()
        repo = (config.get('repo') or DEFAULT_REPO).strip().strip('/')
        if not token or '/' not in repo:
            raise GitHubSyncError(
                '同步配置不完整：需要填写 GitHub Token 与仓库名（如 '
                'NTBYY/video-downloader-stats）')
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'SwiftClip-Stats',
        }
        path = 'stats.json'
        url = f'{_API}/repos/{repo}/contents/{path}'

        remote_list: List[dict] = []
        sha = None
        resp = requests.get(url, headers=headers, timeout=_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            sha = data.get('sha')
            try:
                raw = base64.b64decode(data.get('content') or '')
                remote_list = json.loads(raw.decode('utf-8', errors='replace'))
                if not isinstance(remote_list, list):
                    remote_list = []
            except Exception:
                remote_list = []
        elif resp.status_code != 404:
            raise GitHubSyncError(
                f'读取远端统计失败（HTTP {resp.status_code}）：'
                f'{self._gh_error(resp)}')

        merged = self._merge_records(remote_list, self._records)
        if len(merged) > MAX_RECORDS:
            merged = merged[:MAX_RECORDS]
        with self._lock:
            self._records = merged
            self._save_records()

        body = json.dumps(merged, ensure_ascii=False, indent=1)
        put_data = {
            'message': f'Sync stats ({len(merged)} records)',
            'content': base64.b64encode(
                body.encode('utf-8')).decode('ascii'),
        }
        if sha:
            put_data['sha'] = sha
        resp = requests.put(url, headers=headers, json=put_data,
                            timeout=_TIMEOUT)
        if resp.status_code not in (200, 201):
            raise GitHubSyncError(
                f'推送统计失败（HTTP {resp.status_code}）：'
                f'{self._gh_error(resp)}')
        pulled = len([r for r in remote_list
                      if not any(l.get('id') == r.get('id')
                                 for l in self._records)]) if remote_list else 0
        return (f'同步完成：本地 {len(merged)} 条已与仓库 '
                f'{repo} 保持一致'
                + (f'（合并远端 {pulled} 条）' if pulled else ''))

    @staticmethod
    @staticmethod
    def _merge_records(remote: List[dict],
                       local: List[dict]) -> List[dict]:
        """按记录 id 去重合并；同 id 时保留时间戳较新的一条。"""
        merged: Dict[str, dict] = {}
        for record in local:
            if isinstance(record, dict) and record.get('id'):
                merged[record['id']] = record
        for record in remote:
            if isinstance(record, dict) and record.get('id'):
                existing = merged.get(record['id'])
                if existing is None or (record.get('ts') or 0) > (
                        existing.get('ts') or 0):
                    merged[record['id']] = record
        return sorted(
            merged.values(), key=lambda r: r.get('ts', 0), reverse=True)

    @staticmethod
    def _gh_error(resp) -> str:
        try:
            data = resp.json()
            return str(data.get('message') or resp.text)[:300]
        except Exception:
            return resp.text[:300]

    # ---------- 持久化 ----------

    def _load_records(self) -> List[dict]:
        try:
            with open(self._records_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return [r for r in data if isinstance(r, dict)]
        except (OSError, json.JSONDecodeError):
            pass
        return []

    def _save_records(self) -> None:
        tmp = self._records_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(self._records, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self._records_path)
