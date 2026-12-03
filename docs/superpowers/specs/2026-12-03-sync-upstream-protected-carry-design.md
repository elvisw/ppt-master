# 设计文档：上游携带式受保护路径豁免

**日期**: 2026-12-03
**状态**: 已实现（`check_upstream_ancestry.py` + 4 个 unittest 用例 + 真实上游合并 A/B 验证）；待带 `ci-maintenance-approved` 标签的维护 PR 合并后重新 dispatch Sync Upstream
**来源**: GitHub Actions 运行 `46907481626`（Sync Upstream，schedule，2026-12-02）

## 背景

运行 `46907481626` 在 `prepare-candidate` 的 "Verify candidate on preparation runner" step
被 trusted checker 拒绝：

- base（fork main）= `33c33a5c7cfb7e1fa9a9ec70d0a1e0a986e71397`
- upstream target 落在 `91be963b`（`fix(console): decode piped stdin as strict UTF-8`）之后
- 失败注解：`The PR changes a protected CI gate file in commit <candidate merge>`

原因不是模型乱改：上游本次修改了 `skills/ppt-master/scripts/console_encoding.py`，该文件
在 `check_upstream_ancestry.py` 的 `PROTECTED_PATHS` 内，但 fork 从未对它做 uvx 适配
（fork 版本与上游 `5860bbe2` 版本逐字相同，无本地 marker/import 需要保留）。真实合并会把
上游改动原样带进 strict sync merge，于是同一个候选同时命中两条规则：

1. `_assert_no_protected_changes` 逐 commit 扫描 `base..head --not target`；strict sync merge
   的 first-parent diff 必然包含上游的 `console_encoding.py` 改动，因此恒拒绝。
2. `_verify_content_boundary` 对非 overlay、非 diverged 路径要求 merge 条目逐字等于 target
   条目，因此候选也不能保留 base 内容。

两者互相排斥：只要上游改动任一 fork 未适配的受保护文件，自动同步就必然失败，普通重跑不收敛。
这与 `2026-09-22-sync-deterministic-exemption-design.md` 记录的 cli.py 死锁同属"受保护路径
与内容边界相撞"一类，只是路径不同（该设计只覆盖两个 cli.py，且第二步尚未落地）。

本地复现（同一候选对象跑两版 checker）：

```
旧 checker（main 33c33a5c 版本）: ::error::The PR changes a protected CI gate file in commit bd158199... exit 1
新 checker（本设计）            : Verified two-parent merge commit bd158199...; Verified upstream content
                                  boundary (14 upstream paths); Verified no post-merge drift; exit 0
```

## 1. 方案

在 `.github/scripts/check_upstream_ancestry.py` 内新增确定性判定，不新增 allowlist、标签、
配置文件或人工判断：

- 新增 `_protected_path_is_carried_from_upstream(repo, merge_commit, path, upstream_target)`：
  只读 Git 对象。target 路径条目不存在（`None`）即返回 `False`；否则返回 merge 条目是否逐字
  等于 target 条目（mode/type/object 三元组）。
- `_assert_no_protected_changes` 增加 `upstream_target` 参数；仅当被扫描 commit 恰好是
  strict sync merge（三字段 `rev-list --parents` 记录，first parent == `base_sha`，
  second parent == `upstream_target`），且该 commit 触达的**每个**受保护路径都满足上述携带
  判定时，跳过该 commit；否则沿用原文案
  `The PR changes a protected CI gate file in commit {commit}` fail-closed。
- `verify_pull_request` 在确认 target（marker + `--expected-target-sha`）之后把 `target`
  传入；两个 marker 未变化的普通 PR 提前返回路径不传参数，行为完全不变。
- 枚举受保护变更改用 `git diff --name-only -z`，避免逐路径判定依赖换行分隔；非 UTF-8 路径
  fail-closed。

判定输入只有 `(base, target, commit, Git 对象)`，同一候选必然得到同一结论，不读工作树、
环境变量、时钟、提交作者或候选可编辑的策略文件。

## 2. 安全边界

- 只容忍"上游拥有且候选未改写"的受保护条目；fork 独有的受保护文件（`cli.py`、两份
  `check_*.py`、`attribution_guard.py` 等）在 target 中不存在，删除或改写仍拒绝。
