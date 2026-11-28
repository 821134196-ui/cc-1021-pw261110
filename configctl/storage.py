"""主机配置存储：把“主机名 + 相对路径”映射到本地目录里的真实文件。

真实系统里这里会是 SSH/配置中心客户端；本地演示用一个根目录模拟多台机器，
每台机器一个子目录。
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

from .configfile import ConfigFile


class HostStore:
    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)

    def host_dir(self, host: str) -> Path:
        if "/" in host or host in ("", ".", ".."):
            raise ValueError(f"非法主机名: {host!r}")
        return self.root / host

    def resolve(self, host: str, rel_file: str) -> Path:
        path = (self.host_dir(host) / rel_file).resolve()
        base = self.host_dir(host).resolve()
        if base not in path.parents and path != base:
            raise ValueError(f"文件路径越界: {rel_file}")
        return path

    def read_value(self, host: str, rel_file: str, section: str, key: str) -> str | None:
        path = self.resolve(host, rel_file)
        if not path.exists():
            return None
        return ConfigFile.load(path).get(section, key)

    def open_file(self, host: str, rel_file: str) -> ConfigFile:
        path = self.resolve(host, rel_file)
        if not path.exists():
            raise FileNotFoundError(f"{host}:{rel_file} 不存在")
        return ConfigFile.load(path)

    def file_mtime(self, host: str, rel_file: str) -> str | None:
        path = self.resolve(host, rel_file)
        if not path.exists():
            return None
        ts = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        return ts.isoformat(timespec="microseconds")

    @staticmethod
    def value_hash(value: str | None) -> str:
        digest = hashlib.sha256((value if value is not None else "\x00__missing__").encode("utf-8"))
        return digest.hexdigest()[:16]
