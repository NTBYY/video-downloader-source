# -*- coding: utf-8 -*-
"""
cookies_manager.py —— cookies 导入、校验与持久化管理。

支持两种导入格式：
1. Netscape 格式（cookies.txt）：yt-dlp 原生支持的格式；
2. JSON 数组格式（EditThisCookie / Puppeteer / 浏览器插件导出）：
   由本模块校验并转换为 Netscape 格式后保存（当前 yt-dlp 的 cookiefile
   仅接受 Netscape 格式，见 yt_dlp/cookies.py 的报错提示）。

导入的文件会转换/复制到应用数据目录持久保存，解析与下载时自动携带。
所有读写解析操作应在后台线程执行（见 gui/workers.py 的 CookiesImportWorker），
避免阻塞 GUI。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

from .utils import BROWSER_LABELS, DOMAIN_ALIASES, app_data_dir, ensure_dir

COOKIE_DIR_NAME = 'cookies'
_NETSCAPE_HEADER = '# Netscape HTTP Cookie File'
_MAX_PREVIEW = 4096


def get_supported_browsers() -> List[str]:
    """返回 yt-dlp 支持自动读取 cookies 的浏览器列表（常用浏览器排前）。"""
    try:
        from yt_dlp.cookies import SUPPORTED_BROWSERS
        browsers = sorted(SUPPORTED_BROWSERS)
    except Exception:
        browsers = ['brave', 'chrome', 'chromium', 'edge', 'firefox',
                    'opera', 'safari', 'vivaldi', 'whale']
    preferred = ['chrome', 'edge', 'firefox']
    return preferred + [name for name in browsers if name not in preferred]


def browser_label(name: str) -> str:
    """浏览器名称 → 展示名。"""
    return BROWSER_LABELS.get(name, name)


class CookieFormatError(Exception):
    """cookies 文件格式错误（无法识别/内容非法）。"""


@dataclass
class CookieProfile:
    """一份已导入的 cookies 配置。"""
    name: str                 # 配置名称（唯一）
    path: str                 # 持久化后的 Netscape 文件绝对路径
    fmt: str                  # 源文件格式：'netscape' | 'json'
    source: str               # 用户导入时的原始文件路径
    imported_at: float        # 导入时间戳
    valid_cookies: int        # 未过期（含会话 cookie）的数量
    total_cookies: int        # 总 cookie 条数
    converted: bool = False   # 是否由 JSON 转换而来
    domains: List[str] = field(default_factory=list)   # 覆盖的域名（去点、去重）
    earliest_expiry: Optional[float] = None            # 最近一条非会话 cookie 的过期时间

    def ydl_opts(self) -> Dict[str, str]:
        """生成可直接并入 yt-dlp opts 的参数（cookiefile）。"""
        return {'cookiefile': self.path}

    def status(self) -> Tuple[str, str]:
        """返回 (状态, 中文说明)，供界面颜色胶囊展示。

        ok=可用（绿） / warn=临近过期（黄） / expired=失效（红） /
        invalid=无数据（灰）。会话 cookie（expiry=0）视为长期有效。
        """
        if self.total_cookies <= 0:
            return 'invalid', '无有效数据'
        if self.valid_cookies <= 0:
            return 'expired', '已失效，请更新'
        if not self.earliest_expiry:
            return 'ok', '会话 cookie，长期有效'
        days = (self.earliest_expiry - time.time()) / 86400.0
        if days <= 0:
            return 'expired', '已过期，请更新'
        if days < 7:
            return 'warn', f'临近过期（约 {days:.1f} 天后）'
        return 'ok', f'约 {days:.0f} 天后过期'


def looks_like_cookies(text: str) -> bool:
    """粗略判断一段文本是否像 cookies（Netscape 或 JSON），用于剪贴板预填。

    只做快速判断、不抛异常；真正的格式校验由 _import_content 完成。
    """
    if not text or not text.strip():
        return False
    stripped = text[:4096].lstrip()
    if stripped.startswith('['):
        return True
    return '# Netscape' in text or CookiesManager._looks_like_netscape(text)


class CookiesManager:
    """cookies 文件导入、持久化、查询与删除。"""

    def __init__(self, store_dir: Optional[str] = None):
        self.store_dir = ensure_dir(
            store_dir or os.path.join(app_data_dir(), COOKIE_DIR_NAME))
        self._index_path = os.path.join(self.store_dir, 'profiles.json')
        self._profiles: Dict[str, CookieProfile] = self._load_index()

    # ---------- 查询 ----------

    def list_profiles(self) -> List[CookieProfile]:
        """返回全部配置，最新的在前。"""
        return sorted(
            self._profiles.values(), key=lambda p: p.imported_at, reverse=True)

    def get(self, name: str) -> Optional[CookieProfile]:
        return self._profiles.get(name)

    def find_for_domain(self, text: str) -> Optional[CookieProfile]:
        """按链接/分享口令文本的域名自动匹配已导入的 cookies 配置。

        用于“粘贴链接后自动启用对应 cookies”；匹配不上返回 None。
        新的配置优先。
        """
        for profile in self.list_profiles():
            if self.covers(profile, text):
                return profile
        return None

    def covers(self, profile: CookieProfile, text: str) -> bool:
        """判断某配置的域名是否覆盖给定链接/口令文本的域名。

        匹配规则：域名去 www./m. 前缀后精确匹配，或作为子域名后缀匹配；
        并识别同站点别名（如 youtu.be ↔ youtube.com）。
        """
        from urllib.parse import urlsplit

        from .utils import extract_url
        url = extract_url(text)
        if not url:
            return False
        try:
            host = (urlsplit(url).hostname or '').lower()
        except ValueError:
            return False
        host = host[4:] if host.startswith('www.') else host
        if host.startswith('m.'):
            host = host[2:]
        if not host:
            return False
        for domain in profile.domains:
            domain = domain.lower().lstrip('.')
            if domain and self._domain_covers(host, domain):
                return True
        return False

    @staticmethod
    def _domain_covers(host: str, domain: str) -> bool:
        """域名匹配（含同站点别名）。"""
        candidates = {domain}
        for canonical, aliases in DOMAIN_ALIASES.items():
            if domain == canonical or domain in aliases:
                candidates |= aliases
                candidates.add(canonical)
        for candidate in candidates:
            if host == candidate or host.endswith('.' + candidate):
                return True
        return False

    # ---------- 导入 ----------

    def import_file(self, source_path: str,
                    name: Optional[str] = None) -> CookieProfile:
        """从 cookies 文件导入并持久化（后台线程调用）。"""
        source_path = os.path.abspath(source_path)
        if not os.path.isfile(source_path):
            raise FileNotFoundError(f'cookies 文件不存在：{source_path}')
        try:
            with open(source_path, 'r', encoding='utf-8-sig',
                      errors='replace') as fh:
                text = fh.read()
        except OSError as exc:
            raise CookieFormatError(f'读取 cookies 文件失败：{exc}') from exc
        return self._import_content(text, name=name, source=source_path)

    def import_text(self, text: str,
                    name: Optional[str] = None) -> CookieProfile:
        """从粘贴的文本导入 cookies（无需用户创建任何文件）。

        支持直接粘贴 Netscape（cookies.txt）或 JSON 格式的内容，
        自动校验、转换为 Netscape 并保存到应用内置的 cookies 目录。
        """
        if not text or not text.strip():
            raise CookieFormatError('粘贴内容为空，请先复制 cookies 再粘贴')
        return self._import_content(text, name=name, source='<粘贴内容>')

    def _import_content(self, text: str, name: Optional[str],
                        source: str) -> CookieProfile:
        """统一导入流程：检测格式 → 校验/统计 → 转换 → 保存到应用目录。"""
        fmt = self._detect_format_text(text)
        if fmt == 'json':
            data = self._parse_json(text)
            netscape_text = self._convert_json_to_netscape(data)
            converted = True
        else:
            netscape_text = text
            converted = False
        total, valid, domains, earliest = self._analyze_netscape_text(
            netscape_text)

        base_name = (os.path.splitext(os.path.basename(source))[0]
                     if source and source != '<粘贴内容>' else 'cookies')
        profile_name = self._unique_name(
            name or base_name or 'cookies')
        dest_path = os.path.join(self.store_dir, f'{profile_name}.txt')
        with open(dest_path, 'w', encoding='utf-8') as fh:
            fh.write(netscape_text)

        profile = CookieProfile(
            name=profile_name,
            path=dest_path,
            fmt=fmt,
            source=source,
            imported_at=time.time(),
            valid_cookies=valid,
            total_cookies=total,
            converted=converted,
            domains=domains,
            earliest_expiry=earliest,
        )
        self._profiles[profile_name] = profile
        self._save_index()
        return profile

    def analyze(self, name: str) -> Optional[CookieProfile]:
        """重新读取已保存的文件，刷新有效期/域名等状态（启动时检查用）。

        文件被外部改动（过期、增删条目）后，状态以重新扫描结果为准。
        """
        profile = self._profiles.get(name)
        if profile is None or not os.path.isfile(profile.path):
            return None
        try:
            with open(profile.path, 'r', encoding='utf-8',
                      errors='replace') as fh:
                text = fh.read()
        except OSError:
            return profile
        total, valid, domains, earliest = self._analyze_netscape_text(text)
        profile.total_cookies = total
        profile.valid_cookies = valid
        profile.domains = domains
        profile.earliest_expiry = earliest
        self._save_index()
        return profile

    def delete(self, name: str) -> None:
        """删除指定 cookies 配置（文件 + 索引）。"""
        profile = self._profiles.pop(name, None)
        if profile and os.path.isfile(profile.path):
            try:
                os.remove(profile.path)
            except OSError:
                pass
        self._save_index()

    # ---------- 格式检测与转换 ----------

    @staticmethod
    def _detect_format_text(text: str) -> str:
        """判断文本是 Netscape 还是 JSON 格式，非法内容抛 CookieFormatError。"""
        stripped = text[:_MAX_PREVIEW].lstrip()
        if stripped.startswith('['):
            return 'json'
        if '# Netscape' in text or CookiesManager._looks_like_netscape(text):
            return 'netscape'
        raise CookieFormatError(
            '无法识别的 cookies 文件格式：'
            '仅支持 Netscape（cookies.txt）或 JSON 数组格式')

    @staticmethod
    def _parse_json(text: str) -> list:
        """解析并校验 JSON cookies 数组，非法内容抛 CookieFormatError。"""
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CookieFormatError(f'JSON cookies 解析失败：{exc}') from exc
        if not isinstance(data, list):
            raise CookieFormatError('JSON cookies 应为数组格式：[{...}, {...}]')
        for item in data:
            if not isinstance(item, dict) or not all(
                    k in item for k in ('name', 'value', 'domain')):
                raise CookieFormatError(
                    'JSON cookies 条目缺少 name / value / domain 字段')
        return data

    @staticmethod
    def _looks_like_netscape(head: str) -> bool:
        fields_ok = 0
        for line in head.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if len(line.split('\t')) >= 7:
                fields_ok += 1
        return fields_ok >= 1

    @classmethod
    def _convert_json_to_netscape(cls, data: list) -> str:
        """把 JSON cookies（EditThisCookie/Puppeteer 风格）转为 Netscape 文本。"""
        lines = [
            _NETSCAPE_HEADER,
            '# 由 VideoDownloader 从 JSON cookies 自动转换，请勿手工编辑',
            '',
        ]
        for item in data:
            domain = str(item.get('domain') or '').strip()
            name = item.get('name')
            value = item.get('value')
            if not domain or name is None or value is None:
                continue
            # hostOnly=true 表示仅对裸域名生效，需要去掉前导点
            if item.get('hostOnly') and domain.startswith('.'):
                domain = domain[1:]
            include_subdomains = 'TRUE' if domain.startswith('.') else 'FALSE'
            path_value = str(item.get('path') or '/')
            secure = 'TRUE' if item.get('secure') else 'FALSE'
            expiry = cls._normalize_expiry(
                item.get('expirationDate') or item.get('expires'))
            lines.append('\t'.join([
                domain, include_subdomains, path_value, secure,
                str(expiry), str(name), str(value),
            ]))
        return '\n'.join(lines) + '\n'

    @staticmethod
    def _normalize_expiry(expiry) -> int:
        """把 expirationDate（秒或毫秒）统一为 Netscape 的秒；0 表示会话 cookie。"""
        if expiry is None:
            return 0
        try:
            value = int(float(expiry))
        except (TypeError, ValueError):
            return 0
        if value <= 0:
            return 0
        if value > 100_000_000_000:   # 秒值不可能超过 1e11（约 5138 年），视为毫秒
            value //= 1000
        return value

    @staticmethod
    def _analyze_netscape_text(text: str) -> Tuple[int, int, List[str],
                                                   Optional[float]]:
        """统计总条数/未过期条数，并收集覆盖域名与最早过期时间。

        expiry=0 的会话 cookie 视为有效；返回：
        (total, valid, domains, earliest_expiry)。
        """
        total = valid = 0
        domains: List[str] = []
        earliest: Optional[float] = None
        now = time.time()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) < 7:
                continue
            total += 1
            try:
                expiry = int(parts[4])
            except ValueError:
                expiry = 0
            if expiry == 0 or expiry > now:
                valid += 1
            domain = parts[0].lstrip('.')
            if domain and domain not in domains:
                domains.append(domain)
            if expiry and expiry > now:
                earliest = (expiry if earliest is None
                            else min(earliest, expiry))
        return total, valid, sorted(domains), earliest

    # ---------- 索引持久化 ----------

    def _load_index(self) -> Dict[str, CookieProfile]:
        if not os.path.isfile(self._index_path):
            return {}
        try:
            with open(self._index_path, 'r', encoding='utf-8') as fh:
                raw_list = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return {}
        profiles: Dict[str, CookieProfile] = {}
        for raw in raw_list:
            try:
                profile = CookieProfile(**raw)
            except TypeError:
                continue
            if os.path.isfile(profile.path):
                profiles[profile.name] = profile
        return profiles

    def _save_index(self) -> None:
        data = [asdict(p) for p in self._profiles.values()]
        with open(self._index_path, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)

    def _unique_name(self, base: str) -> str:
        cleaned = re.sub(r'[^\w\u4e00-\u9fff-]+', '_', base).strip('_') or 'cookies'
        candidate, index = cleaned, 1
        while (candidate in self._profiles
               or os.path.exists(os.path.join(self.store_dir, f'{candidate}.txt'))):
            index += 1
            candidate = f'{cleaned}_{index}'
        return candidate
