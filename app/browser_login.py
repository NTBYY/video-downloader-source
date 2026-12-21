# -*- coding: utf-8 -*-
"""
browser_login.py —— 内置浏览器登录（cookies 一键获取方案）。

原理：用独立配置目录启动本机 Edge/Chrome（--remote-debugging-port +
--user-data-dir），通过 Chrome DevTools Protocol（CDP）让浏览器自己把
cookies 交给软件（Network.getAllCookies），从而绕开：
- Chrome/Edge 128+ 的 App-Bound 加密（不需要解密 cookies）；
- 浏览器运行时的数据库锁定（完全不碰用户日常的浏览器配置目录）。

登录一次后，独立配置目录会记住登录态；每次提取的 cookies 写入
CookiesManager 的标准 Netscape 文件，解析与下载自动携带。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from typing import List, Optional

import requests
from websocket import create_connection

from .utils import app_data_dir, ensure_dir

PROFILE_ROOT = os.path.join(app_data_dir(), 'browser_profiles')
_READY_TIMEOUT = 40
_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0


def find_browser() -> Optional[str]:
    """按优先级查找本机 Chromium 系浏览器（Edge → Chrome → 其它）。"""
    candidates = [
        os.path.expandvars(
            r'%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe'),
        os.path.expandvars(
            r'%ProgramFiles%\Microsoft\Edge\Application\msedge.exe'),
        os.path.expandvars(
            r'%ProgramFiles%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(
            r'%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(
            r'%LocalAppData%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(
            r'%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe'),
        os.path.expandvars(
            r'%LocalAppData%\Chromium\Application\chrome.exe'),
        os.path.expandvars(
            r'%LocalAppData%\Vivaldi\Application\vivaldi.exe'),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    for name in ('msedge.exe', 'chrome.exe', 'chromium.exe'):
        found = shutil.which(name)
        if found:
            return found
    return None


def browser_display_name(path: Optional[str]) -> str:
    """浏览器 exe 路径 → 展示名（Edge / Chrome / Brave …）。"""
    base = (os.path.basename(path or '') or '').lower()
    if base.startswith('msedge'):
        return 'Edge'
    if base.startswith('chrome'):
        return 'Chrome'
    if base.startswith('brave'):
        return 'Brave'
    if base.startswith('vivaldi'):
        return 'Vivaldi'
    return os.path.basename(path) or '浏览器'


def free_port() -> int:
    """向系统申请一个空闲端口（用于 --remote-debugging-port）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def kill_stale_browser_processes(profile_dir: str) -> int:
    """结束命令行中包含指定配置目录的浏览器进程，返回清理数量。

    仅匹配 Edge/Chrome/Brave/Vivaldi 进程，且命令行中包含本软件专属的
    配置目录路径，绝不碰用户日常使用的浏览器。
    """
    if sys.platform != 'win32':
        return 0
    script = (
        "$p = '" + profile_dir + "'; "
        "$ps = Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match 'edge|chrome|brave|vivaldi' -and "
        "$_.CommandLine -and $_.CommandLine.Contains($p) }; "
        "$n = @($ps).Count; "
        "foreach ($pr in $ps) { "
        "Stop-Process -Id $pr.ProcessId -Force -ErrorAction SilentlyContinue "
        "}; "
        "Write-Output $n"
    )
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    try:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive',
             '-EncodedCommand', encoded],
            capture_output=True, timeout=30,
            creationflags=_NO_WINDOW)
        text = (proc.stdout or b'').decode('utf-8', errors='replace').strip()
        return int(text.splitlines()[-1]) if text else 0
    except Exception:
        return 0


