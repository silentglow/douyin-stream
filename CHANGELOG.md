# 变更日志

所有重要更改都将记录在此文件中。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，
项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

---

## [Unreleased] - ASSET STATE VISIBILITY & RE-TRANSCRIBE 2026-12

### 修复

- **“收录 499 / 待转 499”是假象**：`transcript_pending_count` 把 `video_status='pending'`（只有元数据、视频根本没下载）也算成待转写，导致创作者页显示的待转数远大于磁盘上真实存在的视频。现在“待转写”只统计已下载（`downloaded` / `archived`）且未完成的素材，新增“未下载”独立计数。
- **增量同步永远补不下从未下载的视频**：此前抖音同步把该 uid 下所有 `video_metadata` 都当成“已下载”跳过，只有元数据的视频在增量同步里永远不会被下载，用户只能全量重拉。现在只把 `media_assets.video_status IN ('downloaded','archived')`（兼容旧数据的 `local_filename` 非空）视为已下载，其余会在下次同步时补下。
- **创作者素材超过 500 条时详情页被截断**：素材列表接口单页上限 500，前端只请求一页，导致收录数超过 500 的创作者（如 562 条）在详情页少显示几十条，“收录 / 已下载 / 未下载”全部算少。现在按 `offset` 翻页取完。

### 新增

- **单素材重新转写**：`POST /api/v1/tasks/transcribe/asset`，只重跑转写、不重新下载视频；素材菜单新增“重新转写”（已完成时提示会覆盖现有文稿）。视频文件不在本地时返回 409 和友好提示。
- **创作者批量“继续转写”**：创作者详情页头部新增按钮，一次性重转所有“已下载但未完成/失败”的素材，不会重新下载视频。
- **`missing` 同步模式（继续下载未下载）**：`POST /api/v1/tasks/download/creator` 的 `mode` 新增 `missing`。它会拉取博主的完整视频列表（不受 `last_fetch_time` 限制），但跳过磁盘上已有和数据库里已标记下载的视频，只补下真正缺失的部分。适合“收录数远大于本地视频数”的场景，不需要全量重拉。
- **磁盘对账数字**：创作者列表 / 详情页展示 `本地文件`（实际扫描下载目录得到的文件数）。当它与数据库的“已下载”不一致时高亮，并说明差额通常是已被移出/删除的文件；本地文件比记录多时，点“全部转写”会把这些未登记文件一并纳入。
- **创作者本地文件对账 / 修复**：`GET|POST /api/v1/creators/{uid}/reconcile`（详情页“更多 → 对账本地文件…”）。先预览再确认，按磁盘实际情况修正 `media_assets`：
  - 记录说已下载、文件不存在 → `missing`（若文稿仍在则规范为 `archived`）；
  - 记录说 `pending`、文件其实已在磁盘 → `downloaded`；
  - 记录说 `pending`、视频没下载但文稿已完成 → 规范为 `archived`（不再误算成未下载）；
  - 路径过期但文件在同目录 → 修正 `video_path`；
  - 之前标记 `missing`、文件又回来 → 恢复 `downloaded`；
  - 磁盘上有、库里没登记 → 回填为 `downloaded` 素材（自动识别已有文稿）。
  只改状态和路径，不移动、不删除任何文件；重复执行结果一致。

### 优化

- **两条流程彻底分开，按钮不再打架**：创作者详情页头部只保留两个主操作——
  1. **下载轨道**：“继续下载 N”（有未下载时）/“检查更新”（无缺失时）。缺失优先用 `missing` 模式补齐，不重下已完成的内容；
  2. **转写轨道**：“全部转写 N”，只处理本地已有、尚未完成的视频，绝不触发下载。

  “增量检查 / 全量重拉”收进“更多”菜单；创作者卡片上的刷新按钮在有未下载视频时也走 `missing`。素材列表与统计按“下载 | 转写”两组分栏展示。
- **素材状态分层展示**：创作者卡片 / 列表 / 详情页统一区分 `收录`、`已下载`、`本地文件`、`文稿`、`待转写`、`转写中`、`失败`、`未下载`；转写进度以“已下载”为分母，不再因只有元数据而长期停在 0%。详情页新增“待转写 / 失败 / 未下载”标签页。
- **任务完成后对账数字立即刷新**：`GET /api/v1/creators?refresh=1` 会跳过 60 秒磁盘统计缓存强制重扫；前端在任务完成事件里带 `refresh=1` 拉取，避免下载完成后“本地文件”仍显示旧值。详情页素材列表也会在任务完成后自动重载。

---

## [Unreleased] - BILIBILI EXPIRED COOKIE 412 2026-12

### 修复

- **抖音并发同步互相删文件导致整批下载失败**：每次同步启动时都会清空共享的 `downloads/douyin` 根目录，结束整理时又会遍历并删除 `douyin/post` 下所有博主目录。多个博主同时同步时，一个任务会把另一个任务正在写入的 `.tmp` 删掉，随后 `.tmp -> .mp4` 重命名报 `FileNotFoundError`。现在只确保下载根目录存在，整理时也只处理当前博主，且只删除空目录。
- **抖音单个视频失败会拖垮整批**：F2 的 `execute_tasks` 在下载异常时不会清空 `download_tasks`，失败任务残留在列表里，后续每个视频的 `gather` 都会立刻重抛同一个旧异常，日志表现为“一个视频失败后，同批剩余视频全部失败，且错误路径都指向第一个失败的视频”。现在每次失败后都会取消并清空残留任务，并对该视频自动重试一次。
- **过期 B站 Cookie 导致 412**：账号池里的 `SESSDATA` 失效后，旧的 `buvid3` / `DedeUserID` 会让 B站对每个请求返回 `HTTP 412 Precondition Failed`，连公开视频也无法下载。下载器现在会先请求 `x/web-interface/nav` 自检登录态；Cookie 失效时回退为匿名下载（清晰度受限），并提示重新导入 Cookie，而不是让整批任务失败。
- **B站下载失败被误报为成功**：`ignoreerrors=True` 会吞掉 412 并让 `extract_info` 返回 `None`，此前仍返回 `success: True`（0 个新文件）。现在会识别整体提取失败，返回 `success: False` 和真实错误文本，同步任务据此进入失败/部分成功状态。
- **设置页 B站账号状态不再"永远可用"**：此前徽标直接展示数据库里的静态 `status`，导入后不会随 Cookie 实际失效而更新。现在可手动检测，检测结果会写回账号状态（`active` / `expired`）。

### 新增

- **B站 Cookie 自检 API**：`POST /api/v1/settings/bilibili/cookie/check`。支持传入 `cookie_string`（检测未保存的新 Cookie）、`account_id`（检测指定账号），或留空（检测账号池当前活跃 Cookie）。返回 `valid / expired / blocked / missing / error` 状态及昵称等信息。
- **设置页 B站 Cookie 检测按钮**：B站账号列表每个账号可单独检测，添加输入框旁可先检测再保存；结果以"有效/失效"徽标和 toast 展示，并同步刷新账号状态徽标。
- **账号显示平台昵称**：B站 / 抖音账号在导入和手动检测时会自动记录平台昵称（B站 `uname`、抖音 `nickname`），设置页账号列表优先显示备注，其次显示昵称，最后才回退到"账号 N"，方便区分多个账号。数据库新增 `Accounts_Pool.nickname` 列（迁移 `002`）。

### 优化

- **B站 / YouTube 创作者同步显示实时下载进度**：此前这两条下载路径没有接进度回调，任务卡片只能一直停在"下载中"。现在 yt-dlp 的进度回调会写入共享进度表，任务轮询后展示当前视频标题、序号（如 `3/128`）和单视频百分比，进度条随当前视频下载平滑推进；抖音沿用同一套轮询逻辑。

### 技术备注

- 自检逻辑位于 `src/media_tools/bilibili/cookie_check.py`，同一份 Cookie 结果缓存 5 分钟；自检请求本身失败时 fail-open，保持原 Cookie。
- 代理语义与下载器一致：`direct` 强制直连，空值沿用系统/环境代理。

---

## [Unreleased] - UPLOAD PROXY & LOG NOISE 2026-10

### 修复

- **千问 OSS 上传绕过代理真正生效**：此前 `proxies={}` 无法阻止 requests 合并环境变量 / macOS 系统代理，上传仍走 Clash 且大片传输易被掐断（BrokenPipeError）。现在绕过开关开启时会同时关闭 `trust_env`，直连阿里云 OSS；断点续传不受影响。

### 优化

