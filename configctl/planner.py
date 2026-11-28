"""预演器（dry-run）：生成带逐键基线的执行计划。

计划里对每个变更项记录：
- baseline：预演时刻该键的当前值（正式执行前的核对基准）
- value_hash：基线值哈希，方便肉眼比对
- mtime：文件修改时间，仅作信息展示——刻意不参与核对逻辑

同时在“目标投影状态”上跑一遍不变量，目标本身非法的计划直接拒绝生成。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .invariants import Invariant, check_invariant
from .models import ChangeItem
from .storage import HostStore


class PlanError(Exception):
    pass


def topo_sort(items: list[ChangeItem]) -> list[ChangeItem]:
    by_id = {it.id: it for it in items}
    for it in items:
        for dep in it.deps:
            if dep not in by_id:
                raise PlanError(f"变更项 {it.id} 依赖了不存在的项 {dep}")

    order: list[ChangeItem] = []
    state: dict[str, int] = {}  # 0=未访问 1=在栈中 2=完成

    def visit(it: ChangeItem, chain: list[str]) -> None:
        mark = state.get(it.id, 0)
        if mark == 1:
            cycle = " -> ".join(chain + [it.id])
            raise PlanError(f"检测到依赖环: {cycle}")
        if mark == 2:
            return
        state[it.id] = 1
        for dep in it.deps:
            visit(by_id[dep], chain + [it.id])
        state[it.id] = 2
        order.append(it)

    for it in items:
        visit(it, [])
    return order


def _projected_values(items: list[ChangeItem], store: HostStore, extra_refs: list[str]) -> dict:
    """完整目标状态：计划项取 desired，未被计划管理的键取当前值。"""
    values: dict[str, str | None] = {}
    for ref in extra_refs:
        host, rest = ref.split(":", 1)
        rel_file, section_key = rest.rsplit("/", 1)
        section, key = section_key.split(".", 1)
        values[ref] = store.read_value(host, rel_file, section, key)
    for it in items:
        values[it.ref()] = store.read_value(it.host, it.file, it.section, it.key)
    for it in items:
        values[it.ref()] = it.desired  # 目标值覆盖当前值
    return values


def make_plan(
    spec_path: str | Path,
    store: HostStore,
    out_dir: str | Path,
) -> dict:
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    items = [ChangeItem.from_spec(row) for row in spec.get("changes", [])]
    if not items:
        raise PlanError("规格里没有任何变更项")

    ids = [it.id for it in items]
    if len(ids) != len(set(ids)):
        raise PlanError("变更项 id 存在重复")

    ordered = topo_sort(items)

    # 1) 不变量双重校验：
    #    a) 当前世界可能本来就处于非法状态（例如两台机器已撞端口），
    #       只要本批次的目标投影能把它修好，就允许预演——变更本身就是补救；
    #    b) 目标投影若仍违反不变量，计划直接拒绝生成。
    invariants = [Invariant.from_row(row) for row in spec.get("invariants", [])]
    managed_refs = {it.ref() for it in items}
    extra_refs = sorted({r for inv in invariants for r in inv.refs if r not in managed_refs})
    current_state = _projected_values(items, store, extra_refs)
    # _projected_values 会把计划项替换成 desired，这里还原成纯当前状态
    for it in items:
        current_state[it.ref()] = store.read_value(
            it.host, it.file, it.section, it.key
        )

    preexisting_violations = []
    for inv in invariants:
        reason = check_invariant(inv, current_state)
        if reason:
            preexisting_violations.append(reason)

    projected = _projected_values(items, store, extra_refs)
    target_violations = []
    for inv in invariants:
        reason = check_invariant(inv, projected)
        if reason:
            target_violations.append(reason)
    if target_violations:
        raise PlanError(
            "目标状态违反不变量，拒绝预演:\n  - " + "\n  - ".join(target_violations)
        )

    # 2) 逐键捕获基线
    plan_items = []
    for it in ordered:
        baseline = store.read_value(it.host, it.file, it.section, it.key)
        row = it.to_row()
        row["baseline"] = baseline
        row["baseline_hash"] = store.value_hash(baseline)
        row["mtime_at_plan"] = store.file_mtime(it.host, it.file)
        plan_items.append(row)

    now = datetime.now(timezone.utc)
    spec_hash = hashlib.sha256(
        json.dumps(spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    plan_id = f"plan-{now.strftime('%Y%m%dT%H%M%S')}-{spec_hash}"

    plan = {
        "plan_id": plan_id,
        "created_at": now.isoformat(timespec="microseconds"),
        "spec_file": str(spec_path),
        "spec_hash": spec_hash,
        "invariants": [inv.to_row() for inv in invariants],
        "preexisting_violations": preexisting_violations,
        "changes": plan_items,
    }

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    plan_path = out / f"{plan_id}.json"
    plan_path.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    plan["plan_path"] = str(plan_path)
    return plan
