"""INI 风格配置文件的往返（round-trip）解析器。

要求：
- 注释行（# / ; 开头）与空行原样保留；
- 不在变更清单里的键原样保留；
- 只重写被托管的那几行，其余字节不动。

这样“别人改过同文件里的无关键”不会破坏我们的写入，
也让逐键核对成为可能——文件是容器，键才是变更单位。
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _Entry:
    kind: str  # "section" | "pair" | "other"
    raw: str
    section: str | None = None
    key: str | None = None
    value: str | None = None


class ConfigFile:
    def __init__(self, path: Path, text: str):
        self.path = path
        self._trailing_newline = text.endswith("\n")
        self.entries: list[_Entry] = []
        # (section, key) -> 条目下标，重复键以第一个为准
        self._index: dict[tuple[str, str], int] = {}

        section = ""
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped[0] in "#;":
                self.entries.append(_Entry("other", line))
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip()
                self.entries.append(_Entry("section", line, section=section))
                continue
            if "=" in stripped:
                left, right = stripped.split("=", 1)
                key, value = left.strip(), right.strip()
                self.entries.append(
                    _Entry("pair", line, section=section, key=key, value=value)
                )
                self._index.setdefault((section, key), len(self.entries) - 1)
            else:
                self.entries.append(_Entry("other", line))

    @classmethod
    def load(cls, path: Path) -> "ConfigFile":
        return cls(path, Path(path).read_text(encoding="utf-8"))

    def get(self, section: str, key: str) -> str | None:
        idx = self._index.get((section, key))
        if idx is None:
            return None
        return self.entries[idx].value

    def set(self, section: str, key: str, value: str) -> None:
        """把键设为新值；键或节不存在则追加，注释与其它键保持不动。"""
        idx = self._index.get((section, key))
        new_line = f"{key} = {value}"
        if idx is not None:
            entry = self.entries[idx]
            self.entries[idx] = _Entry(
                "pair", new_line, section=section, key=key, value=value
            )
            return

        # 找到该节的范围，插在节内最后一行之后（下一个节之前）
        start = None
        for i, entry in enumerate(self.entries):
            if entry.kind == "section" and entry.section == section:
                start = i
                break
        if start is None:
            if self.entries and self.entries[-1].kind != "other":
                self.entries.append(_Entry("other", ""))
            self.entries.append(_Entry("section", f"[{section}]", section=section))
            self.entries.append(
                _Entry("pair", new_line, section=section, key=key, value=value)
            )
            self._index[(section, key)] = len(self.entries) - 1
            return

        end = len(self.entries)
        for j in range(start + 1, len(self.entries)):
            if self.entries[j].kind == "section":
                end = j
                break
        insert_at = end
        self.entries.insert(
            insert_at, _Entry("pair", new_line, section=section, key=key, value=value)
        )
        # 重建下标（插入后旧下标整体后移）
        self._index = {}
        for i, entry in enumerate(self.entries):
            if entry.kind == "pair":
                self._index.setdefault((entry.section, entry.key), i)

    def render(self) -> str:
        text = "\n".join(e.raw for e in self.entries)
        if self._trailing_newline and self.entries:
            text += "\n"
        return text

    def write_atomic(self) -> None:
        """同目录临时文件 + os.replace，保证读侧不会看到半份文件。"""
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self.render())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
