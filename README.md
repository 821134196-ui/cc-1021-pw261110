# configctl — 本地配置变更执行器

一个演示“预演 → 核对 → 执行 → 续跑”完整生命周期的本地配置变更工具。
核心命题：**预演时生成的差异会在正式执行前过期**（有人单独登录机器改了配置），
所以执行前必须逐键重新核对当前值，而不是相信整份文件的最后修改时间。

## 快速开始

```bash
# 端到端演示（自动重建 demo/runtime，可反复运行）
python3 demo/run_demo.py

# 单元测试
python3 -m unittest discover -s tests -v

# 手动使用 CLI
python3 -m configctl plan specs/batch-001.json --store demo/runtime/hosts --artifacts demo/runtime/artifacts
python3 -m configctl reconcile --store demo/runtime/hosts
python3 -m configctl apply --store demo/runtime/hosts
python3 -m configctl show journal
```

## 三态核对模型

执行前对计划中的**每个键**重新读取当前值，独立判定：

| 判定 | 条件 | 处置 |
| --- | --- | --- |
| `already_target` | 当前值 == 目标值 | 跳过（之前部分执行过，或被人手改到一致） |
| `safe` | 当前值 == 预演基线 | 可以安全执行 |
| `drifted` | 当前值既非基线也非目标 | **拒绝覆盖**，必须重新预演 |
| `blocked` | 依赖项处于漂移/阻塞/失败 | 依赖满足前不动 |
| `invariant_violation` | 执行将破坏跨项不变量 | 拒绝执行，附违例原因 |

一批变更允许部分执行：再次运行时安全项继续推进、已达成的跳过、漂移的隔离，
不需要整批重来。

## 为什么不能只对比文件的最后修改时间

文件是容器，**键才是变更单位**。mtime（以及整文件哈希）有两个方向的失效，
`demo/run_demo.py` 的第 ⑥ 节分别演示：

1. **假阳性**：同文件里一个无人托管的键被改（如 `log.level=debug`），mtime 变了，
   但本批次托管的 4 个键一个都没动。只看 mtime 会误判整批过期、被迫全部重新预演；
   逐键核对正确识别为全部 `already_target`。
2. **假阴性**：托管键被手改后用 `touch` 把 mtime 拨回旧值（编辑器保存、rsync、
   包管理器都可能重写时间戳），mtime 看起来“没动过”，内容却已经漂移。
   逐键比值立刻发现，mtime 核对会直接放行一次危险写入。

互相依赖的配置项让问题更尖锐：`pool.pool_size` 与 `pool.pool_max_order`
在**同一个文件**里，任何一次同文件编辑都会同时刷新这两个键所在文件的 mtime，
但其中只有一个键可能真的被改——mtime 对“键级”的依赖关系完全没有表达能力。

## 依赖与不变量

规格（见 `specs/batch-001.json`）支持两类跨项约束：

- **执行顺序依赖（`deps`）**：拓扑排序保证 `pool_max_order` 先抬高、`pool_size`
  后扩容；上游漂移时下游标记 `blocked`。
- **不变量（`invariants`）**：
  - `ordered_pair`：`pool_size <= pool_max_order`，目标投影非法的计划在预演阶段拒绝生成；
  - `unique_values`：三台机器监听端口互不相同，校验范围包含**本批次不管理的机器**
    （别人的机器也可能抢占你的目标端口）。

核对时不变量跑两个视图：

- *本轮执行后投影*：现在 apply，世界会变成什么样——违例则把可推进项降级为
  `invariant_violation`；
- *旧目标假设投影*：漂移项若按旧目标继续推进是否还成立——不成立则在漂移项上
  标注“旧目标已失效”，告诉操作者重新预演时连目标值都要改，而不只是刷新基线。

## 安全语义

- **逐键基线 + 值哈希**：计划 JSON 记录每个键预演时刻的 baseline；mtime 仅作信息留存，
  不参与任何判定。
- **同文件分组原子写**：一个文件内的多个键在内存里改完，临时文件 + `os.replace`
  一次落盘，读侧不会看到半份文件；故障注入点在整组写入之前，
  保证“落盘必有审计记录”。
- **写后回读**：每项写入后立即重新读取验证，不符则记 `apply_failed`，绝不假称成功。
- **只追加审计日志**：每个计划一个 JSONL journal（`apply_start` / `applied` /
  `apply_failed` / `fault_injected` / `apply_done`），断点续跑和事后审计都基于它。
- **漂移绝不覆盖**：工具永远不会拿陈旧基线去覆盖别人刚做的人工修改。

## 目录结构

```
configctl/
  models.py       变更项/核对结果数据模型与状态常量
  configfile.py   INI 往返解析（保留注释与未托管行）+ 原子写入
  invariants.py   不变量注册表（ordered_pair / unique_values）
  storage.py      主机名 -> 本地目录的存储抽象（真实环境替换为 SSH/配置中心）
  planner.py      预演：拓扑排序、不变量双校验、逐键基线捕获
  executor.py     三态核对、依赖传播、不变量投影、分组原子写、续跑
  journal.py      JSONL 审计日志
  cli.py          plan / reconcile / apply / show 命令行
specs/            变更规格（合法 + 故意非法各一份）
demo/fixtures/    三台模拟机器的初始配置
demo/run_demo.py  十节端到端演示
tests/            15 个单元测试
```

## 退出码

`0` 全部达成或无安全项待执行；`1` 存在需要重新预演/人工处理的项；
`2` 执行或预演错误；`3` 命令用法错误。