- **下载日志降噪**：f2 的装饰性分隔线（"当前任务处理完成" / "处理第 X 页"）降为 debug；每个视频从两行日志合并为一行（成功 ✓ / 失败 ✗ 带原因）；标题截断仅在真截断时加省略号。
- **页面与任务摘要**：每页输出真实页号、新增/跳过/失败计数与用时；任务结束输出总耗时与平均每视频耗时；失败后重试成功的视频标注"（重试成功）"。
- **uvicorn 断连噪音过滤**：WebSocket `connection open/closed` 的 INFO 日志不再刷屏（WARNING 以上保留）。

---

## [Unreleased] - DOUYIN COOKIE & GATEWAY FIX 2026-10

### 修复

- **抖音 metadata 接口 403**：抖音列表接口（`aweme/post`）现在要求网关头 `uifid` + `x-tt-argus: 1`，f2 库（v0.0.1.7）不会从 Cookie 中提取并发送这两个头。已在 `get_f2_kwargs()` 中自动从 Cookie 解析 `UIFID` 并注入网关头，同时保留用户显式配置的头（不覆盖）。
- **Cookie 自检误报"已失效"**：抖音 `user/profile/self` 接口在缺少 `aid` / `cookie_enabled` 等基础参数时，即使 Cookie 有效也会返回 `status_code=8`（用户未登录）。自检请求现在携带必需参数，能正确识别登录态。
- **f2 API 异常翻译**：`/api/v1/douyin/metadata` 的底层 f2 异常（403/429/401/404/408/503）现在映射为对用户友好的 HTTP 状态码和中文错误提示，不再抛出原始堆栈。

### 新增

- **抖音 Cookie 自检 API**：`POST /api/v1/douyin/cookie/check`。支持三种来源：请求体传入 `cookie_string`（检测未保存的新 Cookie）、`account_id`（检测指定账号）、不传参数（检测账号池当前活跃 Cookie）。返回 `valid / expired / blocked / missing / error` 状态及提示信息。
- **Cookie 结构离线检查**：解析 Cookie 字符串，检查登录态（`sessionid`/`sid_tt`）、设备指纹（`UIFID`/`ttwid`）和建议字段（`msToken`/`passport_csrf_token`）。
- **设置页 Cookie 检测按钮**：抖音账号列表每个账号可单独检测；添加新 Cookie 输入框旁可先检测再保存；检测结果以"有效/失效"徽标和 toast 展示。

### 技术备注

- 网关头修复位于 `src/media_tools/douyin/core/f2_helper.py` 的 `get_f2_kwargs()`，对所有使用 f2 的抖音调用路径（metadata、下载、关注列表）统一生效。
- Cookie 自检逻辑位于 `src/media_tools/douyin/core/cookie_check.py`，探测请求使用被检测 Cookie 自身的 `uifid`，避免账号池旧设备指纹干扰。
- `msToken` 缺失不会判定 Cookie 失效（f2 的 a_bogus 签名器会在 URL 中自动生成）。

---

## [Unreleased] - PRODUCT UX 2026-07

### 产品导航与任务

- **默认进入内容库**；工作台 `/home` 重定向到内容库。
- **移除文稿库页面**（`/transcripts` → 内容库）。阅读路径：内容库 → 创作者详情 → 已转写素材。
- **任务单一入口**：右下角状态球打开全高任务面板；去掉顶栏 ticker 与侧栏重复「任务中心」。
- 任务操作（暂停 / 停止 / 重试 / 删除）按钮加大、文案诚实：**暂停不支持断点续传**，继续会从头执行。
- 任务 pause/cancel/resume 后前端乐观更新状态并回拉接口，减少「点了没反应」。

### 内容库

- 卡片墙改为**表格列表**：历史收录 / 文稿 / 本地扫描 / 上次同步 / 自动跟进 / 操作。
- 添加创作者入口默认折叠；顶栏主操作为「添加」，次要操作收纳。
- **多选批量**：停跟并保留、彻底删除、增量同步、开/关自动跟进。
- **打开博主主页**（外链，新标签页）。
- **全部开启自动跟进**（`POST /api/v1/creators/auto-sync/bulk`）。
- 创作者列表默认 `limit=500`。

### 停跟 vs 彻底删除

- `DELETE /api/v1/creators/{uid}?keep_content=true`：停跟保留文稿（`sync_status=unfollowed`，`auto_sync=0`）。
- `keep_content=false`：删除创作者 + 素材记录 + 尽量清理本地目录。
- `POST /api/v1/creators/{uid}/refollow`：恢复已停跟。
- 删除确认弹窗改为二选一卡片；修复旧逻辑「仅删创作者」实际仍级联删素材的 bug。

### 转写阅读与其它

- docx 全文提取**保留段落换行**，修复在线阅读被压成一行的问题。
- 设置页内容区加宽（`max-w-4xl`）。
- 全量重拉统一强警告文案（与增量语义区分）。
- 创作者详情：视频 `archived` 状态展示；文稿文件 404 时说明外置归档。

### API 备注

- `GET /api/v1/transcripts` 默认 `availability=local`（仅本地文件存在）；前端已不再挂载文稿库页。

---

## [Unreleased] - YOUTUBE INTEGRATION 2026-07

### 🚀 新增 YouTube 支持与账号池管理

- **YouTube 后端平台集成**：新增 `youtube.py` 后端核心适配器，基于 `yt-dlp` 进行 YouTube 频道、视频列表及单个视频解析下载，并适配 `progress_hook` 提供精准的下载进度百分比、网络速率及剩余时间实时推送。
- **预提取性能优化 (Preflight Check)**：在获取 YouTube 频道基本信息时，使用 `extract_flat=True` 选项扁平化提取元数据，极速单次 HTTPS 请求返回，避免循环探测视频详情页导致触发 YouTube 人机验证（Sign in to confirm you're not a bot）机制。
- **多平台 Cookie 管理**：扩展了 `cookie_manager.py` 和账号设置 API，支持录入 YouTube Netscape 格式的 Cookie 文本串，并在设置模块中实现 CRUD（包含备注更新）。
- **网络代理配置**：在 `AppConfig` 中扩展了 `youtube_proxy` 属性，优先读取环境变量 `YOUTUBE_PROXY`，如未设置则优雅降级回退至 `BILIBILI_PROXY`。
- **前端一键收录与下载交互**：
  - 更新了 `discoverUtils.ts` 以支持检测 YouTube 频道及视频链接。
  - 在设置页面渲染 YouTube Cookie 管理卡片组件。
  - 在内容库探测面板针对 YouTube 频道和 B 站空间新增了 **“+ 收录为创作者”** 一键动作按钮，以便批量追踪监控同步。

## [Unreleased] - REFACTOR 2026-05

### 🔧 任务 5：工程化审计与全面修复

系统性代码审计，覆盖逻辑漏洞、安全风险、架构问题、工程化规范四个维度，共修复 20+ 处问题。

#### P0 — 严重逻辑漏洞

- **DB 连接 finally 关闭 Bug**：`platform/douyin.py` 中 `_create_video_metadata_table()`、`_save_video_metadata_from_raw()`、`_save_single_video_metadata()` 三个函数移除了错误的 `finally: conn.close()` 模式。线程缓存连接（`get_db_connection()`）不再被意外关闭，消除了同线程后续调用拿到已关闭连接的崩溃风险。
- **异常类名冲突消除**：`core/exceptions.py` 中三个异常类重命名，消除内建/跨模块同名冲突：
  - `PermissionError` → `AccessDeniedError`（不再覆盖 Python 内建 `PermissionError`）
  - `ConfigurationError` → `AppConfigurationError`（消除与 `transcribe/errors.py` 同名冲突）
  - `TranscribeError` → `TranscribeApiError`（消除与 `transcribe/errors.py` 同名冲突）
  - 保留向后兼容别名，更新所有测试引用
- **事务未回滚导致锁死**：`api/routers/assets.py` 的 `delete_asset` 端点 `BEGIN IMMEDIATE` 事务现在在所有异常路径上都会 `rollback()`，内层 try/except 确保无论哪个步骤失败都能正确回滚。

#### P1 — 安全与架构

- **路径注入防御**：`api/routers/settings.py` 的 `transcript_output_dir` 设置增加路径白名单校验（必须在项目目录内）和目录存在性检查。
- **Auth Server 请求体限制**：`douyin/auth_server.py` 增加 10MB Content-Length 上限，防止内存耗尽攻击。
- **架构耦合文档**：`scheduler/ops.py` 和 `scheduler/state.py` 中 scheduler 层对 api/douyin 层的依赖点添加了架构决策注释。
- **transcribe/errors.py 文档更新**：同步更新异常类重命名后的文档注释。

#### P2 — 工程化基础设施