def cookies_to_netscape(cookies: List[dict]) -> str:
    """把 CDP 返回的 cookies 数组转换为 Netscape cookies.txt 文本。"""
    lines = [
        '# Netscape HTTP Cookie File',
        '# 由 速影 SwiftClip 内置浏览器登录自动导出，请勿手工编辑',
        '',
    ]
    for cookie in cookies:
        domain = str(cookie.get('domain') or '')
        name = cookie.get('name')
        value = cookie.get('value')
        if not domain or name is None or value is None:
            continue
        path = cookie.get('path') or '/'
        secure = 'TRUE' if cookie.get('secure') else 'FALSE'
        include_subdomains = 'TRUE' if domain.startswith('.') else 'FALSE'
        try:
            expires = int(cookie.get('expires') or 0)
        except (TypeError, ValueError):
            expires = 0
        if expires <= 0:
            expires = 0                       # 会话 cookie
        lines.append('\t'.join([
            domain, include_subdomains, path, secure,
            str(expires), str(name), str(value),
        ]))
    return '\n'.join(lines) + '\n'


class BrowserLoginSession:
    """一次内置浏览器登录会话：启动浏览器、CDP 提取 cookies、关闭。"""

    def __init__(self, profile_dir: Optional[str] = None):
        self.browser_path = find_browser()
        self.profile_dir = ensure_dir(profile_dir or os.path.join(
            PROFILE_ROOT, 'default'))
        self.port = free_port()
        self._proc: Optional[subprocess.Popen] = None
        self._ws = None

    @property
    def browser_name(self) -> str:
        return browser_display_name(self.browser_path)

    def clear_stale(self) -> int:
        """清理仍占用本配置目录的浏览器进程（仅本软件专属目录）。"""
        return kill_stale_browser_processes(self.profile_dir)

    def start(self, start_url: str = '') -> None:
        """启动浏览器并等待 CDP 就绪；失败抛 RuntimeError。"""
        if not self.browser_path:
            raise RuntimeError(
                '未找到 Edge/Chrome 浏览器。请先安装 Edge 或 Chrome 后重试。')
        self.clear_stale()
        time.sleep(1.0)            # 等待残留进程退出、释放配置目录锁
        url = start_url or 'about:blank'
        args = [
            self.browser_path,
            f'--remote-debugging-port={self.port}',
            f'--user-data-dir={self.profile_dir}',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-features=msEdgeFirstRunExperience',
            '--remote-allow-origins=*',
            '--new-window',
            url,
        ]
        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            raise RuntimeError(f'浏览器启动失败：{exc}') from exc

        deadline = time.time() + _READY_TIMEOUT
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f'{self.browser_name} 启动失败（可能是配置目录被占用，'
                    '请在“帮助 → 清除内置浏览器登录”后重试）')
            try:
                resp = requests.get(
                    f'http://127.0.0.1:{self.port}/json/version', timeout=1)
                if resp.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.3)
        raise RuntimeError('浏览器启动超时，请重试')

    def _page_ws_url(self) -> str:
        resp = requests.get(
            f'http://127.0.0.1:{self.port}/json/list', timeout=5)
        targets = resp.json()
        for target in targets:
            if target.get('type') == 'page':
                return target['webSocketDebuggerUrl']
        raise RuntimeError('找不到浏览器页面，请重试')

    def _connect_ws(self) -> None:
        if self._ws is None:
            self._ws = create_connection(self._page_ws_url(), timeout=20)

    def collect_cookies(self) -> List[dict]:
        """通过 CDP 让浏览器把当前配置目录里的 cookies 交给软件。

        连续读取两次并间隔 1 秒，确保登录成功后动态写入的 cookies
        （抖音的 ttwid/msToken、YouTube 的会话参数等）也能被捕获。
        """
        self._connect_ws()
        self._ws.send(json.dumps({'id': 1, 'method': 'Network.enable'}))
        cookies = self._get_all_cookies(2)
        time.sleep(1.0)
        cookies = self._get_all_cookies(3) or cookies
        return cookies

    def _get_all_cookies(self, request_id: int) -> List[dict]:
        """发送 Network.getAllCookies 并等待对应响应。"""
        self._ws.send(json.dumps({
            'id': request_id, 'method': 'Network.getAllCookies'}))
        deadline = time.time() + 20
        while time.time() < deadline:
            message = json.loads(self._ws.recv())
            if message.get('id') == request_id:
                return (message.get('result') or {}).get('cookies', []) or []
        raise RuntimeError('读取 cookies 超时，请重试')

    def close(self) -> None:
        """关闭 WebSocket 与浏览器进程（登录态保留在配置目录中）。"""
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
