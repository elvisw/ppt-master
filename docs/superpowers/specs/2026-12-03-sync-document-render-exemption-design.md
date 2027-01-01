# 设计文档：同步文档的确定性 UVX 渲染豁免（谓词 B）

**日期**: 2026-12-03
**状态**: 用户批准推进暂缓项（谓词 B + §2 abort 预检）；本次落地谓词 B，abort 预检随后同维护 PR
**来源**: `docs/superpowers/specs/2026-09-22-sync-deterministic-exemption-design.md`（瘦版暂缓谓词 B，前置条件为抽离 `auto_fix_uvx.render`）

## 背景

同步候选在 `_verify_content_boundary` 中对"非 overlay、非 diverged"的 upstream changed path 要求 merge 的 tree entry 与 target 逐字节相等；但 fork 契约要求文档里的 `python3 scripts/...` 调用改写成 `uvx ppt-master <command>`。当上游修改或新增这类 `.md` 文档时，两条件互斥：

- 原样携带 target → 违反 uvx 契约（`check_uvx_migration` / `check_uvx_repository` 会失败）；
- 改写 → 违反逐字节相等，boundary 报 `does not carry the upstream content for the non-overlay path`。

当时的唯一合法通道是维护者向受保护的 `.github/upstream-overlay-paths.txt` 添加 overlay 条目，每次上游新 .md 都要人工介入（2026-09-22 死锁中的 `spec_review.md`、`refine-spec.md` 即此类）。

本设计落地谓词 B：由 trusted checker 从**不可变 target 字节**用同一渲染器重新计算期望文档内容，merge 必须逐字节等于该结果。渲染是纯函数、输入固定即判定固定；不由 allowlist、人工标签或模型判断决定，也不放宽其他边界。

### 前置条件（已完成）

渲染逻辑已抽离为 `skills/ppt-master/scripts/check_uvx_repository.py` 的纯函数：

- `render_document(text, relative, script_to_command) -> str`：无文件系统、环境变量、时钟依赖；
- `build_script_to_command(commands) -> dict`：规范化 CLI `COMMANDS` 映射；
- 离线入口 `auto_fix_uvx.py` 复用同一实现，扫描 tracked 文档（`git ls-files`）+ `projects/**/*.md`，不再维护第二套正则。

## 1. 谓词 B 判定

适用路径（全部满足才算谓词 B 所有）：

1. path 以 `.md` 结尾；
2. policy（overlay 表）中没有该 path 的条目（`mode is None`）；
3. path 不在 merged 与 first-parent 的 diverged 集合中；
4. path 不在 `PROTECTED_PATHS` / `.github/**` 中（protected 语义不参与文档豁免）；
5. `check_uvx_repository.allowed_rules_for_path(path)` 为空（allowlist 文件按精确路径/规则排除）；
6. first parent 的 `skills/ppt-master/scripts/check_uvx_repository.py` blob 可加载（否则 fail-closed，回落原文案）。

判定：

- `expected = render_document(target_text, path, build_script_to_command(merge_cli_COMMANDS))`，其中 `merge_cli_COMMANDS` 取自 strict sync merge 的 root `cli.py` 的 `COMMANDS` 字面量（merge 未改 cli.py 时等于 first parent；改过则只能通过类 A 豁免）；
- `merge_blob == expected.encode("utf-8")` → 放行；
- 否则 `merge_blob != target_blob` 时报新文案：
  `The sync merge does not carry the deterministic document rendering for the non-overlay path {path}`
  （含 `non-overlay`，便于与旧文案区分；旧文案保留给不适用谓词 B 的路径）；
- `merge_blob == target_blob` 仍按既有规则放行（候选未改写的场景由 candidate gate 的 uvx 检查拦截，ancestry checker 不重复这一职责）。

### 渲染规则（与 scanner 契约一致）

- `python` / `python3` / `python3.12` / `python.exe` / `${SKILL_DIR}` / `./` 前缀 + `skills/ppt-master/scripts/`、`scripts/` 路径：已注册命令 → `uvx ppt-master <command>`；未注册脚本 → `uv run <原脚本引用>`；
- `uv run [flags] <script>`：已注册 → `uvx ppt-master <command>`；未注册 → 原样保留；
- `EXPLICIT_ALLOWLIST` 命中路径/规则不参与对应替换；
- 渲染器不处理反斜杠续行拆分的命令（scanner 只在逻辑行层面识别；这类输入保持原样，candidate gate 会 fail-closed，必要时走维护通道）。

### 安全与确定性

- 渲染只替换既有 legacy 调用 span，不能注入任意 markdown；未注册 `python` 调用只把解释器换成 `uv run`，脚本引用保持原文本；
- 被渲染的命令名必须匹配 `^[a-z0-9][a-z0-9-]*$`，否则 `ScannerError` → checker fail-closed（类 A 新命令名只作提示，渲染时收紧为安全字符集）；
- renderer 代码从 first-parent Git blob 加载（不是候选 worktree），输入只有 target blob 与 merge 的 `cli.py`；同一 `(base, target, M)` 重复运行判定相同；
- 非法 UTF-8、renderer blob 缺失/不可解析、AST/映射非法均 fail-closed。

