"""配置不变量（跨项约束）。

不变量描述“多个键之间必须共同成立”的关系。只做单键值核对无法发现
组合非法的情况，所以预演和执行前都要在“投影后的完整状态”上跑一遍。

当前值字典的键格式为 "<host>:<file>/<section>.<key>"，与 ChangeItem.ref() 一致；
值为 None 表示该键当前不存在。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

CheckFn = Callable[[dict, dict], "str | None"]
_REGISTRY: dict[str, CheckFn] = {}


def register(name: str) -> Callable[[CheckFn], CheckFn]:
    def deco(fn: CheckFn) -> CheckFn:
        _REGISTRY[name] = fn
        return fn

    return deco


@dataclass
class Invariant:
    name: str
    refs: list[str]  # 涉及哪些全局键引用
    params: dict

    @classmethod
    def from_row(cls, row: dict) -> "Invariant":
        return cls(
            name=str(row["name"]),
            refs=[str(r) for r in row.get("refs", [])],
            params=dict(row.get("params", {})),
        )

    def to_row(self) -> dict:
        return {"name": self.name, "refs": list(self.refs), "params": dict(self.params)}


def check_invariant(inv: Invariant, values: dict) -> str | None:
    """返回 None 表示满足；否则返回人类可读的违例说明。"""
    fn = _REGISTRY.get(inv.name)
    if fn is None:
        return f"未知不变量类型: {inv.name}"
    return fn(values, inv.params)


def _present_int(values: dict, ref: str) -> int | None:
    v = values.get(ref)
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


@register("ordered_pair")
def _ordered_pair(values: dict, p: dict) -> str | None:
    """a <= b 的成对约束（演示 pool_size <= pool_max_order）。"""
    a = _present_int(values, p["a"])
    b = _present_int(values, p["b"])
    if a is None or b is None:
        return f"{p['a']} 或 {p['b']} 缺失/非整数，无法满足 {p.get('label', '有序约束')}"
    if a > b:
        return (
            f"{p.get('label', '有序约束')} 被破坏: {p['a']}={a} 大于 {p['b']}={b}"
        )
    return None


@register("unique_values")
def _unique_values(values: dict, p: dict) -> str | None:
    """一组引用的值必须互不相同（演示跨主机监听端口唯一）。"""
    seen: dict[str, str] = {}
    missing = []
    for ref in p["refs"]:
        v = values.get(ref)
        if v is None:
            missing.append(ref)
            continue
        if v in seen:
            return (
                f"{p.get('label', '唯一性约束')} 被破坏: {seen[v]} 与 {ref} 同为 {v}"
            )
        seen[v] = ref
    if missing:
        return f"以下键缺失，无法校验 {p.get('label', '唯一性约束')}: {', '.join(missing)}"
    return None