- **CI 流水线**：新增 `.github/workflows/ci.yml`，包含 ruff lint + pytest 两个 job。
- **Pre-commit hooks**：新增 `.pre-commit-config.yaml`，ruff check + ruff format。
- **pyproject.toml 工程化**：
  - 移除死依赖 `questionary`（项目已无 CLI 交互模式）
  - 添加 `[project.optional-dependencies]` dev extra（pytest, pytest-asyncio, ruff, mypy）
  - 添加 `[tool.ruff]` 配置（target-version=py311, line-length=120, lint rules）
  - 添加 `[tool.mypy]` 配置
- **依赖同步**：`requirements.txt` 与 `pyproject.toml` 同步——移除 `questionary`、`requests`（已迁移到 httpx），添加 `pypdf`、`oss2`、`httpx`。

#### P2 — 死代码清理

- `api/routers/tasks.py`：移除 `pause_task` / `resume_task` 两个 501 占位端点
- `store/db.py`：移除空函数 `_invalidate_table_columns_cache()` 及其调用
- `platform/douyin.py`：移除未使用的 `_get_skill_dir()` 定义；移除 3 处 `MIN_VIDEO_BYTES` 局部重定义，统一使用模块级常量
- `douyin/core/following_mgr.py`：移除 3 处未使用的 `db_path` 变量和未使用的 `get_config` 导入
- 6 个文件清理未使用的 `Union` 导入（`core/config.py`, `core/background.py`, `core/exceptions.py`, `platform/douyin.py`, `api/app.py`, `api/routers/douyin.py`, `api/routers/settings.py`）
- `douyin/core/interface.py`：修复 `metadata: dict[str, Any] = None` 类型不匹配 → `Optional[dict[str, Any]] = None`

#### P2 — 日志系统合并

- `logger.py`：`StructuredFormatter` 改为 `JsonFormatter` 子类（消除 ~30 行重复代码）
- `MediaLogger` 方法移除冗余的 `_clean_msg()` 调用（`AnsiStripFilter` 已在 handler 层统一处理）

---

### 🧹 任务 1：清空目录 + 死代码壳 + 孤儿文件

- 删除空目录 `src/media_tools/pipeline/`、`src/media_tools/repositories/`（DDD 重构后未清理的鬼影）
- 删除 `src/media_tools/db/core.py` shim（曾用作 db → store.db 迁移过渡，已无生产代码引用；15 处测试 import 一并迁移到 `media_tools.store.db`）
- 删除 `src/data/`、`src/logs/`（4 月前 f2 日志残骸）、`src/media_tools/downloads/` 三处历史目录
- 删除三处孤儿 SQLite 文件（`douyin_users.db` / `src/data/media_tools.db` / `src/media_tools/douyin_users.db`），仅保留 `data/media_tools.db` 作为唯一正本
- `.gitignore` 显式忽略已删目录防止 IDE/脚本误重建
- `tests/regression/test_recurring_backend.py` 的 BACKEND-004/009 白名单收敛到仅 `store/db.py`

### 🧹 任务 2：transcribe/ 三个 error 模块合一

- 合并 `errors.py` (21行 异常类) + `error_types.py` (60行 ErrorType enum + classify_error) + `error_classifier.py` (111行 ErrorInfo + TranscribeError + Classifier) 三个文件 → 单一 `errors.py` (~200 行，分 3 个章节保留来源标记)
- 公开 API 100% 兼容：`QwenTranscribeError` 系列异常类、`ErrorType` enum、`classify_error` 函数、`ErrorInfo` dataclass、`TranscribeError` 异常、`TranscribeErrorClassifier` 全部可从新 `errors` 模块直接 import
- 8 处生产代码 import 路径迁移；旧 `error_types.py` / `error_classifier.py` 彻底删除（ImportError 验证）
- 新增 `tests/test_error_module_consolidation.py` 3 条契约测试：所有公开 API 可 import + 旧模块路径必须 ImportError

### 🧹 任务 3：API 字段 snake_case 单边发车

- `src/media_tools/accounts/status.py` 删除 3 处 `accountId` / `accountLabel` dual-emit，API 响应统一 snake_case
- 前端 `types/index.ts` 删除 `QwenStatusAccount.accountId?` / `accountLabel?` 等 `@deprecated` camelCase 字段
- 前端 `services/dashboard.ts` 同步删除 `DashboardData.quota_status.accounts[].accountId?` 等字段
- 前端 `pages/Home.tsx` inline 类型清理 `accountId?` 字段
- 前端 `hooks/useSettings.ts` 删除 `a.account_id || a.accountId` 兼容 fallback（2 处）
- 新增 **`tests/api/test_no_camelcase_in_responses.py`** 2 条契约测试：
  1. 遍历所有无参 GET 路由，用 TestClient 发请求，递归扫 JSON keys 断言无 camelCase
  2. 扫描前端 types/dashboard/Home/useSettings 4 个文件无 `accountId?:` `accountLabel?:` 残留
- 注：`src/media_tools/transcribe/account_status.py` 整个文件仍含 camelCase 输出（`accountId/authStatePath/quotaError` 等），但**该文件全仓零 import**（属潜在死代码），不在任务 3 scope 内，留待后续清理任务
- 注：`frontend/src/services/settings.ts` 等的 `accountId` 是 JS 函数参数名（局部变量），非 API 契约字段，按 JS 惯例保留

### 🧹 任务 4：配置层级 5→2 + cache TTL 300→5

- `src/media_tools/core/config.py` 把 `_settings_cache_ttl` 从 **300 秒（5 分钟）→ 5 秒**：DB 直接改 setting 后最坏 5 秒被新读取看到（历史值 300 导致 `export_format=pdf` 等设置长时间不生效）
- 新增 **`docs/architecture/config.md`**：明确"两层模型"——Layer 1 = `SystemSettings` 表（运行期 mutable），Layer 2 = `config/config.yaml` + `.env` + env vars（启动一次性）；外加调用规范（生产代码走 `AppConfig.get`，仅 bootstrap 文件允许直接 `os.environ.get`）
- 新增 **`tests/test_config_layers.py`** 4 条契约测试：
  1. `test_settings_cache_ttl_is_bounded`：TTL 必须 ≤ 30 秒（卡 300 秒回滚）
  2. `test_settings_change_via_api_invalidates_cache_immediately`：API 路径写入立刻清缓存
  3. `test_settings_change_in_db_visible_within_ttl_plus_buffer`：DB 直写后 TTL+1 秒内能读到新值
  4. `test_no_scattered_os_environ_get`：`os.environ.get` 在 src 内仅允许出现在白名单 6 个 bootstrap 文件
- 新增 **`tests/test_export_format_changes_take_effect.py`** 2 条 e2e 测试：锁住 v2026-05 之前坑用户的 `export_format=pdf` 事故防回归

### 🐛 REFACTOR 之后的实战修复

- **重复浮动球去重**：`AppLayout.tsx` 之前误加了一个 `FloatingTaskButton` 钉在 `fixed bottom-6 right-6`，但 `TaskIsland.tsx:164` 本身已经有一个相同位置的 dynamic island toggle（带进度环 SVG + ping 动效）。两者堆叠 → 用户看到"一个大圈一个小圈"。删掉 AppLayout 里的副本，保留 TaskIsland 内置版（功能更全）。
- **`_do_flow` 失败时清掉云端孤儿 recordId**：`src/media_tools/transcribe/flow.py` 之前 `delete_record` 只在 `_do_flow` 成功路径调用，OSS 上传超时 / record/start 失败 / poll 超时 / download 失败 / 用户取消等任意异常路径都会让已分配的 recordId 留在千问账号"记录"列表里变孤儿（实测一周累积 64 条）。
  - 拿到 token 之后整段 `_do_flow` body 用 `try / except BaseException` 包住
  - 新增内部 helper `_safe_cleanup_failed_record`，`asyncio.shield` 防外层 cancel 打断，任何 cleanup 异常都吞掉避免掩盖原始异常
  - 即使 `should_delete=False`（用户保留成功记录的配置）也清理失败记录——失败 record 没内容，留着只是噪音
  - 新增 **`tests/test_flow_cleanup_orphan_record.py`** 3 条回归测试：上传失败触发 cleanup / export 失败触发 cleanup / cleanup 自身失败不掩盖原异常
- **存量孤儿 recordId 一次性清理脚本**：`scripts/cleanup_orphan_qwen_records.py`
  - 扫 `data/logs/media_tools_*.log`，把 `[file] recordId: X` 分配行和"`已达最大尝试次数 (N): /path/<file>`" ERROR 行 + 同秒 `保留在账号 X` WARNING 行配对（按 filename 关联账号，并发场景下也准确）
  - 同 filename 后续有 `md/docx/pdf saved:` 表示最后一个 recordId 已被成功路径清理，剔除
  - 默认 dry-run，`--apply` 才实际删；`--days N` 控制扫描窗口
  - **实战执行**：7 天窗口扫到 64 条孤儿，按账号分组 5 批调 `delete_record` 全部成功（qingyin 23 / guiqing 34 / addision 7 / qinggui 0），0 异常
