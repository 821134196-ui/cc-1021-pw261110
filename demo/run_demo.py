#!/usr/bin/env python3
"""端到端演示脚本。

场景：三台模拟机器 edge-a / edge-b / edge-c 上的网关 INI 配置，
一批 6 项变更（含一个强依赖和两个跨项不变量）。

运行：python3 demo/run_demo.py
脚本会在 demo/runtime/ 下重建工作副本，可反复运行。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "demo" / "runtime"
HOSTS = RUNTIME / "hosts"
ARTIFACTS = RUNTIME / "artifacts"
STORE_ARG = str(HOSTS)
ART_ARG = str(ARTIFACTS)


def banner(num: str, title: str) -> None:
    print("\n" + "=" * 78)
    print(f" {num}  {title}")
    print("=" * 78)


def note(text: str) -> None:
    print(f"\n--- {text}")


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-u", "-m", "configctl", *args]
    # 合并 stderr 到 stdout，避免两条管道缓冲导致输出交错
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout, end="", flush=True)
    if check and proc.returncode != 0:
        raise SystemExit(f"命令失败(exit={proc.returncode}): {' '.join(cmd)}")
    return proc


def set_key(host: str, section: str, key: str, value: str) -> None:
    """模拟有人直接登录机器手改配置（绕过本工具）。"""
    path = HOSTS / host / "etc" / "gateway.ini"
    lines = path.read_text(encoding="utf-8").splitlines()
    out, cur, done = [], "", False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            cur = stripped[1:-1].strip()
        if cur == section and "=" in stripped and stripped.split("=", 1)[0].strip() == key:
            indent = line[: len(line) - len(line.lstrip())]
            line = f"{indent}{key} = {value}"
            done = True
        out.append(line)
    if not done:
        raise SystemExit(f"手改失败：{host} 找不到 [{section}] {key}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def reset_mtime(host: str, reference: Path) -> None:
    """把文件 mtime 拨回参照文件的时间——证明 mtime 可以被任意伪造。"""
    target = HOSTS / host / "etc" / "gateway.ini"
    os.utime(target, (reference.stat().st_atime, reference.stat().st_mtime))


def snapshot_mtimes() -> dict[str, float]:
    return {
        host: (HOSTS / host / "etc" / "gateway.ini").stat().st_mtime
        for host in ("edge-a", "edge-b", "edge-c")
    }


def show_file(host: str) -> None:
    print(f"\n[{host}] etc/gateway.ini 当前内容：")
    print((HOSTS / host / "etc" / "gateway.ini").read_text(encoding="utf-8"), end="")


def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    shutil.copytree(ROOT / "demo" / "fixtures", HOSTS)
    ARTIFACTS.mkdir(parents=True)

    banner("①", "初始状态：三台机器的真实配置")
    for host in ("edge-a", "edge-b", "edge-c"):
        show_file(host)
    mtime_before = snapshot_mtimes()
    note("注意：预演还没开始，先记下各文件的 mtime 作为后面的对照。")

    banner("②", "预演（plan）：逐键捕获基线，目标状态过不变量，拓扑排序")
    run(["plan", "specs/batch-001.json", "--store", STORE_ARG, "--artifacts", ART_ARG])
    note(
        "计划里每个键都记录了 baseline（预演时的当前值）和值哈希；\n"
        "    mtime 只作为信息留存，不参与后续任何核对。\n"
        "    c4 依赖 c3：pool_size 扩容前必须先抬高 pool_max_order，顺序由拓扑排序保证。"
    )

    banner("③", "非法规格在预演阶段就被拒绝（pool_size=128 > pool_max_order=64）")
    proc = run(
        ["plan", "specs/batch-bad.json", "--store", STORE_ARG, "--artifacts", ART_ARG],
        check=False,
    )
    assert proc.returncode == 2, "非法规格应当被拒绝"
    print(proc.stderr, end="", flush=True)
    note("目标状态投影到不变量上即不合法，这种计划根本不会生成，更不可能执行。")

    banner("④", "第一次执行：故障注入，edge-a 整组落盘后进程崩溃 -> 批次只完成一部分")
    proc = run(
        ["apply", "--store", STORE_ARG, "--artifacts", ART_ARG, "--fail-after", "4"],
        check=False,
    )
    assert proc.returncode == 2
    show_file("edge-a")
    note(
        "同文件内的键按 (主机,文件) 分组、一次原子写入；故障在跨越边界的下一组写入前触发，\n"
        "    已落盘的 4 项逐条写入 JSONL 审计日志，edge-b 的 2 项完全未动。"
    )

    banner("⑤", "再次运行：先核对再执行，已达目标的跳过，安全的继续推进（续跑）")
    run(["apply", "--store", STORE_ARG, "--artifacts", ART_ARG])
    show_file("edge-a")
    show_file("edge-b")
    note(
        "三态分类在这里生效：已经是目标值的项判 already_target 直接跳过，\n"
        "    与基线一致的项判 safe 继续执行，不需要从头重来。"
    )

    banner("⑥", "有人绕过工具单独改机器：制造两类漂移，并演示为什么不能只看文件 mtime")
    note("情形 A（mtime 假阳性）：只动 edge-a 文件里一个【无人托管】的键 log.level")
    set_key("edge-a", "log", "level", "debug")
    mtime_a = HOSTS / "edge-a" / "etc" / "gateway.ini"
    print(f"edge-a 文件 mtime 已变化: {mtime_before['edge-a']:.6f} -> {mtime_a.stat().st_mtime:.6f}")
    note(
        "如果只对比整份文件的最后修改时间，会判定 edge-a 上 c1/c3/c4/c5 全部过期；\n"
        "    逐键核对发现这些托管键的当前值仍等于基线（现已等于目标），全部判 already_target。"
    )

    note("情形 B（mtime 假阴性）：手改 edge-b 的【托管键】port=9092->7777，再把 mtime 拨回旧值")
    edge_a_file = HOSTS / "edge-a" / "etc" / "gateway.ini"
    old_b = mtime_before["edge-b"]
    set_key("edge-b", "listener", "port", "7777")
    reset_mtime("edge-b", edge_a_file)  # 借用一个“看起来正常”的时间
    print(f"edge-b 真实端口已被改为 7777，但 mtime 被拨回: { (HOSTS/'edge-b'/'etc'/'gateway.ini').stat().st_mtime:.6f}（预演前为 {old_b:.6f}）")
    note(
        "mtime 完全可以被 touch/编辑器/同步工具重写，它和配置内容没有因果关系；\n"
        "    只看 mtime 会以为文件没动过，逐键值核对立刻抓到 port 漂移。"
    )

    note("情形 C（漂移让旧目标失效）：另一台机器 edge-c 被人改成 9092，正好抢占了 edge-b 的目标端口")
    set_key("edge-c", "listener", "port", "9092")
    print("edge-c listener.port: 9091 -> 9092（人工修改，本批次不管理这台机器）")

    proc = run(
        ["reconcile", "--store", STORE_ARG, "--artifacts", ART_ARG], check=False
    )
    assert proc.returncode == 1
    note(
        "结论：文件是容器，键才是变更单位。mtime 既会把无关键的修改误报为过期（假阳性），\n"
        "    也会在内容真被改掉时漏报（假阴性）；整份文件哈希同理。可靠的核对只能逐键比值。"
    )

    banner("⑦", "带着漂移再次执行：漂移项不会被覆盖，安全项照常完成（部分执行语义）")
    proc = run(["apply", "--store", STORE_ARG, "--artifacts", ART_ARG], check=False)
    assert proc.returncode == 1
    note(
        "c2 判 drifted 被拒绝执行——工具绝不拿陈旧基线去覆盖别人刚做的修改；\n"
        "    且它还被标上不变量原因：即便强行写成 9092，也会和 edge-c 的现状撞端口。\n"
        "    这一批停在“部分完成”的稳定状态，等待重新预演/人工处理。"
    )

    banner("⑧", "重新预演：新基线反映现实，目标投影仍与 edge-c 现状冲突 -> 拒绝生成计划")
    proc = run(
        ["plan", "specs/batch-001.json", "--store", STORE_ARG, "--artifacts", ART_ARG],
        check=False,
    )
    assert proc.returncode == 2
    note(
        "重新预演不是走形式：它把 edge-c 的现状（9092，计划外的键也会被不变量读取）代入\n"
        "    跨主机端口唯一约束，发现 edge-b 的旧目标 9092 已被占用——必须人工裁决\n"
        "    （让 edge-c 挪走，或给 edge-b 换一个目标端口并更新规格），工具拒绝自动推进。"
    )

    banner("⑨", "人工裁决：确认 edge-b 改用空闲端口 9100，更新规格后重新预演并收敛")
    spec_path = ROOT / "specs" / "batch-001.json"
    import json

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    for ch in spec["changes"]:
        if ch["id"] == "c2":
            ch["desired"] = "9100"
    fixed_spec = RUNTIME / "batch-001-fixed.json"
    fixed_spec.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    run(["plan", str(fixed_spec), "--store", STORE_ARG, "--artifacts", ART_ARG])
    run(["apply", "--store", STORE_ARG, "--artifacts", ART_ARG])

    banner("⑩", "审计日志与最终状态")
    run(["show", "journal", "--artifacts", ART_ARG])
    for host in ("edge-a", "edge-b", "edge-c"):
        show_file(host)
    note("每个计划对应一份只追加的 JSONL 日志：applied / apply_failed / fault_injected 全程可追溯。")
    print("\n演示完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
