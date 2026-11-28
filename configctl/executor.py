"""执行器：执行前逐键核对，三态分类，部分执行可续跑。

核对分类（每个变更项独立判定，不看文件 mtime）：
  already_target       当前值 == 目标值：跳过，记为已达成
  safe                 当前值 == 预演基线：预演后没人动过，可安全执行
  drifted              当前值既非基线也非目标：必须重新预演
  blocked              依赖项未满足（漂移/阻塞/失败），本轮不能动
  invariant_violation  执行将破坏跨项不变量

应用阶段按 (主机, 文件) 分组，每个文件只做一次原子写入；
同一文件内多个键要么一起生效，要么都不生效。
"""
from __future__ import annotations

from pathlib import Path

from .configfile import ConfigFile
from .invariants import Invariant, check_invariant
from .journal import Journal
from .models import ChangeItem, ReconItem, Status
from .storage import HostStore


class AbortAfter(Exception):
    """故障注入：模拟批次执行到一半进程崩溃 / 网络中断。"""


def _load(plan: dict) -> tuple[list[ChangeItem], list[Invariant]]:
    items = [ChangeItem.from_row(row) for row in plan["changes"]]
    invariants = [Invariant.from_row(row) for row in plan.get("invariants", [])]
    return items, invariants


def reconcile(plan: dict, store: HostStore) -> list[ReconItem]:
    items, invariants = _load(plan)
    by_id = {it.id: it for it in items}
    managed_refs = {it.ref() for it in items}

    # ---- 第一步：逐键核对当前值，做三态分类 ----
    recon: dict[str, ReconItem] = {}
    current_values: dict[str, str | None] = {}

    # 不变量可能引用本批次不管理的键（如别的机器上的端口），先读进来
    for inv in invariants:
        for ref in inv.refs:
            if ref in current_values or ref in managed_refs:
                continue
            host, rest = ref.split(":", 1)
            rel_file, section_key = rest.rsplit("/", 1)
            section, key = section_key.split(".", 1)
            current_values[ref] = store.read_value(host, rel_file, section, key)
    for it in items:
        current = store.read_value(it.host, it.file, it.section, it.key)
        current_values[it.ref()] = current
        if current == it.desired:
            status, detail = Status.ALREADY, "当前值已等于目标值"
        elif current == it.baseline:
            status, detail = Status.SAFE, "当前值与预演基线一致，可安全执行"
        else:
            status = Status.DRIFTED
            detail = (
                f"当前值 {current!r} 既不等于基线 {it.baseline!r}，"
                f"也不等于目标 {it.desired!r}，预演已过期，需要重新预演"
            )
        recon[it.id] = ReconItem(
            id=it.id,
            host=it.host,
            ref=it.ref(),
            desired=it.desired,
            baseline=it.baseline,
            current=current,
            status=status,
            detail=detail,
            deps=list(it.deps),
        )

    # ---- 第二步：依赖传播（计划本身已是拓扑序）----
    for it in items:
        r = recon[it.id]
        if r.status in (Status.DRIFTED, Status.BLOCKED, Status.VIOLATION):
            continue
        bad_deps = [
            d for d in it.deps if recon[d].status not in Status.OK_STATES
        ]
        if bad_deps:
            r.status = Status.BLOCKED
            r.detail = (
                f"依赖项未满足: {', '.join(f'{d}({recon[d].status})' for d in bad_deps)}"
            )

    # ---- 第三步：在两种投影状态上校验不变量 ----
    # 视图一“本轮执行后”：可推进的键取目标值，其余取当前值——现在 apply 世界会变成什么样
    projected = dict(current_values)
    for it in items:
        if recon[it.id].status in Status.OK_STATES:
            projected[it.ref()] = it.desired

    # 视图二“漂移项按旧目标推进”：把漂移/阻塞项也替换成旧目标值，
    # 用于回答“等这些项重新预演后，旧目标现在还成立吗”——
    # 典型场景：目标端口已被别的机器抢占，即便漂移消失也不能再写旧目标。
    hypothetical = dict(projected)
    for it in items:
        if recon[it.id].status not in Status.OK_STATES:
            hypothetical[it.ref()] = it.desired

    def _mark(inv: "Invariant", reason: str, view: str, ok_downgrade: bool) -> None:
        for ref in inv.refs:
            owner = next((it for it in items if it.ref() == ref), None)
            if owner is None:
                continue
            r = recon[owner.id]
            if ok_downgrade and r.status in (Status.SAFE, Status.ALREADY):
                r.status = Status.VIOLATION
                r.detail = f"执行将违反不变量: {reason}"
            elif r.status not in Status.OK_STATES:
                prefix = "本轮执行将违反" if view == "projected" else "旧目标已失效"
                r.detail = f"{r.detail}；且{prefix}不变量: {reason}"

    for inv in invariants:
        reason = check_invariant(inv, projected)
        if reason:
            _mark(inv, reason, view="projected", ok_downgrade=True)
            continue
        reason = check_invariant(inv, hypothetical)
        if reason:
            _mark(inv, reason, view="hypothetical", ok_downgrade=False)

    return [recon[it.id] for it in items]


