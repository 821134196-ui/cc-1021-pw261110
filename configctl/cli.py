"""configctl 命令行入口。

子命令：
  plan        预演：读取规格，逐键捕获基线，生成计划 JSON
  reconcile   只核对不执行：把每台机器每个键分成三态
  apply       核对并执行可安全推进的项，支持续跑
  show        打印计划内容 / 审计日志
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .executor import AbortAfter, apply_plan, latest_plan_path, reconcile
from .journal import Journal
from .planner import PlanError, make_plan
from .storage import HostStore

# 退出码：0=全部达成/无安全项；1=有漂移需重新预演；2=执行/校验错误；3=用法错误
EXIT_OK = 0
EXIT_STALE = 1
EXIT_ERROR = 2
EXIT_USAGE = 3

_STATUS_LABEL = {
    "safe": ("可安全执行", "\033[32m"),          # 绿
    "already_target": ("已达目标", "\033[36m"),  # 青
    "drifted": ("需要重新预演", "\033[33m"),     # 黄
    "blocked": ("依赖阻塞", "\033[35m"),         # 紫
    "invariant_violation": ("不变量违例", "\033[31m"),  # 红
    "failed": ("执行失败", "\033[31m"),
}
_RESET = "\033[0m"


def _status_text(status: str, color: bool) -> str:
    label, green = _STATUS_LABEL.get(status, (status, ""))
    if not color:
        return label
    return f"{green}{label}{_RESET}"


def print_recon_table(rows: list[dict], color: bool = True) -> None:
    headers = ["变更项", "主机:文件/节.键", "基线值", "当前值", "目标值", "判定"]
    widths = [10, 42, 12, 12, 12, 14]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        line = "  ".join(
            str(v).ljust(w)
            for v, w in zip(
                [
                    r["id"],
                    r["ref"],
                    r["baseline"] if r["baseline"] is not None else "<缺失>",
                    r["current"] if r["current"] is not None else "<缺失>",
                    r["desired"],
                    _status_text(r["status"], color),
                ],
                widths,
            )
        )
        print(line)
        if r.get("detail"):
            print(f"    ↳ {r['detail']}")


def _print_plan_diff(plan: dict, color: bool) -> None:
    print("预演差异（逐键基线 -> 目标值）:")
    for row in plan["changes"]:
        change = "无变化" if row["baseline"] == row["desired"] else f"{row['baseline']!r} -> {row['desired']!r}"
        print(f"  [{row['id']}] {row['host']}:{row['file']}/{row['section']}.{row['key']}: {change}")
        print(f"      基线哈希={row['baseline_hash']}  文件mtime(仅记录,不参与核对)={row['mtime_at_plan']}")


def _load_plan(path: str | None, artifacts: str) -> dict:
    p = Path(path) if path else latest_plan_path(artifacts)
    return json.loads(p.read_text(encoding="utf-8")), p


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="configctl", description="本地配置变更执行器")
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="预演并生成计划")
    p_plan.add_argument("spec", help="变更规格 JSON")
    p_plan.add_argument("--store", required=True, help="模拟主机根目录")
    p_plan.add_argument("--artifacts", default="artifacts", help="计划输出目录")

    p_rec = sub.add_parser("reconcile", help="只核对不执行")
    p_rec.add_argument("plan", nargs="?", help="计划 JSON（默认取最新）")
    p_rec.add_argument("--store", required=True)
    p_rec.add_argument("--artifacts", default="artifacts")

    p_apply = sub.add_parser("apply", help="核对并执行安全项")
    p_apply.add_argument("plan", nargs="?")
    p_apply.add_argument("--store", required=True)
    p_apply.add_argument("--artifacts", default="artifacts")
    p_apply.add_argument(
        "--fail-after", type=int, default=None,
        help="故障注入：成功应用 N 项后中断（用于演示部分执行/续跑）",
    )

    p_show = sub.add_parser("show", help="查看计划或审计日志")
    p_show.add_argument("what", choices=["plan", "journal"])
    p_show.add_argument("plan", nargs="?")
    p_show.add_argument("--artifacts", default="artifacts")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    color = not args.no_color

    if args.cmd == "plan":
        store = HostStore(args.store)
        try:
            plan = make_plan(args.spec, store, args.artifacts)
        except (PlanError, ValueError, FileNotFoundError) as exc:
            print(f"预演失败: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"计划已生成: {plan['plan_path']}  (id={plan['plan_id']})")
        _print_plan_diff(plan, color)
        return EXIT_OK

    if args.cmd == "reconcile":
        try:
            plan, path = _load_plan(args.plan, args.artifacts)
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            print(f"读取计划失败: {exc}", file=sys.stderr)
            return EXIT_USAGE
        store = HostStore(args.store)
        rows = [r.to_row() for r in reconcile(plan, store)]
        print(f"核对计划 {path.name}（只核对，不执行）:")
        print_recon_table(rows, color)
        stale = [r for r in rows if r["status"] not in ("safe", "already_target")]
        if stale:
            print(f"\n{len(stale)} 项无法直接执行，需要重新预演或人工处理。")
            return EXIT_STALE
        print("\n全部项目标已达成或可安全执行。")
        return EXIT_OK

    if args.cmd == "apply":
        try:
            plan, path = _load_plan(args.plan, args.artifacts)
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            print(f"读取计划失败: {exc}", file=sys.stderr)
            return EXIT_USAGE
        store = HostStore(args.store)
        journal = Journal(Path(args.artifacts) / f"{plan['plan_id']}.journal.jsonl")
        try:
            summary = apply_plan(plan, store, journal, fail_after=args.fail_after)
        except AbortAfter as exc:
            print(f"执行中断: {exc}", file=sys.stderr)
            print("已完成的变更已落盘并记录在审计日志，重新运行可续跑。", file=sys.stderr)
            return EXIT_ERROR
        except FileNotFoundError as exc:
            print(f"执行失败: {exc}", file=sys.stderr)
            return EXIT_ERROR

        print(f"执行计划 {path.name}:")
        print_recon_table(summary["results"], color)
        print(
            f"\n应用 {len(summary['applied'])} 项，"
            f"已达目标跳过 {len(summary['skipped'])} 项，"
            f"未执行 {len(summary['stale'])} 项。"
        )
        print(f"审计日志: {journal.path}")
        return EXIT_STALE if summary["stale"] else EXIT_OK

    if args.cmd == "show":
        if args.what == "plan":
            plan, path = _load_plan(args.plan, args.artifacts)
            print(path.read_text(encoding="utf-8"))
        else:
            plan, path = _load_plan(args.plan, args.artifacts)
            journal = Journal(Path(args.artifacts) / f"{plan['plan_id']}.journal.jsonl")
            for event in journal.events():
                print(json.dumps(event, ensure_ascii=False))
        return EXIT_OK

    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
