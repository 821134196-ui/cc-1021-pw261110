"""JSONL 审计日志：每个计划一个追加写的日志文件，支持断点续跑与事后审计。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path


class Journal:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, event: str, **fields) -> dict:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "event": event,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def events(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def applied_ids(self) -> set[str]:
        return {e["id"] for e in self.events() if e.get("event") == "applied"}
