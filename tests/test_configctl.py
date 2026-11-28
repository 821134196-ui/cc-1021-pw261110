"""configctl 单元测试。运行：python3 -m unittest -v"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from configctl.configfile import ConfigFile
from configctl.executor import AbortAfter, apply_plan, reconcile
from configctl.invariants import check_invariant, Invariant
from configctl.journal import Journal
from configctl.models import ChangeItem, Status
from configctl.planner import PlanError, make_plan, topo_sort
from configctl.storage import HostStore

INI_A = """# edge-a 网关配置
[listener]
port = 8080
workers = 4

[pool]
pool_size = 8
pool_max_order = 32

[log]
level = info
"""

INI_B = INI_A.replace("8080", "8081")
INI_C = INI_A.replace("8080", "9091")


class ConfigFileTest(unittest.TestCase):
    def test_roundtrip_preserves_comments_and_unmanaged_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "g.ini"
            p.write_text(INI_A, encoding="utf-8")
            cfg = ConfigFile.load(p)
            cfg.set("listener", "port", "9090")
            cfg.set("pool", "pool_size", "48")
            cfg.write_atomic()
            text = p.read_text(encoding="utf-8")
            self.assertIn("# edge-a 网关配置", text)
            self.assertIn("port = 9090", text)
            self.assertIn("pool_size = 48", text)
            self.assertIn("workers = 4", text)  # 未托管键原样保留
            self.assertIn("level = info", text)
            # 原文件没有临时残留
            self.assertEqual([x.name for x in Path(td).iterdir()], ["g.ini"])

    def test_set_creates_section_and_key(self) -> None:
        cfg = ConfigFile(Path("x.ini"), INI_A)
        cfg.set("log", "rotate", "daily")
        cfg.set("newsec", "k", "v")
        self.assertEqual(cfg.get("log", "rotate"), "daily")
        self.assertEqual(cfg.get("newsec", "k"), "v")
        rendered = cfg.render()
        self.assertIn("[newsec]", rendered)

    def test_missing_key_returns_none(self) -> None:
        cfg = ConfigFile(Path("x.ini"), INI_A)
        self.assertIsNone(cfg.get("listener", "nope"))
        self.assertIsNone(cfg.get("nope", "port"))


def _item(cid: str, host: str, key: str, desired: str, deps=None, section: str = "pool") -> ChangeItem:
    return ChangeItem(
        id=cid, host=host, file="etc/g.ini", section=section,
        key=key, desired=desired, deps=deps or [],
    )


class TopoTest(unittest.TestCase):
    def test_dependency_order(self) -> None:
        a = _item("a", "h", "pool_max_order", "64")
        b = _item("b", "h", "pool_size", "48", deps=["a"])
        order = topo_sort([b, a])
        self.assertEqual([i.id for i in order], ["a", "b"])

    def test_cycle_rejected(self) -> None:
        a = _item("a", "h", "k1", "1", deps=["b"])
        b = _item("b", "h", "k2", "2", deps=["a"])
        with self.assertRaises(PlanError):
            topo_sort([a, b])

    def test_missing_dep_rejected(self) -> None:
        a = _item("a", "h", "k1", "1", deps=["ghost"])
        with self.assertRaises(PlanError):
            topo_sort([a])


class InvariantsTest(unittest.TestCase):
    def test_ordered_pair(self) -> None:
        inv = Invariant(
            "ordered_pair",
            refs=["h:etc/g.ini/pool.pool_size", "h:etc/g.ini/pool.pool_max_order"],
            params={
                "a": "h:etc/g.ini/pool.pool_size",
                "b": "h:etc/g.ini/pool.pool_max_order",
                "label": "pool 约束",
            },
        )
        self.assertIsNone(check_invariant(inv, {
            "h:etc/g.ini/pool.pool_size": "8",
            "h:etc/g.ini/pool.pool_max_order": "32",
        }))
        reason = check_invariant(inv, {
            "h:etc/g.ini/pool.pool_size": "48",
            "h:etc/g.ini/pool.pool_max_order": "32",
        })
        self.assertIsNotNone(reason)
        self.assertIn("pool 约束", reason)

    def test_unique_values(self) -> None:
        refs = [f"h{i}:etc/g.ini/listener.port" for i in range(3)]
        inv = Invariant("unique_values", refs=refs,
                        params={"refs": refs, "label": "端口唯一"})
        self.assertIsNone(check_invariant(inv, {r: str(9000 + i) for i, r in enumerate(refs)}))
        dup = {r: "9090" for r in refs}
        self.assertIn("端口唯一", check_invariant(inv, dup))


class _Harness:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.hosts = root / "hosts"
        self.art = root / "artifacts"
        for host, ini in (("edge-a", INI_A), ("edge-b", INI_B), ("edge-c", INI_C)):
            d = self.hosts / host / "etc"
            d.mkdir(parents=True)
            (d / "g.ini").write_text(ini, encoding="utf-8")
        self.store = HostStore(self.hosts)

    def cleanup(self) -> None:
        self.tmp.cleanup()

    def spec(self, changes: list[dict], invariants: list[dict] | None = None) -> Path:
        p = Path(self.tmp.name) / "spec.json"
        p.write_text(json.dumps({"batch": "t", "changes": changes,
                                 "invariants": invariants or []}, ensure_ascii=False),
                     encoding="utf-8")
        return p


def _change(cid: str, host: str, section: str, key: str, desired: str, deps=None) -> dict:
    return {
        "id": cid, "host": host, "file": "etc/g.ini",
        "section": section, "key": key, "desired": desired,
        "deps": deps or [],
    }


class ReconcileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = _Harness()

    def tearDown(self) -> None:
        self.h.cleanup()

    def _plan(self, changes, invariants=None):
        return make_plan(self.h.spec(changes, invariants), self.h.store, self.h.art)

    def test_three_way_classification(self) -> None:
        plan = self._plan([
            _change("c1", "edge-a", "listener", "port", "9090"),
            _change("c2", "edge-b", "listener", "port", "9092"),
        ])
        rows = {r.id: r for r in reconcile(plan, self.h.store)}
        self.assertEqual(rows["c1"].status, Status.SAFE)
        self.assertEqual(rows["c2"].status, Status.SAFE)

        # 有人把 edge-a 直接改成目标值 -> 已达目标
        (self.h.hosts / "edge-a" / "etc" / "g.ini").write_text(
            INI_A.replace("8080", "9090"), encoding="utf-8")
        # 有人把 edge-b 改成第三个值 -> 漂移
        (self.h.hosts / "edge-b" / "etc" / "g.ini").write_text(
            INI_B.replace("8081", "7777"), encoding="utf-8")
        rows = {r.id: r for r in reconcile(plan, self.h.store)}
        self.assertEqual(rows["c1"].status, Status.ALREADY)
        self.assertEqual(rows["c2"].status, Status.DRIFTED)

    def test_drift_does_not_depend_on_mtime(self) -> None:
        import os
        plan = self._plan([_change("c1", "edge-b", "listener", "port", "9092")])
        ref = self.h.hosts / "edge-a" / "etc" / "g.ini"
        target = self.h.hosts / "edge-b" / "etc" / "g.ini"
        target.write_text(INI_B.replace("8081", "7777"), encoding="utf-8")
        os.utime(target, (ref.stat().st_atime, ref.stat().st_mtime))  # 伪造 mtime
        rows = reconcile(plan, self.h.store)
        self.assertEqual(rows[0].status, Status.DRIFTED)

    def test_blocked_by_dependency(self) -> None:
        plan = self._plan([
            _change("c3", "edge-a", "pool", "pool_max_order", "64"),
            _change("c4", "edge-a", "pool", "pool_size", "48", deps=["c3"]),
        ])
        # 让 c3 漂移 -> c4 必须被依赖阻塞
        (self.h.hosts / "edge-a" / "etc" / "g.ini").write_text(
            INI_A.replace("pool_max_order = 32", "pool_max_order = 99"),
            encoding="utf-8")
        rows = {r.id: r for r in reconcile(plan, self.h.store)}
        self.assertEqual(rows["c3"].status, Status.DRIFTED)
        self.assertEqual(rows["c4"].status, Status.BLOCKED)
        self.assertIn("c3", rows["c4"].detail)

    def test_target_invariant_violation_rejects_plan(self) -> None:
        inv = [{
            "name": "ordered_pair",
            "refs": ["edge-a:etc/g.ini/pool.pool_size",
                     "edge-a:etc/g.ini/pool.pool_max_order"],
            "params": {
                "a": "edge-a:etc/g.ini/pool.pool_size",
                "b": "edge-a:etc/g.ini/pool.pool_max_order",
                "label": "pool 约束",
            },
        }]
        with self.assertRaises(PlanError):
            self._plan([
                _change("b1", "edge-a", "pool", "pool_max_order", "64"),
                _change("b2", "edge-a", "pool", "pool_size", "128", deps=["b1"]),
            ], invariants=inv)

    def test_hypothetical_invariant_marks_stale_target(self) -> None:
        """edge-c 抢占 edge-b 的目标端口：漂移项的旧目标应被标注失效。"""
        inv = [{
            "name": "unique_values",
            "refs": [
                "edge-a:etc/g.ini/listener.port",
                "edge-b:etc/g.ini/listener.port",
                "edge-c:etc/g.ini/listener.port",
            ],
            "params": {
                "label": "端口唯一",
                "refs": [
                    "edge-a:etc/g.ini/listener.port",
                    "edge-b:etc/g.ini/listener.port",
                    "edge-c:etc/g.ini/listener.port",
                ],
            },
        }]
        plan = self._plan([
            _change("c1", "edge-a", "listener", "port", "9090"),
            _change("c2", "edge-b", "listener", "port", "9092"),
        ], invariants=inv)
        # edge-b 漂移
        (self.h.hosts / "edge-b" / "etc" / "g.ini").write_text(
            INI_B.replace("8081", "7777"), encoding="utf-8")
        # edge-c 抢占 9092
        (self.h.hosts / "edge-c" / "etc" / "g.ini").write_text(
            INI_C.replace("9091", "9092"), encoding="utf-8")
        rows = {r.id: r for r in reconcile(plan, self.h.store)}
        self.assertEqual(rows["c2"].status, Status.DRIFTED)
        self.assertIn("旧目标已失效", rows["c2"].detail)
        # edge-a 的变更本身仍可安全推进（本轮投影不违例）
        self.assertEqual(rows["c1"].status, Status.SAFE)


class ApplyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.h = _Harness()

    def tearDown(self) -> None:
        self.h.cleanup()

    def _plan(self):
        return make_plan(self.h.spec([
            _change("c3", "edge-a", "pool", "pool_max_order", "64"),
            _change("c4", "edge-a", "pool", "pool_size", "48", deps=["c3"]),
            _change("c6", "edge-b", "log", "level", "warn"),
        ]), self.h.store, self.h.art)

    def test_partial_apply_and_resume_with_fault(self) -> None:
        plan = self._plan()
        journal = Journal(self.h.art / "j.jsonl")
        with self.assertRaises(AbortAfter):
            apply_plan(plan, self.h.store, journal, fail_after=2)

        # edge-a 整组（2 项）已落盘；edge-b 完全未动
        text_a = (self.h.hosts / "edge-a" / "etc" / "g.ini").read_text(encoding="utf-8")
        self.assertIn("pool_max_order = 64", text_a)
        self.assertIn("pool_size = 48", text_a)
        text_b = (self.h.hosts / "edge-b" / "etc" / "g.ini").read_text(encoding="utf-8")
        self.assertIn("level = info", text_b)
        self.assertEqual(journal.applied_ids(), {"c3", "c4"})

        # 续跑：已达成的跳过，剩余安全项继续
        summary = apply_plan(plan, self.h.store, journal)
        self.assertEqual(set(summary["applied"]), {"c6"})
        self.assertEqual(set(summary["skipped"]), {"c3", "c4"})
        text_b = (self.h.hosts / "edge-b" / "etc" / "g.ini").read_text(encoding="utf-8")
        self.assertIn("level = warn", text_b)

    def test_drifted_item_never_overwritten(self) -> None:
        plan = self._plan()
        journal = Journal(self.h.art / "j.jsonl")
        # 先制造 edge-b 漂移
        (self.h.hosts / "edge-b" / "etc" / "g.ini").write_text(
            INI_B.replace("level = info", "level = error"), encoding="utf-8")
        summary = apply_plan(plan, self.h.store, journal)
        self.assertIn("c6", summary["stale"])
        text_b = (self.h.hosts / "edge-b" / "etc" / "g.ini").read_text(encoding="utf-8")
        self.assertIn("level = error", text_b)  # 人工值被保留
        # edge-a 不受影响，照常完成
        self.assertEqual(set(summary["applied"]), {"c3", "c4"})


if __name__ == "__main__":
    unittest.main()