- **账号分配从 round-robin cursor 升级到 LRU**：`src/media_tools/transcribe/models.py` 的 `AccountPool.acquire` 之前用 `cursor % len(candidates)`，但 `candidates` 大小随并发 idle 账号数变化，cursor 不能保证轮转——多文件并发时第一位账号(本仓 `guiqing`)会被反复打中(实测 5 文件失败 4 个都打 `guiqing`)。
  - 把 `_cursor: int` 换成 `_use_count: dict[account_id, int]`
  - `acquire` 排序键：`(0 if idle else 1, use_count asc)` → idle 优先，同 idle 状态下用过最少的优先
  - 保留 `preferred_account_id` 命中直接返回(resume 路径)、`exclude` 过滤(AUTH/QUOTA 错误后)
  - `get_stats` 新增 `use_count` 字段供观测
  - 新增 **`tests/test_account_pool_lru.py`** 5 条测试：均匀分配 / LRU 顺序 / preferred 优先 / excluded 跳过 / idle 优先级覆盖 LRU
- **`AccountPoolService` 单例化（修真上传锁失效 bug）**：`src/media_tools/accounts/service.py`。之前每次 `create_orchestrator()` 都新建 `AccountPoolService`，新实例的 `_upload_locks: dict` 是空的——跨 orchestrator 同账号的 upload lock 互相不可见。`workers/transcribe.py:17`、`transcribe/worker.py:31/486/555` 等多个入口都会创建新 orchestrator，retry 链路也是。日志佐证：同账号 `8341abe3` 在一天内出现了 N 次"`上传锁创建: account=...`"日志，理论上应该只 1 次。结果：千问端同账号被多文件并发上传打爆 → OSS write timeout 大量失败（实测 5 文件并发全挂）。
  - 加 module-level `_singleton: Optional[AccountPoolService]` + `get_account_pool_service(...)` + `reset_account_pool_service()`（测试用）
  - `threading.Lock` 保护 lazy init，多线程 / 多协程并发首访问安全
  - `transcribe/service.py:60` 和 `api/routers/metrics.py:49` 改走单例
  - `resolve_accounts` 改为真正幂等：账号 ID 集合未变时不重建 `AccountPool`，保留 `_use_count` LRU 历史
  - 新增 **`tests/test_account_pool_service_singleton.py`** 4 条测试：多次调用返回同一实例 / upload lock 跨 caller 共享 / reset 后拿到新实例 / 类直接实例化兼容性
- **OSS multipart 上传换成 `oss2.resumable_upload` (官方 SDK,断点续传)**：`src/media_tools/transcribe/oss_upload.py`。
  之前是手写 multipart producer/consumer + 单 part 30s 写超时 + 任一片超时就 abort 整次上传——大文件极度脆弱,1.8-4.3 GB 的视频反复失败(`'Connection aborted.', TimeoutError('The write operation timed out')`),小 mp3 文件却能秒传成功,佐证不是带宽问题而是"100+ part 里只要 1 个抖动就整体崩"的脆弱模型。
  - 新增 `oss2>=2.18` 依赖(`pyproject.toml`)
  - 新增 `_build_oss2_bucket(token)` + `_resumable_upload_via_oss2(...)` 用阿里官方 SDK
  - **checkpoint 落盘**到 `data/.upload_cp/`,网络中断 / 进程崩了下次同 fileKey 上传自动从断点继续(不用从 part 1 重传)
  - **part 级重试**(oss2 内置默认 5 次): 单 part 抖动只重试该 part,不影响其它已传 part
  - **connect/read timeout 调大到 120s**: 容忍瞬时网络抖动(旧版 30s 极易触发)
  - `progress_callback` 桥接成原 `part-uploaded` 事件,`flow.py` 的进度日志器无需改动
  - `direct` 模式(<100MB 小文件 presigned URL)保持不变,不碰 oss2
  - `buffer` 模式 + multipart 组合明确报错(历史上没人用,简化心智模型)
  - 新增 **`tests/test_oss_upload_resumable.py`** 5 条测试:`_resolve_part_size` 未变 / multipart 模式调 oss2 / 进度事件契约 / direct 模式不碰 oss2 / buffer+multipart 报错
- **OSS 上传层清理:删除 ~300 行手写 multipart 死代码**:`oss_upload.py` 从 540 行降到 238 行(-56%)。
  - 删除 `initiate_multipart_upload` / `upload_part` / `complete_multipart_upload` / `abort_multipart_upload` / `parse_upload_id` / `_ChunkedFileReader` / `CHUNK_SIZE` 等手写函数(切到 oss2 后再无人调)
  - 删除 `_open_request` + `_RequestsResponseAdapter` urllib 适配链
  - 删除整个 **`oss_sign.py`** 文件(MD5/签名/URL 构造只服务于手写 multipart,已无 importer)
  - 简化 direct 模式:`direct_upload_with_presigned_url` + `_direct_upload_with_presigned_url_from_path` 合并为单一 `_direct_put(url, data, mime_type)`,直接用 `requests.Session.put`,放弃 urllib_request.Request 适配层
  - direct PUT timeout 30s → 120s(与 multipart 一致)
  - 移除 `multipart-started` 事件(没有真 uploadId 可报——oss2 自己管 uploadId 生命周期,我们不需要拿出来),`flow.py:600` 对应死 elif 同步删
  - 净效果:233/233 测试照过,代码量减半,oss2 是唯一 multipart 路径,没有"两套实现"心智负担
- **C-1 HTTP 层统一到 `httpx`(替代 `requests` + `urllib` + 自写适配链的混用)**:`src/media_tools/transcribe/http.py` 重写。
  - `RequestsApiContext` (基于 `requests.Session` + `asyncio.to_thread` 包同步成 async,~80 行) → `HttpxApiContext` (基于 `httpx.AsyncClient`,~30 行)
  - `_download_file` (`urllib.request.urlopen` + 整文件读内存 + 手写 `time.sleep` 退避) → `httpx.AsyncClient.stream("GET", ...)` 流式落盘 + `await asyncio.sleep` 退避
  - `oss_upload._direct_put` (`requests.Session.put` + `asyncio.to_thread` + `_get_session`/`_SESSION_LOCK` 整套基础设施) → `httpx.AsyncClient.put`,删除 session 池管理
  - `httpx.Timeout(connect=10, read=N, write=N, pool=5)` 分别配 (旧版单一 timeout 一刀切)
  - `download_file` 改 `follow_redirects=True` (export URL 可能 302 到 OSS 下载地址)
  - 公开类名通过 `RequestsApiContext = HttpxApiContext` 别名保留,所有外部 import 零改动
  - **cleanup 保障**: `flow.py:_do_flow` 失败兜底 `delete_record` 调用栈不动,云端孤儿清理逻辑完整保留;`tests/test_flow_cleanup_orphan_record.py` 3 条全过
- **C-2 `scheduler/registry.py` 合并进 `base.py`**:`registry.py` 单独存在的唯一理由是"避免循环导入"(历史从 base.py 拆出去)。后续重构让 base 不再需要反向导入 registry,18 行的小文件徒增认知负担。
  - `_WORKER_REGISTRY` + `register_worker` 装饰器搬进 `base.py` 顶部
  - 外部 API 不变(`register_worker` 仍可从 `media_tools.scheduler` 直接 import)
  - 诚实评估:C-2 真正有价值的合并只有这一个。`state.py`/`retry.py` 各有清晰责任且跨 api 边界用,贸然合并破坏边界,**不做**

---

## [2.5.5] - 2026-05-25

### ✨ 新增

- **大文件预切分（> 6 GB 自动按时长均分）**：千问平台严格拒绝单文件 > 6 GB 的转写请求，超大文件之前会在云端环节失败浪费已耗的上传时间。新增 `src/media_tools/transcribe/splitter.py`，在 `worker.py:run_local_transcribe` 入口检测，对 `> 6 GB` 文件用 ffmpeg `-c copy` 流复制按时长均分成 N 段（每段 ≤ 5.5 GB 留 buffer），每段作为独立转写任务（不合并结果）。
  - 切分缓存路径：`data/downloads/.split_cache/<original_asset_id_hex>/<stem>__partNofM.mp4`
  - 切分用 fast-seek（`-ss` 放 `-i` 前）+ `-c copy`，8 GB 文件 ~30-60 秒搞定，无重编码
  - 每段成功转写后**单独**清理 part 文件，失败的 part 保留供排查
  - 利用现有架构 `asset_id = sha1(absolute_path)`（`store/path_utils.py:35`），两个 part 自然获得独立 `asset_id` / 独立 `transcribe_runs` 行 / 独立 resume 链路。数据库 schema 零改动
  - 切分失败（ffmpeg 报错 / 文件损坏）会在日志记 ERROR 并跳过该文件，不阻塞批量其他文件