- 上游删除 fork 侧受保护文件（target 条目为 `None`）不构成携带，仍拒绝。
- 候选把受保护路径解析成任何非 target 内容（fork 适配、部分编辑、恢复 base）都拒绝。
- 仅放行 strict sync merge 本身；merge 之后的 commit（含版本 bump）继续逐 commit 扫描，不能
  借豁免夹带改动；`_verify_post_merge_drift` 保持原样。
- `--allow-protected-changes` 语义不变：维护 PR 仍需 `ci-maintenance-approved` 标签。

## 3. 校验顺序与错误文案

顺序不变：marker/expected target/ancestry → protected 扫描 → strict merge → 版本 bump →
overlay policy → 内容边界 → post-merge drift。新增判定只收窄 protected 扫描的拒绝面，不短路
任何既有门禁；既有错误文案与成功输出文案逐字不变。

## 4. 测试

`skills/ppt-master/scripts/tests/test_check_upstream_ancestry.py` 新增 4 个用例（stdlib
`unittest`，夹具全部在临时目录内合成，不依赖真实上游对象、不发网络请求）：

- 正向：上游修改 `skills/ppt-master/scripts/console_encoding.py`，strict sync merge 原样携带
  → protected 扫描与内容边界通过；
- 负向：merge 把该路径解析成 fork 改写内容 → 拒绝且文案含 `protected`；
- 负向：上游未改动的 fork 受保护文件被 merge 删除（target 无条目）→ 拒绝；
- 负向：通过验证的 merge 之后再有 commit 改动该上游路径 → 拒绝。

回归：`tests.test_check_upstream_ancestry` 全模块、`tests.test_sync_candidate`、
`tests.test_sync_upstream_ownership`、`tests.test_sync_upstream_workflow` 通过。本机 root
环境下两个既有 symlink 子用例（`test_added_deleted_mode_and_symlink_paths_must_match_upstream`、
`test_post_merge_tree_drift_on_added_deleted_mode_and_symlink_paths`）在改动前后同样失败，
与本次改动无关，记录为环境噪声。

端到端：在临时 worktree 对真实上游 `bb99adb6` 做 `git merge --no-ff`、按真实候选更新
`.github/upstream-main.sha` 并把两个 pyproject 版本 bump 到 `0.1.162` 后，用 `base=33c33a5c`
`--expected-target-sha bb99adb6 --require-version-bump` 运行 checker 通过；同一对象用旧版本
checker 仍按原文案拒绝。

## 5. 部署与回滚

- `.github/scripts/check_upstream_ancestry.py` 与对应测试文件都在 `PROTECTED_PATHS` 中，普通
  PR 不能修改：本改动走维护通道，PR 需由维护者审阅并显式添加 `ci-maintenance-approved` 标签，
  trusted `pull_request_target` 才会放行 protected-path 拒绝（其余门禁照常执行）。
- 合并后以最新 `main` 为 base 重新 dispatch `Sync Upstream`，确认 preparation checker 与
  PR 门禁命中同一携带判定，PR 正常创建并可合并。
- 回滚：以同样维护通道 revert 上述 checker/tests 提交；回滚后下一次运行恢复原有 fail-closed
  行为，已合并 PR 不受影响；不使用 force-push、rebase 或删分支代替回滚。

## 6. 非目标

- 不实现 `2026-09-22-sync-deterministic-exemption-design.md` 的类 A（两个 cli.py 的确定性
  命令映射豁免）及 `.md` overlay 自动豁免；类 A 已于 2026-12-03 单独落地（维护 PR #152），
  `.md` overlay 自动豁免仍暂缓。
- 不放宽普通 PR 的 protected 语义，不新增 allowlist/豁免配置/按目录或 glob 的路径豁免，不引入
  人工批准标签以外的放行机制。
- 不修改任何 workflow、overlay 策略条目、发布链或版本；不触碰上游仓库。

## 决策记录

- 2026-12-03：定位为"上游改受保护运行时文件"的新死锁实例；采用只读 Git 对象的携带式豁免，
  拒绝把 `console_encoding.py` 移出 `PROTECTED_PATHS`（会让候选任意改写受保护文件），也拒绝
  仅靠维护手改 base（治标不治本，下一次上游再改同类文件仍失败）。
