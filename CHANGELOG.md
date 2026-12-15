# 更新日志

本项目是 [c80361619/zcode-toolkit](https://github.com/c80361619/zcode-toolkit) 的 fork。
`0.6.20` 起为 **ZCodium-toolkit** 下游维护线，重点修复 ZCodium 发行版的安装探测、看护、
改名与状态判定问题；`0.6.19` 及更早版本为上游历史。

> 仅记录有独立提交或发布说明的版本；跳号表示该版本未单独发布，或内容并入相邻版本。
> 完整的逐提交记录见 `git log` 与 GitHub 提交历史。

---

## 本 fork 维护线（2026-10）

### 0.6.46 — 更新下载与补丁链路的一批缺陷修复

1. **增强提示词 sidecar 指纹漏刷**：`_refresh_chart_sidecar()` 没包含
   `.enhance-patch.json`，重打包后 `asar_size` 失配，`--check` 永远报 `sidecar: 无`。
   现已纳入刷新名单。
2. **升级后品牌名 sidecar 失效**：客户端升级换了哈希文件名（如
   `styles-BEF...js` → `styles-Bf_...js`），旧 `name-patch.json` 仍记录旧路径，导致
   `--revert` 永远「没有可用备份」。现在打补丁时检测记录失效会按当前版本重建；
   升级后重打仍写回用户设置的名字（如 `Bludoge`）。
3. **取消下载不再打 error 堆栈**：下载器取消时改抛 `builder-util-runtime` 的
   `CancellationError`（取不到时退回 `message==="cancelled"` 的 Error），并包装
   `updater.dispatchError` 屏蔽取消类错误广播，客户端日志不再出现 `Error: cancelled`。
4. **测速固定卡 5 秒**：测速超时 5s→3s；并发测速改为「首个可用结果出现后再等
   最多 0.8s 就提前结束并中止死镜像」，不再被超时镜像拖满；速率按首字节后的传输耗时
   计算（排除 TTFB），选优更准。
5. **镜像假死检测**：分块下载增加全局无进度看门狗（默认 10s 无新字节即判定当前镜像
   假死并切换，可用 `ZCODE_UPDATE_STALL_MS` 覆盖），不再等单请求 30s 超时 × 重试。
6. **HTTP 429/503 限流处理**：区分限流与硬错误，按 `Retry-After` 或指数退避；
   所有 worker 共享节流窗口；同一镜像连续 4 次限流即放弃切换；单流路径也加了
   有限次数上限（修掉 429 时 `attempt -= 1` 绕过重试上限的死循环）。
7. **换镜像进度不再回退到 0%**：进度状态跨镜像携带已完成基线并把新镜像进度线性映射
   到 `[floor, total]`，单调不倒退。
8. **升级残留 `.stale-*` 归档不再堆积**：`_archive_backup()` 归档新备份前先清掉同一备份
   的旧 `.stale-*`（只保留最新一份）；写补丁流程结束后会再扫一次清理本次运行中新产生的
   `.stale-*`，避免 4×149MB 长期占盘。
9. **`doctor --fix` 不再多余挂看护**：先读取各补丁实际状态，只有存在待写入项时才启动
   看护，且只把待写入的项交给看护；全部已生效时不挂看护。
10. **doctor 第 5 节提示修正**：已保存的开关按实际 `--check` 状态标注「已生效 / 待写入」，
    不再把所有开启项一律标成「需退出后写入」。
11. **去掉每次下载的 `disableWebInstaller` 警告**：注入时把 updater 的
    `disableWebInstaller` 也置为 true。

**验证**：全套 369 项测试通过（6 项 POSIX 用例在 Windows 跳过）；新增
`tests/update_downloader_smoke_extra.mjs` 覆盖测速早停、假死看门狗、429 退避、进度单调、
取消错误与单流 429 上限；新增 sidecar 刷新/重建、归档清理、doctor 待写入判定等回归用例。

### 0.6.45 — 更新下载：5 镜像测速选优 + 多线程分块下载

**现象**：客户端 1.19.0 → 1.20.0 的更新下载走 gh-proxy 后仍然极慢（实测 10~20 KB/s，
进度停在 0.3%~1.0%）。抓日志定位到根因：electron-updater 的**差分下载器**用单连接
串行发 Range 请求（`download range: bytes=5719976-48516368`，11~14 KB/s），镜像本身不慢，
慢在下载模式和单连接。

**做法**：
1. **内置 5 个 GitHub 镜像，统一配置**：`github_download.py` 的 `GITHUB_MIRRORS` 成为唯一配置源
   （gh-proxy / ghfast / gh-proxy.org / ghproxy.net / mirror.ghproxy）；`zcode_patcher.py`
   注入块直接引用这份配置，以后增删镜像只改一处。
2. **下载前并发测速 + 自动切换**：每次下载前对全部候选镜像并发 Range 探测（单镜像 5s 超时），
   按「可用且最快」排序；测速不可用或下载/校验失败时自动换下一个镜像，全部失败抛出带逐镜像
   原因的明确错误（含「所有 GitHub 镜像测速均失败 / 所有 GitHub 镜像下载均失败」与手动下载地址）。
3. **多线程分块下载**：新增客户端注入模板 `zcode-update-downloader.js`，接管
   `httpExecutor.download`——16~32 连接可配（默认 24，`--connections N` 或环境变量
   `ZCODE_UPDATE_CONNECTIONS`，超界自动夹紧），Range 分块原位写入临时文件后原子替换，
   带进度回调、指数退避重试、sha512/sha256 校验与异常清理；同时设置
   `disableDifferentialDownload = true` 关闭单连接串行的差分下载。
4. **保持兼容**：feed 基址改写与下载失败提示不变；显式 `--mirror <前缀>` 仍只使用该镜像
   （兼容旧用法、不夹带内置镜像）；幂等重跑、换镜像不叠前缀、`--revert` 逐字节还原不变；
   `--check` 新增「候选镜像: N 个 | 连接数: N」信息，原有措辞保留供 sync 状态判定。
5. **插件补充**：`github_download.py` 也可独立作 CLI 使用（`--list-mirrors` / `--speed-test` /
   `--connections`），纯标准库实现。

**接入位置**：`zcode_patcher.py --update-mirror`（新增 `--connections`）、`github_download.py`、
`zcode-update-downloader.js`；注入块自动探测 main bundle 里 autoUpdater / logger 的压缩别名
（`autoUpdater:Ie`、`var b={debug:i((...`）并代入模板，不依赖写死变量名。

**验证**：新增 `tests/update_downloader_smoke.mjs`（本地 HTTP 服务器 + mock httpExecutor，
覆盖测速选优、分块合并、校验失败切换镜像、全失败报错、取消 `cancelled`、非 GitHub 透传、
连接数夹紧）与 Python 单测（5 镜像配置、连接数夹紧、别名探测、node --check、github_download
分块/切换/单流兜底）。真实 322MB asar 副本闭环：注入后 `node --check` 通过、5 镜像/24 连接
写入、幂等重跑逐字节不变、显式 `--mirror` 不含 gh-proxy、`--connections 99` 夹紧到 32、
还原后与原始逐字节一致且其它补丁标记保留。全套 358 项测试通过（6 项 POSIX 专用用例在
Windows 上跳过）。

### 0.6.44 — 打补丁前自动清理失效归档 + 修好看护默认任务里的死参数

两处改动，都不改变任何已有功能的行为。

**一、打补丁前静默清理失效归档**（移植自上游 0.6.23 的 `_auto_prune_stale` 思路，
但清理名单不同）。客户端每次升级都会把旧版本的 `.bak` 归档成 `.stale-<时间戳>`，
长期不清理会在安装目录堆出几百兆。现在每次真正写入前（`--check` / `--dry-run` 不触发）
顺手清掉 `*.stale-*`、`*.tps-tmp`、`.*.tmp`。

**与上游的关键差异**：上游 0.6.23 的清理名单还包含 `.slider-patch.json` 与
`.width-patch.json`。本 fork 保留「思考强度滑条」与「模型弹窗加宽」两项，这两个
sidecar 承载 `--revert` 所需的原始字节与绝对偏移——照搬上游就会在每次打补丁时
把这两项的还原记录清空，用户再也无法还原且没有任何报错。因此本 fork 的
`AUTO_PRUNE_PATTERNS` **只含作废归档与临时文件**，并由
`test_auto_prune_patterns_exclude_live_sidecars` 锁死这条边界。

**二、修好看护默认任务里的死参数**。0.6.40 移除思考档位模块时，漏掉了
`apply_after_exit.py` 里 `DEFAULT_TASKS` 的 `["--reasoning-config"]`。计划任务
（无 `--want`）走默认任务时，该参数被 argparse 拒绝（exit=2），于是每轮退出都记
一项失败；而 0.6.39 引入的 `keep_wants` 又会保留 want 文件，导致看护反复重试一个
**不可能成功**的任务。现已删除该行，并新增两条回归锁：
`test_default_tasks_only_use_live_cli_options`（默认任务里每个参数都必须是真实选项）
与 `test_default_tasks_cover_every_registered_switch`（默认任务要覆盖所有已注册开关，
字符串型 `display_name` 除外——它无值执行等于强制写回 ZCodium，只应由显式
`--want=display_name=<名字>` 触发）。

**验证**：290 项测试全绿（基线 270 + 新增 20）；自动清理在临时 asar 目录上实测
「删作废归档、留全部 `.bak` 与 sidecar、重复执行返回 0 且不报错」。

### 0.6.43 — 修复镜像补丁在 1.19.0 上被拒绝写入

**现象**：0.6.42 的「更新下载镜像」在 ZCodium 1.19.0 上从未生效。看护日志明确写着
`[!] 更新下载镜像自检未通过：提示包裹 9 处（期望 1），拒绝写入`，而且每次完全退出
客户端都会重试一次（约 7 秒失败）并自动重启客户端。

**根因**：下载失败提示的锚点只认这个惯用式——

```python
rb'(let [\w$]+=)([\w$]+)( instanceof Error\?\2\.message:String\(\2\))([,;)])'
```

它假设「一行 `let X = v instanceof Error ? v.message : String(v)`」在主 bundle 里唯一。
但 1.19.0 有 **9 处**同样写法：日志 zip 导出、open-external、MCP 保存、
web-remote-control 的 platform/workspace bridge 等。落盘自检要求「提示包裹恰好 1 处」，
条件不满足即按「不盲改」原则拒绝写入。

**修复**：锚点加 updater 专属前缀，先定位函数签名再匹配惯用式：

```python
rb'(function [\w$]+\([\w$]+,[\w$]+\)\{)'    # ← 新增：updater 的 lo(t,e)
  rb'(let [\w$]+=)([\w$]+)( instanceof Error\?\3\.message:String\(\3\))([,;)])'
```

在本机 1.19.0 上命中数从 9 降到 **1**，且正好是 `function lo(t,e){`（updater 的
`handleAutoUpdateFailure` 入参归一化）。`_hint_wrap` / `_hint_unwrap` 的分组索引同步调整。

**验证**：真实 322MB asar 副本上完成 apply / check / 幂等重跑 / revert 闭环——
注入后 `node --check` 通过、integrity 自洽、只有 1 处被包裹（其它 8 处惯用式原样）、
其它补丁标记保留、重复执行逐字节不变、还原后与原始完全一致。新增回归测试
`test_hint_anchor_ignores_same_idiom_outside_updater` 用「1 个 updater + 3 个同形干扰项」
锁死这个行为；全套 338 项测试通过。

### 0.6.42 — 新增「更新下载镜像」

**需求**：客户端更新走 GitHub releases，国内经常拉不动。把更新下载统一改成经
gh-proxy.com 访问。

**做法（复用，不重写）**：客户端自带完整链路——`electron-updater` 的 generic provider，
检测读 `<feed>/latest.yml`，下载/安装全由 electron-updater 负责（差分失败自动回退全量）。
补丁只在 `out/main/index.js` 上做两处最小改动：

1. **feed 基址换镜像**：`https://github.com/<owner>/<repo>/releases/latest/download/`
   → `https://gh-proxy.com/` + 原地址。`latest.yml` 的下载项是相对路径
   （实测 `url: ZCodium-1.19.0-win-x64.exe`，另有 `.blockmap`），electron-updater 用
   `new URL(relative, baseUrl)` 解析，因此 yml、安装包、blockmap 全部跟着走镜像。
2. **下载失败提示**：把错误归一化表达式
   `let r=t instanceof Error?t.message:String(t)` 包一层，对下载/网络类错误追加
   「可重试，或手动到 releases 页下载安装包」。普通业务错误与既有状态机不受影响。

**接入位置**：新增 `--update-mirror`（`--mirror <前缀>` 可换镜像，默认 `https://gh-proxy.com/`），
并接入 `--all` / `ALL_PATCH_FLAGS` / `sync.py` PATCHES / `apply_after_exit.py` PATCH_ARGS 与
DEFAULT_TASKS / `doctor.py` PATCH_KEYS 与 REPACK_KEYS / 插件配置开关 `update_mirror`。

**安全边界**：只认 `releases/latest/download` 形态（issue、官网链接不动）；非法镜像地址拒绝；
换镜像先剥旧前缀不叠娃；`--revert` 逐字节回到原样且不动同文件里其它补丁的改动；
落盘前自检「1 处镜像 feed / 0 处直连 / 1 处提示包裹」。真实 322MB asar 上验证：
注入后 `node --check` 通过、integrity 自洽、幂等、还原逐字节一致。

顺带把文档里过时的「10 项 / 7 项」计数校正为实际的 8 项。

### 0.6.41 — 修好润色报「供应商缺少 API Key / Base URL」

**根因**：机器上同时存在 `~/.zcode/v2`（原版残留的空骨架，`providerRules: []`）
与 `~/.zcodium/v2`（真实配置，3 个供应商）。四处注入代码用
`for (dn of [".zcode", ".zcodium"])` 探测，只要 `.zcode/v2` **目录存在**就 `break`，
于是永远读到空供应商表 → 无可用候选 → 报「供应商缺少 API Key / Base URL」。

**修复**：数据根**固定 `.zcodium`**，不再探测。涉及：
- 注入到客户端的三段 JS（enhance handler / models handler / enhance-save handler）
- `enhance_doctor.py`、`sync.py`（CLI 配置与看护状态目录）、
  `apply_after_exit.py`、`doctor.py`、`model_pull.py`

顺带：`enhance_doctor` 的根定位不再按「目录存在」判断，避免同类假故障。

验证：323 项测试全绿；`enhance_doctor` 在真实配置上解析出 WorkBuddy 供应商；
注入代码经 `node --check` 语法校验通过。


### 0.6.40 — 移除三个不再适用的功能模块

**移除**：思考档位配置（`--reasoning-config`）、思考等级内核补丁（无参执行）、
窗口 ID 缺陷修复（`--window-id-fix`）。目标客户端是 ZCodium 发行版：
内核走 optionSpecs 原生档位机制（两项档位功能在此不需要），窗口缺陷上游已修
（此项无目标可改）。三者保留只会让 `--check` 永远输出「不适用」的噪声。

- `zcode_patcher.py`：删除 `process`（内核补丁）、`process_reasoning_config` 及其
  `_v2_root`/`_desired_levels`/`_is_zcodium_root`/`REASONING_MAP_*`、
  `process_window_id_fix` 及 `RE_WINDOW_ID_BUG`，以及 `ANCHORS`/`HELPER`/`MARKER`/
  `replacement_for`/`extract_anchor`/`detect_reasoning_mechanism`；
  argparse 移除 `--reasoning-config`/`--v2-root`/`--extract`/`--window-id-fix`；
  `--all` 现在只覆盖 7 项 asar 补丁；`prune --deep` 改为内联数据目录定位清理 puller 备份。
- `sync.py` / `apply_after_exit.py` / `doctor.py`：同步移除三个开关及其特殊分支
  （reasoning_config 的"不托管"语义、core_patch 的空参数批处理）。
- `plugin.json`：开关从 10 个减为 7 个。
- 命令文档与 SKILL.md 同步更新；`autopilot.py` 的部署参数同步精简。

验证：323 项测试全绿（原 350 项，删除对应用例后净减 27）；`--all --check` 7 项全命中；
已移除的参数确实报 `unrecognized arguments`。


### 0.6.39 — 客户端 1.17.2 升级适配与看护容错加固

客户端升级到 **1.17.2**（2026-10-28）后的维护：

- **锚点兼容性验证**：10 项补丁的锚点在新版 asar 上全部命中（用量图两个截断表达式、
  preload/main 语义锚点、index.html 挂载点、显示名表达式）。用量图与注入类补丁
  由看护自愈重打成功；`enhance_prompt` 与品牌名两项因写入被拒而失败；
- **`_replace_with_retry` 重试窗口拉长**：5 次/7.7s → 8 次/~40s（0.5s 起步、封顶 8s）。
  322MB 的 app.asar 刚写入就被杀软整份扫描独占，短窗口在批量打补丁时必然
  「前一个成功、后一个 WinError 5」；
- **看护失败项不再丢失**：`_cleanup_singletons` 新增 `keep_wants` 参数，
  有失败项时**保留 WANT_FILE**——下次退出/同步继续尝试这些补丁。
  此前失败即清空，enhance_prompt 就这样丢过一次，直到手动跑 sync 才补回；
- 提前退出路径（空任务、无输入等）的清理行为不变。

验证：350 项测试全绿；新版 asar 上 `--all --check` 10 项全命中。


### 0.6.38 — 合并上游 0.6.20–0.6.22（增强提示词三项修复）

合并 `c80361619/zcode-toolkit` 上游 3 个提交，全部围绕**提示词增强**：

- **Lexical 富文本写入失效**（上游 0.6.21）：受控输入框用 `execCommand` 写入被框架覆盖，
  表现为「提示完成但文案未更新」。改用原生 setter + input 事件派发。
- **代理网关多层数据包裹解包**（上游 0.6.22）：中转站可能把响应包成
  `{data:{choices:[...]}}` 甚至多层，导致 HTTP 200 但解析出空内容。新增递归解包 + 流式降级。
- **润色失败与空文案**（上游 0.6.20）：基础链路修复。

冲突处理：
- `plugin.json` / `marketplace.json` / `README.md` 三处，均为版本号与文案；
  保留本 fork 的 `display_name`、`window_id_fix` 两个开关（上游无），版本号取 0.6.38。
- **核心代码零冲突**：`zcode_patcher.py`、`zcode-enhance-prompt.js`（847→1390 行）、
  `zcode-model-puller.js`、`tests/test_patcher.py` 全部自动合并。

验证：350 项 Python 测试全绿；上游 4 个 JS 测试
（lexical_write / response_unwrapping / session_switch / mount_smoke）全部通过。


### 0.6.37 — 状态命令按配置目标名检查品牌名

- **`/zcode-patch-status` 修好品牌名一项的误报**：它原先裸跑 `--display-name --check`，
  而该命令无参时的语义是「目标 ZCodium」。当配置目标是别的名字（如 `Bludoge`）
  且 asar 已经一致时，状态仍报「待写入（当前值：Bludoge）」——看起来像有未完成的补丁，
  实际上完全没有待办。
- 现在命令会先读配置里的 `display_name`，非空时用 `--name <该值>` 检查，空值时按无参语义
  （目标 ZCodium）检查，再据结果判定「已生效 / 未生效」。
- 顺带明确：`--check` 现在会打印当前实际值，可直接用于回答「界面到底叫什么」。

### 0.6.36 — 无参强制写回 ZCodium

- **语义修正**：`/zcode-patch-setdisplayname` 不带参数时**强制写回 `ZCodium`**，
  不再走「从 sidecar 还原 asar 原值」。asar 原值由发行版决定——本机 ZCodium 1.0.2
  实测是 `Bludoge`，按原值还原出来的仍不是用户要的 ZCodium。
- **`--check` 报告当前实际值**：改名/还原模式都会打印「当前值：X」，
  不用再靠猜或手动读 asar。
- 看护与 sync 同步调整：`display_name` 的空值一律按「应用 ZCodium」执行（`revert=False`）。

### 0.6.35 — 修好「每次打完补丁都误报客户端升级」

- **升级判定去掉 asar 大小判据**：原逻辑把 `size` 变化当成「客户端升级」，但本插件自己的
  补丁就会改变 asar 大小（改名改条目长度、注入脚本新增文件，每次重打包后 size 都不同）。
  结果是**打完补丁 → 下次会话启动必然误报「检测到客户端升级至 v1.0.2」**，
  用户被反复提示去退出重启，实际什么都没变。
- 现在只认**版本号**变化。同版本下 asar 大小变化视为「自己的补丁造成的」，不提示。

### 0.6.34 — 修好还原成功后持续报「状态未知」

- **`check_state()` 补上「没有可用的 sidecar 备份」→ `on`**：还原成功后 sidecar 会被清理，
  此时脚本输出「没有可用的 sidecar 备份，跳过」并返回成功——这是**已完成**状态。
  不识别会落到 `unknown`，`run_sync` 每轮都报「未处理: display_name(状态未知)」，
  在 `_sync.log` 里持续刷。
- 至此 `display_name` 的四种输出全部有确定映射：
  「待写入」/「待还原」→ `off`、「已是目标内容」/「没有可用的 sidecar 备份」→ `on`。

### 0.6.33 — 修好改名请求被静默忽略

- **`check_state()` 补上「待写入」→ `off`**：改名模式的输出是「待写入 N 个文件」，
  而它只认「已打 / 未打 / 待还原」。落到 `unknown` 后 `run_sync` 报「状态未知」，
  **补丁永远不会被排期**——表现为「执行了改名命令但毫无反应」。
  0.6.32 的还原模式（「待还原」）已修，这次补上改名方向。
- 测试钉死两个方向的状态映射（待写入 / 待还原 → `off`，已是目标 → `on`）。

### 0.6.32 — 无参 = 还原为 ZCodium

- **语义修正**：`/zcode-patch-setdisplayname` 不带参数时**还原成 `ZCodium`**。
  早期把「未指定名字」当成「保持原样」，导致改过名字后再无参执行毫无变化——
  与用户直觉相反（他期望看到的就是恢复原品牌名）。
- **`process_display_name(name=None)` = 还原**：走 sidecar 里的原始字面量，与 `--revert` 等价。
- **`--check` 只读保证**：还原分支原先没检查 `check_only`，导致「体检」会真的去重打包
  asar（运行中还会报 WinError 5）。现补上拦截，输出「待还原 N 个文件」。
- **`sync.check_state` 识别「待还原」→ `off`**：否则落到 `unknown`，被当成失败而不是
  「等退出后还原」。
- **`run_sync` 空名字走还原分支**：原逻辑在 `want` 为假且 `state=off` 时走「已一致」跳过，
  正好把还原需求吞掉。
- **心跳措辞**：`display_name→关` 改为 `display_name→还原`（前者会被误读成关闭功能）。

### 0.6.31 — 改名走配置直通，不再需要自建看护

- **根因**：`/zcode-patch-setdisplayname` 原先只跑 `--display-name`，而该参数**需要配合
  `--name`**；看护与 sync 的参数表里也都不带名字，于是排期到退出后只剩一句
  「未指定目标名，保持原样」的空操作。用户想改名时只能绕过框架、临时写一个一次性看护脚本，
  流程又长又易错。
- **`display_name` 改为字符串型开关**：值就是目标名字
  （`plugins.options[...].display_name = "Bludoge"`），空串表示「保持 ZCodium 原样」；
  插件配置页也变成可直接填名字的文本框。整条链路（`_coerce` → `resolve_wanted` →
  `patch_args` → `--want=` token → 看护 `_task_args`）都会原样透传这个名字。
- **防护**：布尔 `true` / 空串都不会被当成名字（避免把 `"True"` 写到界面上）；
  空名字按「不托管」处理，**不触发 revert**（否则会撤掉用户已写入的名字）。
- **命令重写**：`/zcode-patch-setdisplayname` 改为三行以内的最短路径——只读确认 →
  写配置 → `sync.py` 自动排期，并明确禁止「自己写看护脚本」。

### 0.6.30 — 命令补齐新功能，新增 `/zcode-patch-setdisplayname`

- **`/zcode-patch-status` 补上遗漏**：原先只检查 8 项，新增的品牌名替换与窗口 ID 修复
  完全没覆盖。现扩充到 **10 项**，并说明这两个补丁的特殊状态（「保持原样」「目标不存在」
  都是正常的非失败状态），不再让用户误以为漏检。
- **新增 `/zcode-patch-setdisplayname <名字>`**：改界面左下角显示名。不带参数时按
  无参语义处理（0.6.36 起固定为写回 `ZCodium`）；命令内置参数校验（1–40 字符、禁引号/
  反引号/反斜杠/换行）、只读预检、运行中自动排期看护、还原命令提示。
- **配套更新**：`/zcode-patch-apply` 补窗口 ID 修复并指向新命令；`/zcode-patch-toggle`
  补两个新开关；`SKILL.md` 的能力表、开关表与各处「8 项」表述统一改为 10 项。

### 0.6.27 — 命令补齐新功能

- 新增品牌名替换与窗口 ID 修复的命令入口与开关说明。
- 为后续 `setdisplayname` 的配置直通链路打基础。

### 0.6.26 — 补上文本替换类补丁的状态识别

- `sync.check_state()` 新增一条通用识别：文本替换类补丁（品牌名 / 窗口 ID 修复）用
  `[=]` 表达「目标状态已达成」，措辞是「保持原样」「已是目标内容」「目标不存在」，
  都不含「已打」。不识别会落到 `unknown`，而 `run_sync` 对 `unknown` 走失败分支——
  表现为每次同步都误报这两个开关失败。现按 `[=]` + 「失败 0」判定为 `on`。

### 0.6.25 — 并入 ZCodium_username 的两个补丁

从同作者的 `ZCodium_username` 项目移植，改走本框架的 asar 探测 / 重打包 / 备份指纹 /
sidecar / 还原链路，不再需要独立脚本：

- **品牌名替换 `--display-name --name <名字>`**：把渲染层「显示名兜底」的字面量
  （`displayName?.trim() || username?.trim() || \`ZCodium\``）换成自定义名字。
  按**表达式上下文**定位而非固定偏移，并准备了四级兜底（正序 / 反向顺序 / 品牌名邻近 /
  全包唯一品牌字面量），压缩器重排或拆分表达式也能命中；头像首字母兜底
  （`\`Z\`)[0]?.toUpperCase()`）显式排除。长度变化时自动走整包重打包。
  **未传 `--name` 时不改动任何东西**，因此该开关可默认开启而不擅改品牌名。
- **窗口 ID 缺陷修复 `--window-id-fix`**：把 `disposeWindow(browserWindowId)` 改为
  `disposeWindow(n)`（同作用域内 `n = e.webContents.id`），修掉关窗时的 ReferenceError。
  上游已自行修复的版本会识别为「目标不存在（已修复/无需处理）」，**不报失败**。
- **还原修正**：这两个补丁会改变条目长度，重打包后 asar 总大小必然变化，
  因此 sidecar 还原**不再按 asar 大小做指纹过滤**（否则会出现「有备份却还原不了」），
  改为按路径是否仍存在于当前 header 判断。

### 0.6.24 — 修好「每次重启都挂一个空看护」

- **`reasoning_config` 状态误判**：`sync.check_state()` 只认「无需写入」为已完成，
  而 ZCodium 等不生成 `config.json` 的发行版打印的是「**无需迁移**」（脚本返回成功），
  于是被判成 `off` → 每轮同步都当成待办 → **反复拉起一个只含该项、退出后什么也不做的空看护**。
  现把「无需迁移」也归入 `on`，重启后不再残留空看护。

### 0.6.23 — 修好看护多实例互抢

- **单例锁改为跨副本共享**：`_watchdog.pid` / `_watchdog.want` 原先挂在**脚本所在目录**，
  而本插件在机器上常同时存在多份副本（客户端 cache 安装副本 + 仓库/开发副本），
  两份副本的锁互不可见 → 客户端退出后**两个看护同时重打包同一个 app.asar**，
  互相顶掉对方的临时文件（`WinError 5`），并抢先删掉 pid 文件，
  后一个实例因此误判「客户端已再次运行」而**跳过重启** —— 表现为「补丁只打了一半、
  客户端没被拉起来」。现统一落到 `<数据目录>/_watchdog.{pid,want}`，全局只有一个看护能进入处理阶段。
- **重启判定修正**：把「检测到已再次运行就跳过重启」的日志与语义收窄为
  「可能由用户或其他实例拉起」，避免把本该由自己做的那次重启也跳过。
- **状态清理**：旧副本目录下遗留的 `_watchdog.pid` / `_watchdog.want` 不再参与判定。

### 0.6.22 — 修好看护「等到退出却不重启客户端」

- **安装路径持久化缓存**：新增 `_from_cached_install`，客户端成功探测后把安装根写进
  `<数据目录>/zcode_install_path.txt`。此前看护在**客户端退出后**调用 `zcode_patcher.py` 时，
  运行时进程探测已失效，而 ZCodium 既无卸载注册表项、又常装在 `D:\Apps` 这类非标准目录，
  于是报「未找到 app.asar」→ 找不到主程序 → 不重启，表现为「退出后什么也没发生」。
- **自定义安装目录浅扫**：新增 `_from_custom_dirs`，扫描 `C:–H:\Apps`、`Tools`、
  `Program Files` 等常见自定义根（只扫一层、只认精确目录名，不递归全盘）。
- **重启链路加固**：`apply_after_exit.resolve_install()` 依赖上述两条兜底，
  客户端退出后仍能定位 asar 与 `ZCodium.exe`，恢复「写入 → 自动拉起」的闭环。

### 0.6.21 — 支持 ZCodium 发行版：修好「装了但完全没反应」

- **客户端身份识别层**：新增 `DATA_DIR_NAMES = (".zcode", ".zcodium")` 与
  `PROCESS_NAMES = ("ZCode.exe", "ZCodium.exe")`，安装探测、运行守卫、数据根解析全部改走
  统一的 `_is_client_name()`。此前三处都硬编码原版 ZCode 特征，而
  `"zcode" in "zcodium"` 恰好不成立，导致三个探测器在 ZCodium 上全部命中 0 个候选目录，
  脚本直接报「未找到 app.asar」——界面上表现得就像什么都没装。
- **运行守卫补全**：`zcode_running()` 同时识别两个进程名。原先只查 `ZCode.exe`
  会让 ZCodium 用户绕过预检、在客户端运行时重打包 asar。
- **注入代码运行时选目录**：四个 IPC handler（模型读写 / 增强润色 / 润色模型保存）
  不再写死 `~/.zcode/v2`，改为按实际存在的 `~/.zcode` 或 `~/.zcodium` 选择，
  并把 `setting.json` 的 `dataBaseDir` 一并纳入。
- **档位机制判定收紧**：`detect_reasoning_mechanism()` 改用「有无 `optionSpecs`」判定原生机制，
  不再依赖 `defaultVariant` 字符串（3.14+ 内核里它仍作为 zod schema 字段存在，
  会把新内核误判成 `unknown`）。
- **无 config.json 的发行版**：ZCodium 1.0.2 不生成 `config.json`，档位全由
  `provider_config.json` 承载。仅在 `.zcodium` 数据根下按「无需迁移」跳过，
  原版 ZCode 缺该文件仍照常报错。
- **验证**：ZCodium 1.0.2 实测 8 项补丁锚点全部命中（`--all --check` 与
  `--all --dry-run` 均 8/8），316 项回归测试全绿。

### 0.6.20 — 客户端身份识别层

- 新增 `DATA_DIR_NAMES` / `PROCESS_NAMES`，安装探测、运行守卫、数据根解析统一走
  `_is_client_name()`，不再硬编码原版 ZCode 特征。
- 四个 IPC handler 按实际存在的 `~/.zcode` 或 `~/.zcodium` 选根，并纳入
  `setting.json` 的 `dataBaseDir`。
- `detect_reasoning_mechanism()` 改用 `optionSpecs` 判定；ZCodium 不生成 `config.json`
  时按「无需迁移」跳过（仅限 `.zcodium` 数据根）。
- 验证：ZCodium 1.0.2 上 `--all --check` 与 `--all --dry-run` 均 8/8 命中，
  316 项回归测试全绿。

---

## 上游历史（0.6.19 及更早）

以下版本来自上游项目，本 fork 保留其行为与说明。

### 0.6.19 — 对齐官方开源代码仓库规范与深度优化

- **DOM 锚点全面对齐官方 `test-ids` 契约**：根据上游官方开源代码规范（`v3.15.1`，
  commit `aac4755`），重构模型拉取按钮挂载点（对齐
  `[data-testid="model-provider-add-model-button"]`）、提示词增强与思考强度滑条探针
  （优先对接官方 `[data-testid="v4-model-config"]`），根除基于脆弱文案或坐标扫描的失效隐患。
- **TPS 状态栏深度遥测与校准**：捕获官方下发的 `turnHeader.modelDurationMs`，
  扣除网络排队与流式波动，校准整轮纯模型生成速度；捕获 `usage.delta` 原生
  `reasoningTokens` 与 `cacheWriteTokens`，新增思考 Token 消耗指标（`思考 xx` / `累思 xx`）。
- **Composer 工具栏双态按钮追踪**：支持
  `[data-testid='v4-composer-send'], [data-testid='v4-stop']`，在流式生成期间精准锁定工具栏位置。
- **用量图表补丁自适应正则匹配**：升级为弹性正则嗅探引擎，免受版本混淆压缩变量名变更影响。
- **配置侧原生支持 `maxOutputTokens`**：`--reasoning-config` 同步支持
  `maxOutputTokens` CEL map 映射及上限写入，适配新版 OptionSpecs 规范。
- **官方版本认证**：全量通过 316+ 项单元与集成测试，实测认证覆盖 3.11.2 ~ 3.15.1。

### 0.6.16 — 解决思考档位关闭导致退出无限重启死循环（Issue #5）

- **语义修正为「不托管」**：3.14+ 思考档位配置目标为客户端自带的
  `provider_config.json`；当开关关闭时语义明确为「停止托管与同步」，插件不再主动写入，
  且绝不主动还原该文件，彻底切断「退出还原 → 客户端重启写回 → 再次检测冲突 → 再次看护还原」
  的无限死循环。
- **看护空任务守卫**：`apply_after_exit.py` 严格过滤 `reasoning_config=off` 任务；
  若最终无待执行补丁任务，看护直接安全退出，杜绝空任务挂起等待与退出自动重启 ZCode。
- **全平台兼容吸收**：完整吸纳 PR #4 对 macOS 看护链路的跨平台支持与 crashpad 僵尸进程排除。

### 0.6.15 — 彻底根治会话生成中润色模型漂移与失败问题

- **会话粘性记忆与侧边栏隔离**：`zcode-enhance-prompt.js` 引入 `lastKnownModel`
  会话粘性记忆，流式生成中当原生工具栏处于禁用/重绘瞬态时无缝沿用该会话最新选中的模型；
  全局搜索强制排除侧边栏，杜绝抓取辅助对话的模型。
- **跨脚本实时事件信源联动**：`zcode-tps.js` 捕获 ServicePort 事件流的底层实时
  `ev.modelId` 并暴露全局，形成模型定位双保险。
- **主进程坚守当前供应商**：`zcode_patcher.py` 优化解析引擎，中转站与自定义模型只要所属
  供应商有效即坚守在该供应商发请求，彻底杜绝越界 Fallback 到系统其他无关供应商导致
  400 失败的问题。

### 0.6.14 — TPS 状态栏优化：去除 out 替换为会话总用量

- **即时指标精简**：彻底去除含义模糊的单轮 `out`，本轮指标聚焦于「首 Token 延迟」与
  「生成速率」，视觉更清爽。
- **会话总 Token 展示**：在会话累计组新增 `总用 xx` Token 消耗量统计
  （累计输入 + 累计输出），一目了然看清当前会话整体 Token 消耗。

### 0.6.13 — 提示词增强侧边栏隔离、看护批处理重打包与 3.14.5 适配

- **提示词增强侧边栏隔离**：`zcode-enhance-prompt.js` 补齐侧边栏边界判定
  （`isInsideSidePane`）与等高靠左优先保序，自愈分支杜绝误挂，彻底根治侧边栏辅助对话
  导致润色按钮飘移的竞态。
- **看护批处理极速重打包**：`apply_after_exit.py` 重构任务调度引擎，同方向（应用或还原）
  多项补丁合并为单次批量调用，ASAR 重打包耗时从 20s+ 缩短至 2~3s，消除用户快速重启
  造成的进程冲突隐患。
- **客户端版本认证**：完成最新客户端版本 `3.14.5` 实测认证，全量 250+ 项单元与集成测试全绿通过。

### 0.6.12 — 修复侧边栏辅助对话双 Composer 竞态跳动

- 修复当侧边栏开启「辅助对话」时双输入框在同一高度竞态导致 TPS 状态栏来回跳动的问题；
- 新增 `isInsideSidePane` 与 `isInsideMainConversation` 边界判断，严格限定只在主界面
  对话框下显示，彻底消除跳动与轮次数据串台。

### 0.6.11 — 升级自愈与看护优化

- `sync.py` 引入客户端指纹比对，自动识别客户端升级并重置通知标记，自动调度看护；
- `apply_after_exit.py` 补齐 7 项补丁，并实现 `_watchdog.pid` + `_watchdog.want`
  单例互斥与需求合并；
- `doctor.py` 增加 `--fix` 一键自愈命令。

### 0.6.10 — 旧脚本失效检测

- 修复 `_process_script_inject` 的 check 分支仅检查结构未比对内容的缺陷，新增内容哈希比对
  并标记 stale。

### 0.6.8 - 0.6.9 — TPS 精度与菜单交互

- 状态栏平均命中率改为精确到两位小数；
- 优化提示词右键菜单的关闭机制，消除滚动与多频事件误关问题。

### 0.6.5 — ASAR 布局错位保护

- 引入 `_AsarWriteLock` 进程锁与文件锁；
- 全域逐条 integrity 校验，防范错位启动崩溃。

---

更早的 0.6.1–0.6.4 变更（注入脚本 stale 态、重启两遍、输出字符串当状态接口、
asar 布局错位等）见上游仓库提交历史与 `SKILL.md` 的「关键教训」章节。