### 与既有规则的关系

- `mode is not None` 的 overlay 路径：仍按 overlay 语义处理，谓词 B 不介入；
- diverged 路径：仍按原语义（收敛到共同内容或 reviewed resolution），谓词 B 不介入（fork 两侧内容同时存在，target 单侧渲染无法确定）；
- protected 路径：仍由 protected 扫描/携带式豁免处理；
- 与类 A（cli.py 确定性映射）独立：类 A 先于 boundary 执行，谓词 B 读取的是通过类 A 后的 merge cli.py。

## 2. 候选工作流

- `.opencode/command/sync-upstream.md` Step 4c 改为运行 `python3 skills/ppt-master/scripts/auto_fix_uvx.py`（同一渲染器），禁止手写正则；
- Step 4d 仍要求全仓 `.md` 扫描无 `python3 scripts/...` 残留；
- 候选若手写成与渲染器不同的结果，boundary 会按新文案 fail-closed；需回到 Step 4c 重跑渲染器。

## 3. 测试

- `test_uvx_repository_scan.py`（新增 `DocumentRenderTests`）：已注册各形态、未注册 python→uv run、未注册 uv run 保持、allowlist 路径/规则、幂等、不安全命令名 fail-closed；
- `test_check_upstream_ancestry.py`（新增谓词 B 用例）：已注册改写放行、新 .md 放行、非确定性改写拒绝、allowlist 路径仍要求原样携带、跨进程确定性；
- 既有 boundary/protected/diverged/overlay 用例与文案保持通过（不适用谓词 B 的路径不改变行为）。

## 4. 部署与回滚

- 变更文件：`.github/scripts/check_upstream_ancestry.py`、`skills/ppt-master/scripts/check_uvx_repository.py`、`skills/ppt-master/scripts/auto_fix_uvx.py`、`.opencode/command/sync-upstream.md`、两个受保护测试文件；均在 `PROTECTED_PATHS` 中，必须走维护通道 PR 并加 `ci-maintenance-approved`。
- 验收：合并后下一次上游修改/新增含 legacy 调用的 `.md` 时，准备门禁与 PR 门禁命中同一渲染判定；本次以本地合成 fixture 验证（不依赖真实上游对象、不发网络请求）。
- 回滚：同维护通道 revert 上述提交；boundary 恢复原逐字节语义，已合并 PR 不受影响。

## 5. 非目标

- 不实现 diverged / overlay 路径的文档自动豁免；
- 不扩展非 `.md`、`.github/**`、`projects/**` 的渲染；不修改 scanner allowlist 或 overlay 策略；
- 不引入新 allowlist、人工批准标签或按目录/glob 的路径豁免；
- 不改变 marker、ancestry、strict merge、drift、版本 bump 与发布门禁的语义；
- 不处理反斜杠续行拆分的命令（fail-closed 转维护流）。

## 6. 合并前只读预检（§2 abort 指引）

`.opencode/command/sync-upstream.md` Step 2 开头新增合并前只读预检：只读 Git 对象与 overlay 策略
文件，命中以下情况立即停止并提示维护流，不 merge、不产出 candidate、不进入重跑循环：

- 上游删除或重命名了 first-parent `cli.py` 已映射的命令脚本（类 A 只增不改，无法移除条目）。

diverged 文档**不在** abort 范围：content boundary 对 diverged 路径本来就接受非 first-parent 的
reviewed resolution，候选合并后按 Step 4c 渲染即可通过，不会死锁；最初版本曾对 diverged `.md`
误报（2026-12-06 运行 `47714905767`），已在本设计记录并修正。allowlist 精确路径与 `.github/**`
同样不在检测范围。预检约 30 行 shell，不新增 Python 模块、不修改 checker、不发网络请求。

## 决策记录

- 2026-12-03：用户批准推进暂缓项；先抽离渲染器（`render_document` 纯函数），再落地谓词 B；abort 预检随后在同一维护 PR 补充。
- 2026-12-03：同一维护 PR 补充合并前只读预检（§6），覆盖类 A 无法移除映射、diverged `.md` 无 overlay 两类残余死锁。
- 2026-12-06：运行 `47714905767` 暴露 abort 预检对 diverged `.md` 的误报（`docs/faq.md`、`docs/zh/faq.md`）；确认 diverged 路径不需要 abort（reviewed resolution 本就允许），移除该检测项并补充回归测试。
- 2027-01-01：同步 `docs/windows-installation.md` 时发现 `check_uvx_migration.py` 漏掉扫描器 allowlist 的 `docs/windows-installation.md` / `docs/rules/code-style.md`，导致候选门禁拒绝渲染器合法保留的 `python skills/...`（运行 `52860223108`、`52996743356`）；把这两个路径补进迁移门禁的 `ALLOWED_FILES` 并加了对齐回归测试。