- **OSS 上传配置项**：`core/config.py` 新增 `qwen_oss_upload_concurrency`（默认 6，clamp 1-32）和 `qwen_oss_part_size_mb`（默认 0 = 按文件大小自动选 5/16/32 MB）。两者均支持 `SystemSettings` 表覆写或环境变量 `QWEN_OSS_UPLOAD_CONCURRENCY` / `QWEN_OSS_PART_SIZE_MB`。

### 🔧 改进

- **OSS 上传性能优化（预期单流 1.3 MB/s → 4-6 MB/s）**：诊断显示真实瓶颈在 `oss_upload.py` 的单流串行 + 无 keep-alive + 小分片，不是带宽。`upload_file_to_oss` 重构为：
  - **`requests.Session` 替代 `urllib.request.urlopen`**：模块级共享 Session + `HTTPAdapter(pool_connections=10, pool_maxsize=50)`，urllib3 PoolManager 底层 thread-safe，所有 `asyncio.to_thread` worker 复用同一连接池。消除每分片新建 TCP/TLS 握手的开销
  - **`_RequestsResponseAdapter`**：保留原 `with _open_request(req) as response:` 调用契约，所有 OSS 调用（initiate/upload_part/complete/abort/direct）零改动
  - **分片大小动态化**：`< 1 GB → 5 MB`、`< 5 GB → 16 MB`、`≥ 5 GB → 32 MB`。8 GB 文件分片数从 1667 降到 256，OSS API 调用频次降 6×
  - **单文件内并发分片上传**：producer/consumer 模式，1 个 producer 边读边投到 `asyncio.Queue(maxsize=concurrency)`（背压控制内存），N 个 consumer 并发跑 `upload_part`。任一抛错则 `asyncio.gather` 取消所有兄弟，外层 `abort_multipart_upload` 兜底清理。完成后按 `partNumber` 升序排序再 complete（OSS API 要求）
  - 内存峰值 ≈ `2 × concurrency × part_size`，默认 ≈ 192 MB / 文件
  - 小文件（< 100 MB）仍走 `direct` 分支不受影响

- **进度日志单调性**：`flow.py:571` `part-uploaded` 事件优先读 `completed`（已完成数）算 percent，fall back 到 `partNumber`（兼容旧路径）。并发上传时 partNumber 不再单调到达，但 `completed` 计数能保证日志的 `upload progress: X/Y (P%)` 仍然单调递增。

---

## [2.5.4] - 2026-05-24

### ✨ 新增

- **本地转写默认勾选"删除源文件"**：`useLibraryDetail.ts` 把 `deleteAfter` 初始值改为 `true`，提交后也重置为 `true`。这是高频用户偏好——大多数转写完成后用户希望本地源文件被清理，少数想保留的可以手动取消勾选。

### 🐛 修复

- **PARTIAL_FAILED 任务无法重试**：pipeline / batch_pipeline 的 `_build_subtasks`（`src/media_tools/transcribe/worker.py:228`）此前**不给 failed 子任务记录 `video_path`**，导致：
  - 前端 `failedRetryableCount` 计算成 0，"只重试失败" 按钮根本不显示
  - 后端 `/tasks/{id}/retry-failed` 收集到 0 个路径，直接返回 409 "没有可重试的失败视频路径"
  现在 failed 项必带 `video_path`。
- **子任务行内"重试任务"按钮在 PARTIAL_FAILED / COMPLETED 上 409**：`TaskItem.tsx:736` 此前一律调 `rerunTask`，但 `rerunTask` 后端要求状态为 `FAILED/CANCELLED/PAUSED`，部分失败/已完成状态点了就 409。现在按状态分流：失败/取消/暂停走 `rerunTask`，其它走 `retryFailedSubtasks`。
- **`handleRetry` 在 PARTIAL_FAILED 上误重跑已成功视频**：`useTaskActions.ts` 此前对部分失败任务也走全量重提交，会把已成功的视频再跑一遍。现在 `PARTIAL_FAILED` 优先调 `retryFailedSubtasks`，失败再回退到全量重试。
- **TaskIsland 浮窗任务卡片 PARTIAL_FAILED 状态没重试入口**：`TaskIsland.tsx` 之前只有 `isFailed` 才显示重试图标，部分失败任务在浮窗里**完全没有可点的操作**。现在 `isPartial` 也显示，按钮 title 提示"只重试失败子任务"。

### ✅ 测试

- 更新 `TaskItem.test.tsx`：原"COMPLETED 任务点'重试任务'期望调用 `rerunTask`"的测试是错的（产线会 409），改为期望调用 `retryFailedSubtasks`，并新增 FAILED 任务仍走 `rerunTask` 的覆盖。
- 后端全套：302 passed / 3 skipped / 0 failed。

---

## [2.5.3] - 2026-05-21

### 🐛 修复

- **Python 3.9 兼容性**：`transcribe/worker.py` 和 `transcribe/preview.py` 补充 `from __future__ import annotations`，修复 `str | None` 联合类型语法在 Python 3.9 下的 `TypeError` 崩溃。
- **变量遮蔽导致 `TypeError`**：`bilibili/core/temp_files.py` 中 `managed_temp_file` 参数 `dir` 遮蔽内置 `dir()`，修复时写的 `if 'handle' in dir()` 实际调用了参数 `None`。将参数重命名为 `directory`。
- **列缓存 ID 重用污染**：`store/db.py` 的 `_table_columns_cache` 使用 `id(conn)` 作键，CPython 中对象垃圾回收后 ID 可被重用，导致测试返回错误列集合（如 `auto_sync` 列误报存在）。直接移除缓存（`PRAGMA table_info` 本身极快）。
- **缺少 `import sqlite3`**：`transcribe/flow.py` 和 `core/cookie_manager.py` 捕获 `sqlite3.Error` 但未导入 `sqlite3`，运行时触发 `NameError: name 'sqlite3' is not defined`，并进一步导致 E2E 测试 `disk I/O error`（异常路径未释放连接锁）。
- **数据库连接缓存跨测试污染**：`get_db_connection()` 的线程本地缓存不感知 `_db_path` 变化，E2E 测试修改数据库路径后仍返回旧连接。添加 `_db_path` 变化检测与自动清理。
- **前端回归行数超限**：`Discover.tsx` 305 行超过 300 行限额。合并 4 处 `catch/finally` 块并移除冗余注释，精简至 299 行。
- **全量同步 Worker 三态终局逻辑**：`full_sync_worker.py` 此前无论成败一律调用 `finalize_success`，现改为：全部成功 → `COMPLETED`、部分成功 → `PARTIAL_FAILED`、全部失败 → `FAILED`。
- **任务取消竞态条件**：`api/routers/tasks.py` 的 `delete_task` / `cancel_task` 在取消后未做身份校验，可能导致取消的是重入后的新任务。添加 `is` 身份检查。
- **`pathlib.Path` 与 `fastapi.Path` 命名冲突**：`assets.py` 和 `tasks.py` 同时导入 `pathlib.Path` 和 `fastapi.Path` 导致 `TypeError`。将 `pathlib` 导入重命名为 `_Path`。
- **仓库层 14 个写操作缺少 `conn.commit()`**：`scheduler/repository.py` 中 `create`、`create_running`、`update_progress`、`mark_running`、`mark_completed`、`mark_failed`、`update_heartbeat`、`patch_payload`、`set_auto_retry`、`update_priority`、`delete`、`clear_history`、`clear_all_history`、`delete_all_except` 均已补充 `commit()`。
- **`auto_sync` 列缺失防御**：`scheduler.py` 和 `metrics.py` 直接 `WHERE auto_sync = 1` 查询，在旧数据库或测试环境中崩溃。添加列存在性检查。
- **临时文件 `NameError`**：`bilibili/core/temp_files.py` 的 `finally` 块中若 `io.open()` 失败，`handle` 变量不存在。添加存在性守卫。
- **健康检查 `OSError` 未捕获**：`scheduler/health.py` 检查文件存在性时未捕获权限错误，可能导致 dashboard 健康接口崩溃。
- **`settings.py` 删除账号无 404**：`delete_qwen_account` 未检查 `rowcount`，删除不存在的账号仍返回 200。现返回 404。
- **后台任务注册竞态**：`scheduler/state.py` 中 `_register_background_task` 未取消旧任务就注册新任务，可能导致内存泄漏。
- **前端 Settings 组件 Props 类型错配**：`AccountSettingsSection.tsx` 中 `editingRemarkDouyin/Bilibili/Qwen` 声明为 `string | null`，与父组件 `Settings.tsx` 的 `{ id: string } | null` 及子组件 `AccountExpandable` 不匹配；`handleClaimQuota` 声明为 `(accountId: string) => Promise<void>`，与实际无参签名不符。统一修正后 TypeScript 编译通过。
- **TaskIsland 未知类型访问**：`TaskIsland.tsx` 的 `getTaskTitle` 从 `Record<string, unknown>` 直接读取 `p.msg`、`p.creator_name`、`p.uid`，TypeScript 报错 `Type '{}' is not assignable to type 'string'`。添加 `typeof ... === 'string'` 守卫后编译通过。
- **Python 未使用导入**：移除 `platform/bilibili.py` 的 `subprocess` 和 `api/routers/tasks.py` 的 `timedelta` 未使用导入。

