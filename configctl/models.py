"""数据模型与状态常量。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


class Status:
    """核对结果状态。

    SAFE             当前值仍等于预演基线，可以安全执行
    ALREADY          当前值已经是目标值（之前部分执行过，或被人手改到一致）
    DRIFTED          当前值既不等于基线也不等于目标，有人动过，必须重新预演
    BLOCKED          依赖项尚未满足（依赖漂移/阻塞/失败）
    VIOLATION        若执行将违反配置不变量
    FAILED           实际写入失败
    """

    SAFE = "safe"
    ALREADY = "already_target"
    DRIFTED = "drifted"
    BLOCKED = "blocked"
    VIOLATION = "invariant_violation"
    FAILED = "failed"

    # 不需要重新预演、可以继续推进的状态
    OK_STATES = frozenset({SAFE, ALREADY})
    # 需要人工介入 / 重新预演的状态
    STALE_STATES = frozenset({DRIFTED, BLOCKED, VIOLATION, FAILED})


@dataclass
class ChangeItem:
    """单个配置键的变更项。"""

    id: str
    host: str
    file: str
    section: str
    key: str
    desired: str
    deps: list[str] = field(default_factory=list)
    title: str = ""
    # 预演时刻捕获的当前值，正式执行前的核对基准
    baseline: str | None = None

    @classmethod
    def from_spec(cls, raw: dict) -> "ChangeItem":
        missing = [f for f in ("id", "host", "file", "section", "key", "desired") if f not in raw]
        if missing:
            raise ValueError(f"变更项缺少字段 {missing}: {raw}")
        return cls(
            id=str(raw["id"]),
            host=str(raw["host"]),
            file=str(raw["file"]),
            section=str(raw["section"]),
            key=str(raw["key"]),
            desired=str(raw["desired"]),
            deps=[str(d) for d in raw.get("deps", [])],
            title=str(raw.get("title", "")),
        )

    @classmethod
    def from_row(cls, row: dict) -> "ChangeItem":
        item = cls.from_spec(row)
        item.baseline = row.get("baseline")
        return item

    def to_row(self) -> dict:
        row = asdict(self)
        return row

    def ref(self) -> str:
        """全局唯一引用：host:file/section.key。"""
        return f"{self.host}:{self.file}/{self.section}.{self.key}"

    def key_ref(self) -> str:
        """不含主机的键引用：file/section.key。"""
        return f"{self.file}/{self.section}.{self.key}"


@dataclass
class ReconItem:
    """单个变更项的核对结果。"""

    id: str
    host: str
    ref: str
    desired: str
    baseline: str | None
    current: str | None
    status: str
    detail: str = ""
    deps: list[str] = field(default_factory=list)

    def to_row(self) -> dict:
        return asdict(self)