def apply_plan(
    plan: dict,
    store: HostStore,
    journal: Journal,
    fail_after: int | None = None,
) -> dict:
    """按核对结果执行。返回汇总；fail_after 用于演示中途失败后的部分执行。"""
    items, _ = _load(plan)
    results = reconcile(plan, store)
    by_id = {it.id: it for it in items}
    result_by_id = {r.id: r for r in results}

    journal.append("apply_start", plan_id=plan["plan_id"])
    applied: list[str] = []
    skipped: list[str] = []
    stale: list[str] = []

    for r in results:
        if r.status == Status.ALREADY:
            skipped.append(r.id)
        elif r.status != Status.SAFE:
            stale.append(r.id)

    # 只取仍可安全执行的项，保持拓扑序，按 (主机, 文件) 分组原子写
    safe_items = [it for it in items if result_by_id[it.id].status == Status.SAFE]
    groups: dict[tuple[str, str], list[ChangeItem]] = {}
    for it in safe_items:
        groups.setdefault((it.host, it.file), []).append(it)

    for (host, rel_file), group in groups.items():
        # 故障注入在整组写入之前触发：同文件多键是一个原子组，
        # 要么整组落盘并逐条记日志，要么整组不动，不允许“写了但没记账”。
        if fail_after is not None and len(applied) + len(group) > fail_after:
            journal.append(
                "fault_injected", plan_id=plan["plan_id"],
                after=fail_after, pending_group=[it.id for it in group],
            )
            raise AbortAfter(
                f"故障注入：已成功应用 {fail_after} 项后中断，"
                f"剩余 {len(safe_items) - len(applied)} 项未执行"
            )

        cfg: ConfigFile = store.open_file(host, rel_file)
        for it in group:
            cfg.set(it.section, it.key, it.desired)
        cfg.write_atomic()

        # 写后立即回读验证，防止写入与预期不符却被当成成功
        for it in group:
            actual = store.read_value(it.host, it.file, it.section, it.key)
            if actual != it.desired:
                result_by_id[it.id].status = Status.FAILED
                result_by_id[it.id].detail = f"写后回读为 {actual!r}，期望 {it.desired!r}"
                journal.append(
                    "apply_failed", id=it.id, ref=it.ref(), actual=actual,
                    expected=it.desired,
                )
                continue
            applied.append(it.id)
            journal.append(
                "applied", id=it.id, host=host, file=rel_file,
                section=it.section, key=it.key,
                baseline=it.baseline, desired=it.desired,
            )

    journal.append(
        "apply_done", plan_id=plan["plan_id"],
        applied=applied, skipped=skipped, stale=stale,
    )
    return {
        "applied": applied,
        "skipped": skipped,
        "stale": stale,
        "results": [result_by_id[it.id].to_row() for it in items],
    }


def latest_plan_path(artifacts_dir: str | Path) -> Path:
    plans = sorted(Path(artifacts_dir).glob("plan-*.json"))
    if not plans:
        raise FileNotFoundError(f"{artifacts_dir} 下没有计划文件")
    return plans[-1]