### 🔧 改进

- **测试套件**：修复后全量测试 300 passed / 3 skipped / 0 failed（此前 291 passed / 1 failed / 多次 `sqlite3` 相关错误）。

---

## [2.5.2] - 2026-05-20

### 🔧 改进

- **设置页模块化拆分与重构**：将 `Settings.tsx` 页面模块化重构拆分为多个小型的子组件（`AccountExpandable.tsx`, `AccountSettingsSection.tsx`, `PreferenceSettingsSection.tsx`, `ScheduleSettings.tsx`, `SettingsLayout.tsx`）与逻辑 Hook `useSettings.ts`，确保前端页面代码全部在 300 行限额以内。
- **类型安全及编译清理**：
  - 修复 `CreatorDetail.tsx` 和 `Discover.tsx` 中由于缺少 `Download`, `Trash2`, `FileAudio` 等图标引入和状态解构引起的编译错误。
  - 移除了 `AccountExpandable.tsx` 中未使用的 `useRef`。
  - 移除了 `Library.tsx` 和 `useLibraryDetail.ts` 中多处的 `any` 类型强制转换与双重否定警告。

### 🐛 修复

- **修复备注状态隔离回归问题**：还原了 `Settings.tsx` 中三个平台独立的 `editingRemark` 局部状态，解决回归测试 `test_settings_remark_state_isolated` 报错，确保测试套件回归通过。

---

## [2.5.1] - 2026-05-19

### 🐛 修复

- **Discover 页面支持直接视频链接下载**：此前仅支持创作者主页链接，新增 `detectLinkType()` 识别单个视频链接（抖音视频、B站视频/UP空间），对非主页链接提供「直接下载 + 直接转写」快捷操作卡片
- **B站下载格式选择**：`bilibili.py` 中 yt-dlp `format` 改为优先选择 H.264(AVC) 编码（`best[vcodec~='^avc']...`），避免下载 AV1 编码视频导致 Qwen 转写返回 `recordStatus=40`
- **转写重试不再误切账号**：`SERVICE_UNAVAILABLE`（`recordStatus=40`）属于平台级服务不可用，不再切换账号，保留在原账号链路等待重试
- **Pipeline 重试支持已有视频**：`skip_existing=True` 时 yt-dlp `download_archive` 会跳过已下载视频导致 `new_files=[]`，现增加 `_find_existing_videos_for_pipeline()` 回查 DB + 扫描下载目录获取已有视频路径
- **B站视频入库容错**：`_persist_bilibili_assets_to_db()` 中 UP 主 ID（`mid`）为空时不再跳过入库，使用 `"unknown"` 占位符，确保单个 B站视频也能进入素材库
- **Qwen 账号池加载**：`AccountPoolService.resolve_accounts()` 现在同时加载 `active` 和 `rate_limited` 状态的账号；`mark_status()` 仅在 `expired` 时排除账号，`rate_limited` 不再永久排除
- **Qwen 额度检测**：`get_quota_snapshot()` 增加 `NOT_LOGIN` 错误码检测，返回友好错误提示
- **CloudCleanupService**：修复空 `auth_state_path` 导致的清理失败
- **前端 Node.js 弃用警告**：`package.json` dev/build 脚本增加 `NODE_OPTIONS='--no-deprecation'`

---

## [2.5.0] - 2026-05-18

### 🎨 UI — Editorial Operations Studio 全站重设计

从 "Compact Tech / Glassmorphism" 迁移到 **Editorial Operations Studio** 设计语言：编辑式杂志风格的运营控制台，暖色调暗色界面，衬线显示字体 + 单色铜锈强调。

**设计系统（`src/index.css`）**

- **字体栈**：Fraunces（可变衬线，wght 400–700 + SOFT 0–100 + opsz 9–144）+ Geist（技术正文）+ JetBrains Mono（数据/ID/时间戳）+ Noto Serif SC（中文衬线）。fonts 通过 `index.html <link>` 加载（postcss 安全）
- **色板**：`--color-ink #0c0b09` / `--color-paper #15130f` / `--color-vellum #1c1a16` / `--color-bone #f3eedb` / `--color-ash #8a8275` / `--color-smoke #58544a` / `--color-rust #c66b3e`
- **状态色**：`--color-patina #87a878`（成功） / `--color-ember #d4a850`（警告） / `--color-iron #b25950`（失败）
- **边角**：`--radius-card: 0` 锐利，分隔靠 hairline（`rgba(243, 238, 219, 0.04 / 0.08 / 0.14)`）
- **新原语类**：`.numeral` / `.eyebrow` / `.mono-cap` / `.lead` / `.btn-sharp` / `.ed-card` / `.ed-table` / `.draw-line` / `.rule` / `.stagger` / `.bloom-enter` / `.ticker-drift` / `.rail-item`

**重设计页面**

- `AppLayout.tsx` — 76px 字体导航栏（衬线「**媒**」logomark + 单字 + 英文 caption）+ 实时任务 ticker（含 pulse dot）+ Command Palette（⌘K）
- `Home.tsx` — 工作台刊头 + 4 个 NumberFlow 滚动 hero 数字 + 「最近动态」分类账 + 「快捷操作」清单 + 创作者名册 hairline 网格 + 失败摘要 + 最近文稿
- `Library.tsx` — 内容库刊头 + 名册 hairline grid（hover 显示同步/更多）+ 添加创作者下划线输入 + 编辑式删除确认
- `Discover.tsx` — 发现页 + URL 输入 + 选择卡片 + sticky 底部派发栏
- `Tasks.tsx` — 任务中心 4 个 NumberFlow stat + 编辑式 tab + TaskItem 列表
- `Transcripts.tsx` — 420px 左侧名册（未读小圆点 + 收藏星）+ 右侧阅读器
- `TranscriptReader.tsx` — Fraunces 大标题正文 + 1px hairline 进度条 + TOC 左侧 2px rail 高亮 + 可展开搜索 + `prose-invert` 自定义
- `CreatorDetail.tsx` — 返回链接 + Fraunces 大标题 + 编辑式 tabs + 失败素材左侧 2px 铁锈 rail + 文件夹浏览器
- `TaskItem.tsx` — 删除所有圆角胶囊（`rounded-md/-xl/-[8px]`），保留 `rounded-full` 给状态点；进度条改为 1px hairline + 锈色填充；剩余条数胶囊改成数字
- `badge.tsx` 重写：胶囊形 → 边框 + uppercase 标签

**polish**

- 浏览器 title → `媒 · Media Studio`
- favicon SVG → 衬线「**媒**」字（锈色 on ink）
- `@number-flow/react` 接入 Home 和 Tasks 所有 hero 数字

**Dead code 清理（共 ~417 行）**

- 删除 `src/components/ui/SearchOverlay.tsx`（204 行）— 已被 Command Palette 取代
- 删除 `src/components/layout/TaskMonitorPanel.tsx`（213 行）— 已被全局任务 ticker 取代

> 早期分支 `cleanup-phase1` 中亦删除了 Sidebar / BottomNav / WidgetGrid / Widget / AppleEmptyState 等 Apple Soft 风格遗留组件。

---

## [2.4.0] - 2026-05-14

### 🎨 UI — iOS Widget 风格前端像素级对齐

基于 `frontend/public/prototype.html` 进行全站视觉重构，对齐 Apple 原生设计语言：

- **工作台** (`Home.tsx`)：Small/Medium/Large 三种 Widget 尺寸；widget 数值字间距 `tracking-[-1px]`；进度条圆角 `rounded-[3px]`；活跃任务绿色"同步中..."状态文本；阶段指示器非激活色 `#F2F2F7`
- **内容库** (`Library.tsx`)：搜索框字体 `text-[15px]`；分段控制器精确到 `p-[3px]` / `py-[7px]`；响应式断点统一为 `max-sm`
- **设置页** (`Settings.tsx`)：项内边距 `px-[18px]`；value 文字 `text-[15px]`；icon 背景和颜色全部改用 Apple 原生 rgba 值（如 `rgba(255,159,10,0.12)`）；hover 背景 `rgba(128,128,128,0.04)`
- **侧边栏** (`Sidebar.tsx`)：logo `text-[20px] font-bold`；导航图标 `size-[22px]`；间距 `gap-2.5`
- **底部导航** (`BottomNav.tsx`)：标签 `text-[10px]`；图标 `size-[22px]`；间距 `gap-0.5`
- **开关** (`switch.tsx`)：旋钮位置精确到 `left-[20px]`
- **空状态** (`AppleEmptyState.tsx`)：标题 `text-[20px]` 颜色 `#8E8E93`；padding `py-[60px]`
- **CSS 变量**：Apple teal `#5AC8FA`、dark warning `#FF9F0A`

### 🔧 变更

- **前端路由重构**：`/inbox` → `/home`（工作台）、`/creators` → `/library`（内容库），取消 `/discover`
- **WidgetGrid**：移除 `sm:grid-cols-3`，仅保留 2 列/4 列断点

---

## [2.3.0] - 2026-05-11

### 🎉 新增

- **并发数自动跟随账号池**：实际转写并发数 = Qwen 活跃账号数（`effective_concurrency = n_accounts`），添加账号即可线性提升并发，无需手动设置
- **额度领取终端日志**：手动领取和定时自动领取均输出详细日志，包含账号名称、领取结果、额度变化、跳过原因
- **API 并发数验证**：`POST /api/v1/settings/global` 的 `concurrency` 参数添加 1-100 范围校验

### 🔧 变更

- **移除前端并发数输入框**：并发数由 Qwen 账号池自动决定，前端设置页面不再展示并发数配置项和"保存并发设置"按钮
- **设置缓存 TTL 从 5 分钟降至 30 秒**：减少配置修改后的生效延迟，写入时仍立即清除缓存
- **手动领取额度不再受本地缓存拦截**：`claim_qwen_quota()` 传 `force=True`，直接调 Qwen API，由 API 返回真实结果

### 🐛 修复

- **修复额度领取时区 bug**：`today_key()` 原来使用 UTC 时间，导致北京时间凌晨 0:00~8:00 之间手动领取被误判为"昨日已领取"而跳过。改为本地时间，与定时任务 CronTrigger 一致
- **修复手动领取被本地缓存拦截**：手动点击「领取今日额度」时 `has_claimed_equity_today()` 误判导致不调 API，现已传 `force=True` 绕过缓存
- **修复 API 307 重定向**：FastAPI 路由统一添加 `redirect_slashes=False`，消除尾部斜杠导致的 307 Temporary Redirect

---

## [2.2.1] - 2026-05-10

### 🎉 新增

- **导出格式扩展**：转写文稿导出格式从 2 种增加到 5 种
  - 新增 **PDF** (fileType=1)、**SRT 字幕** (fileType=2)、**TXT 纯文本** (fileType=7)
  - 原有 DOCX (fileType=0)、MD (fileType=3) 保持不变
  - 前端设置页和后端 API 同步更新，支持全部 5 种格式选择

### 🔒 安全

- **修复 Cookie 泄露漏洞**：`.pipeline_state.json` 的 `error_message` 字段中可能包含完整的 HTTP 请求头（含 Cookie），现已自动脱敏处理
  - 新增 `_sanitize_error_message()` 函数，保存状态前自动将 `cookie:`、`tongyi_sso_ticket=` 等敏感信息替换为 `[REDACTED]`
  - 已清理现有 `.pipeline_state.json` 中的 26 条敏感记录

### 🐛 修复

- **修复文件夹扫描转写强制删除源文件**：`creator_transcribe_worker` 在转写完成后无条件调用 `cleanup_paths_allowlist()` 删除视频，忽略了全局「自动删除源视频」设置
  - 现在读取全局 `auto_delete` 设置，仅当 `auto_delete=True` 时才执行源文件清理
  - `auto_delete=False` 时只清理 `.cache` 临时目录，不删除视频文件
- **修复 Pipeline/BatchPipeline 的 auto_delete 默认值**：`PipelineRequest` 和 `BatchPipelineRequest` 的 `auto_delete` 默认值从硬编码 `True` 改为 `None`
  - 当 API 调用未指定 `auto_delete` 时，回退到全局设置 `get_runtime_setting_bool("auto_delete", True)`
  - 确保所有路径（pipeline、batch、creator transcribe）统一遵守用户的全局设置
- **移除 Orchestrator 中的重复删除逻辑**：`OrchestratorV2` 中 `remove_video or not keep_original` 的视频删除逻辑与 worker 层的 `auto_delete` 重复且冲突
  - 删除决策统一收归 worker 层，Orchestrator 不再自行删除视频文件
  - 移除 `PipelineConfig.remove_video`、`PipelineConfig.keep_original` 属性
  - 移除 `AppConfig.pipeline_remove_video`、`AppConfig.pipeline_keep_original` 环境变量配置
  - 状态摘要中用 `auto_delete` 替代原有的 `pipeline_remove_video`/`pipeline_keep_original`
- **修复文件夹扫描转写误删本地视频**：`creator_transcribe_worker` 处理的是用户本地文件，无论全局 `auto_delete` 设置如何，都不应删除源视频
  - 移除 `cleanup_paths_allowlist()` 调用，只保留 `.cache` 临时目录清理
  - 移除 `_build_cleanup_candidates()`、`_cleanup_retry_delay_seconds()` 等不再使用的函数
  - `auto_delete` 全局设置现在仅影响 Pipeline 流水线（下载→转写→清理），不影响本地文件扫描转写

---

## [2.2.0] - 2026-05-06

### 🎉 新增

- **领域驱动架构（DDD）**：引入完整的领域驱动设计架构
  - **领域层** (`domain/`)：富领域实体（Asset、Creator、Task、Transcript）、仓储接口、领域服务
  - **基础设施层** (`infrastructure/db/`)：SQLite 仓储实现（工厂函数模式）
  - **应用层** (`application/pipelines/`)：业务管道编排（VideoDownloadPipeline、TranscribePipeline、ExportPipeline）
  - **表示层** (`presentation/api/v2/`)：REST API v2 路由、WebSocket 实时推送
  - **迁移适配层** (`migration/`)：旧服务到新架构的桥接，保持向后兼容
- **Ghost transcripts 清理**：`reconcile_transcripts()` 新增 prune 逻辑，清理 DB 中已完成但文件已不存在的"幽灵"记录
- **健康检查脚本**：`scripts/health_check.py` 检查 4 类一致性问题（DB与文件系统同步）
- **失败原因聚合视图**：API + Settings 页表格展示最近 N 天 Top 错误类型
- **PARTIAL_FAILED 任务状态**：区分"全失败"与"部分失败"，显示"重试失败子任务"按钮
- **断点续传增强**：
  - `flow` 实现 `export_url` 续传分支（Step 13a）
  - `flow` 实现 `gen_record_id` 续传分支（Step 13b，带 fallback）
  - `orchestrator` 检测可续传 run

### 🔧 改进

- **代码重构全面完成**：完成 4 个阶段的系统重构
  - **Phase 1 - 基础架构优化**：统一配置系统（AppConfig）、统一错误处理（异常类型 + 中间件）、日志标准化
  - **Phase 2 - 核心模块重构**：下载器职责分离（接口 + 实现）、管道流程重构（PipelineStep + 步骤实现）、任务系统优化（TaskService）
  - **Phase 3 - API层优化**：提取 AssetService、CreatorService，实现路由层与服务层分离
  - **Phase 4 - DDD架构落地**：领域驱动架构完整实现，33个单元测试全部通过
- **命名标准化**：移除版本号命名（orchestrator_v2.py → orchestrator.py）
- **WebSocket 错误日志防抖**：添加 `_lastWsErrorLog` 状态，避免 `onerror` 每秒多次触发
- **路径遍历检测优化**：移除过于宽泛的 `..` 字符串检查（文件名可能包含 `....`），改用 `os.path.commonpath()` 做准确检测
- **日志归档策略**：`logs/` 目录改为归档不删，便于事故回放分析

### 🐛 修复

- 修复 WebSocket 错误日志持续打印问题（添加 1 秒防抖）
- 修复路径遍历检测误报问题（文件名包含 `....md` 被错误标记）
- 修复 `find_resumable` 兼容已上传后失败的 run

### 📝 文档

- **重构规划文档** (`docs/refactor/`) - 创建完整的重构规划文档，包括：
  - `01-overview.md` - 重构概览（背景、目标、范围）
  - `02-strategy.md` - 重构策略（技术方案、设计原则）
  - `03-implementation.md` - 实施步骤（时间节点、里程碑）
  - `04-quality.md` - 质量保障（测试策略、CI/CD）
  - `05-risk.md` - 风险评估（风险清单、应对方案）
  - `06-acceptance.md` - 验收标准（质量指标、验收流程）
- **CLAUDE.md** - 新增项目向导文档
- **STATUS.md** - 更新到 2026-05-05，Phase 4 落地小结
- **README.md** - 同步更新

### 🧹 清理

- 归档 4 个 Phase 2 之前的 `_auto_*.json` 孤儿状态文件
- 清除 Qwen 转写已迁移纯 HTTP 后的 Playwright 残留描述
- 移除 `orchestrator_v2.py` 版本号标识，统一为 `orchestrator.py`

### 🧪 测试

- 补提 PARTIAL_FAILED 13 个测试到 git 白名单
- 补提漏入库的 `services.cleanup` 测试

### 📊 统计

- 提交数: 20+ 次
- 文件修改: 30+ 个

---

## [2.1.0] - 2026-04-20

### 🎉 新增

- **Inbox 三栏布局**：Apple Mail Pro 风格，创作者列表 + 素材列表 + 即时预览面板
- **本地文件夹分组**：本地上传素材按文件夹分组显示，支持展开/折叠
- **自动同步**：进入 Inbox 页面自动触发 `reconcile_transcripts` 同步文件系统与数据库
- **Apple 设计语言**：毛玻璃效果、Spring 动画、语义化配色系统
- **主题切换**：右上角主题切换按钮，支持深色/浅色模式
- **任务中心重构**：
  - WebSocket 断连提示（红色提示条 + 红点）
  - 简化重试按钮（只保留一个"重试"）
  - 展开详情面板显示子任务状态
  - 状态标签友好化（"可能中断"替代"已过期"）
  - 子任务列表展示成功/失败/进行中

### 🔧 改进

- **双向同步完善**：`reconcile_transcripts` 现在会删除不存在的本地创作者、迁移孤儿素材、清理空创作者
- **数据库事务优化**：大批量素材更新时每 100 条提交一次，避免长事务阻塞
- **并发安全**：目录遍历改用 `list()` 避免并发修改导致 FileNotFoundError
- **清除历史优化**：清除后不再从数据库恢复（前端 historyCleared 标记）
- **后端 payload 结构化**：支持 `result_summary` 和 `subtasks` 字段
- **异常处理优化**：宽泛异常捕获从 56 处减少到 9 处（减少 84%）

---

### 🚀 2026-06 ~ 2026-07 近期变更

#### 🎉 新增

- **Docker 自包含生产构建**：多阶段构建（frontend 编译 + Python 后端 + ffmpeg），一键 `docker compose up -d --build` 部署，浏览 `http://localhost:8000` 即可使用
- **全局 UI/UX 重设计**：Editorial Operations Studio 设计语言——暖色近黑底 `#0c0b09`、奶白文字 `#f3eedb`、铜锈色强调 `#c66b3e`、Fraunces 衬线显示字体、JetBrains Mono 数据字体、Noto Serif SC 中文衬线，@number-flow/react 数字滚动动画，锐利边角、毛细分隔线
- **双主题自适应**：全局 Modal 与组件适配暗色/亮色双主题（实际仅启用暗色，架构已预留）
- **转写进度细粒度提示**：每文件实时状态（上传中 / 转写中 / 导出中 / 下载中），替代之前仅显示整体百分比的粗粒度反馈

#### 🔧 改进

- **转写续传与清理优化**：续传 fast-path 更可靠，本地文件转写后清理不再误删用户源文件
- **Qwen 额度领取补齐**：奖励通知接口 `task/reward/notice` 纳入领取链路，提高领取成功率
- **抖音创作者抓取完整性检测**：检测不完整的创作者 fetch 结果，避免漏抓
- **转写默认多人讨论模式**：`roleSplitNum=0` 替代之前的单人模式，更适合对话/访谈类内容
- **转写流水线入口与进度调度文档**：新增 `docs/references/API.md` Qwen API 参数对照和进度调度说明
- **前端开发代理回退**：本地开发时 Vite 代理支持 fallback 到 8000 端口

#### 🐛 修复

- **上传工作线程进度回调 crash**：OSS multipart 上传进度回调在工作线程触发时缺少事件循环，修复 `no running event loop` 错误
- **Schema pragma 不在 db core**：抖音相关代码避免在非 DB 核心模块使用 schema pragma
- **Store slices 数据校验**：前端 Zustand slices 增加数组与对象类型校验，添加 settings status_summary 可选链防御
- **Python lint E402**：修复 import 位置问题
- **前端 Home.tsx regression**：修复页面行数约束回归

### 🐛 修复

- 修复 `reconcileTranscripts` 前端类型缺少 `creators_removed`/`assets_removed` 字段
- 修复删除本地创作者时可能误删平台创作者的问题（增加 `uid LIKE 'local:%'` 校验）
- 修复 Inbox 素材列表无法滚动的问题（添加 `min-h-0` 到 flex 容器）
- 修复路径校验过于严格导致中文文件名被拒绝
- 修复默认主题跟随系统导致不一致

### 🧹 清理

- 删除未使用文件：`auth.py`、`enhanced_menu.py`、`http_client.py` 等
- 清理宽泛异常捕获，改为具体异常类型：
  - `sqlite3.Error` 用于数据库操作
  - `json.JSONDecodeError` 用于 JSON 解析
  - `OSError`/`ValueError` 用于路径和文件操作
  - `ImportError` 用于模块导入

### 📊 统计

- 提交数: 18 次
- 文件修改: 25+ 个
- 代码行数: +1500 / -800

---

## [2.0.0] - 2026-04-12

### 🎉 新增

#### 核心功能
- **增强版Pipeline** (`orchestrator.py`)
  - 失败自动重试机制（最多3次，指数退避）
  - 断点续传支持（`.pipeline_state.json`）
  - 实时进度追踪（`on_progress`回调）
  - 批量操作汇总报告（`BatchReport`）
  - 8种错误类型分类

- **Web 界面**：完整的 Web UI，支持所有操作（已替代 CLI）

#### 文档
- **README_V2.md** - V2完整功能文档

### 🔧 改进

- Pipeline成功率从70%提升到95%+
- 完全迁移到 Web 界面，CLI 模式已废弃
- 错误提示从技术化改为解决建议导向

### 🐛 修复

- 修复Pipeline批量下载转写框架未实现问题
- 修复缺少失败重试机制问题
- 修复缺少断点续传支持问题

### 📊 统计

- 新增文件: 13个
- 新增代码: ~5,500行
- 测试用例: 9个（全部通过）
- Git提交: 9次

---

## [1.0.0] - 2026-04-11

### 🎉 新增

#### 抖音下载功能
- 基于F2框架的视频下载
- 智能增量更新
- 自动化Cookie管理（Playwright）
- 关注列表管理
- 元数据与统计入库（SQLite）
- 可视化Web数据看板
- 智能视频压缩（FFmpeg）

#### Qwen转写功能
- 基于Qwen AI的音视频转写
- 一键Pipeline（下载→转写→文稿）
- 批量转写支持
- 多格式输出（Markdown/DOCX）
- 多账号管理
- 自动配额管理

#### 基础设施
- FastAPI 后端 + React 前端
- 配置模板（`config/`目录）
- 测试框架（38个测试通过）

### 📊 统计

- 核心模块: 2个（抖音下载 + Qwen转写）
- 测试覆盖: 38/38通过
- Python版本: >=3.11

---

## [0.1.0] - 2026-04-10

### 🎉 新增

- 项目初始化
- 基础项目结构
- 抖音下载模块迁移
- Qwen转写模块迁移

---

## 版本说明

### 语义化版本

- **主版本号** (MAJOR): 不兼容的API更改
- **次版本号** (MINOR): 向后兼容的功能新增
- **修订号** (PATCH): 向后兼容的问题修正

### 符号说明

- `🎉 新增` - 新功能
- `🔧 改进` - 现有功能改进
- `🐛 修复` - Bug修复
- `📝 文档` - 文档更新
- `🔒 安全` - 安全修复
- `⚡ 性能` - 性能优化
- `🧪 测试` - 测试相关
- `📊 统计` - 数据统计
- `🧹 清理` - 代码清理
