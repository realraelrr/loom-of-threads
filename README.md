# Loom of Threads · 线程的织机

把信息流里的碎片，织成可追溯、可检索、可供 AI 整理与消费的知识。

Loom of Threads 是可审计的本地 AI 知识库引擎。Agent 负责知识判断，程序负责来源转换、校验、媒体、持久化与发布。个人账号、分类、正文与媒体保留在独立知识库中。

## 当前能力

- 来源无关的 JSON 真源、分类、标签与综述；合成非 X 来源已通过端到端测试。
- X 普通推文、Note Tweet、图片、视频、文章和引用转换；保留来源关系与删除线等格式。
- 按稳定作者 ID 和回复边恢复连续推文，不把其他读者评论混入作者线程。
- 官方 Chrome DevTools CLI 后端，有界滚动和特定“更多回复”按钮展开；逐观察保存证据，可校验后恢复。
- 旧六文件 X 归档一次性迁移，原始文件不删除；显式保留历史采集缺口。
- 媒体哈希验证、下载主机白名单、固定阅读目录与校验后增量更新。
- SQLite 入口、来源和成员关系，支持日常检索、历史查询及 Markdown 阅读。

原文入库即可查询。标签、自动摘要、离线媒体和 Markdown 可以随后补齐。日常扫描只追踪近期动作与未完成的近期详情。历史扫描单独启动。`observed` 只说明本次可见的内容，`partial` 保留预算或提取缺口。

Python 包名为 `loom-of-threads`，主命令为 `loom`；已有 `knowledge-archive` 命令暂保留为同一入口，旧脚本可继续使用。

## 安装与离线演示

运行环境：macOS/Linux，Python 3.11+。Python 核心无第三方运行时依赖；浏览器采集另需 Node.js 与官方 `chrome-devtools-mcp`（已验证 1.12.0）。Windows 的单机文件锁与发布链接暂未支持。

```sh
uv venv --python 3.13
uv pip install .
cp -R examples/demo /tmp/knowledge-archive-demo
.venv/bin/loom --root /tmp/knowledge-archive-demo check
.venv/bin/loom --root /tmp/knowledge-archive-demo build
```

演示内容全部为合成样本，无需浏览器、账号或网络。阅读 `/tmp/knowledge-archive-demo/view/README.md`。

## 知识库操作

```sh
loom --root /path/to/archive check
loom --root /path/to/archive pending
loom --root /path/to/archive add '手写笔记' --title '标题'
loom --root /path/to/archive add --url 'https://example.com/reference'
loom --root /path/to/archive search '关键词' --collection manual
loom --root /path/to/archive edit ENTRY_ID --body '本地整理' --note '我的备注'
loom --root /path/to/archive hide ENTRY_ID
loom --root /path/to/archive search --id ENTRY_ID --all
loom --root /path/to/archive restore ENTRY_ID
loom --root /path/to/archive edit ENTRY_ID --pin
loom --root /path/to/archive label ENTRY_ID --l2 1.1 --ttl tactical --status active
loom --root /path/to/archive synthesis 1.1 /path/to/bullets.json
loom --root /path/to/archive audit --due-only
loom --root /path/to/archive fetch --auto
loom --root /path/to/archive build
```

`raw/archive.json` 保存可编辑数据。`search` 默认使用 `daily_entries`，`--all` 包含历史和隐藏内容。`--id` 返回完整正文。来源检索默认使用 `daily_records`，需要全部原文时查 `records`。保留 `entries` 和 `members`，`related` 另记上下文和直接引用关系。手动保存同一 X 链接按来源 ID 去重。`edit` 修改 X 入口的本地版本，来源原文保持独立。

短期信息从发表或最后一次有依据的复核起满 31 天退出日常查询。实务类满 91 天提示复核，满 105 天退出。长期信息不按年龄淘汰，休闲、过期、重复默认归入历史。`hide` 可用 `restore` 撤销。已到龄内容用 `edit ENTRY_ID --pin` 固定保留，用 `--no-pin` 恢复按规则显示。手工隐藏优先。时效只改变可见性。

命令提交后刷新单个 SQLite 文件。持久索引尚未追上时，`loom search` 读取已提交快照，不占写锁。`build` 先发布索引，随后按文件更新阅读页和清单，Markdown 中断可以重新构建。未验证的媒体显示占位。`archive.toml` 顶层的可选整数 `auto_media_bytes` 限制 `fetch --auto`，按已保留文件计算，先图片后视频。显式 `fetch --asset ASSET_ID` 可按需取回，仍受单文件上限和主机限制。备份 `raw/`、`media/`、`archive.toml` 和恢复断点。

当前使用单机写锁，并检查源文件变化以避免覆盖人工编辑；不要让多台机器同时修改同一云盘目录。

### 整理回执与证据核验

一轮涉及多个标签和综述时，使用 `loom curate edits.json > receipt.json`，将回执保存在本轮工作目录。请求中的 `labels` 按入口 ID 提供要更新的字段，`synthesis` 按分类 ID 提供完整的替换数组。可用 `reason` 记录本轮依据。引擎在一次写锁内校验最终引用并提交，回执包含每项的修改前后值。单项操作可继续使用 `label` 和 `synthesis`。

```json
{"reason":"复核原文后更新归类","labels":{"100":{"l2":"1.2"}},"synthesis":{"1.1":[],"1.2":["更新的判断 [#100]"]}}
```

`check` 返回结构和媒体待办，同一阶段可直接使用其中的 `pending`。`audit --due-only` 只列到期复核项，原有 `audit` 仍返回完整待办。备份验收或排查历史证据时运行 `loom verify-evidence`，核验已存的 X 单帖采集包及当前记录对它们的引用。发现异常会输出路径、指纹及引用记录，退出码为 2。

## X 账户同步

在实例的 `archive.toml` 中设置：

```toml
[sources.x]
profile = "your_handle"
collections = ["likes", "reposts"]
```

连接浏览器后执行：

```sh
loom --root /path/to/archive sync-x --max-entries 20 --max-seconds 900
# 同一运行被中断时，使用报告中的 run_id：
loom --root /path/to/archive sync-x --resume RUN_ID
# 需要补全历史时单独执行，续接此模式也带上 --history
loom --root /path/to/archive sync-x --history --max-entries 20 --max-seconds 900
```

扫描核对当前登录账号，依据显式点赞/转发状态收录；普通自发帖、推荐广告和其他人的回复不会因此成为收藏。扫描证据保存于 `raw/evidence/discovery/`，权威扫描进度在 `raw/sync-state.json`，运行明细与可恢复抓取在 `.archive/sync/`。缺口基线与每条尝试次数跨运行保留，防止部分扫描推进水位后漏抓，也防止一个失败条目阻塞所有历史记录。

`sync-x` 默认只扫描近期。按来源检查 `recent_observed`、`new_count` 及 `saved`。新增关系可能对应同一原帖。缺口页上的明确动作可入库，整页缺口仍保留。`remaining_recent` 含暂停项，`remaining_ready` 为可继续的近期工作，`remaining_history` 列出历史候选数。退出码 2 表示局部未完成。`needs_curation` 列出全库缺标签项，宿主可按需处理。每日运行不会扩展历史深度。

临时失败在下一次正常扫描续接。连续三次未完成、账号或解析错误、已确认的不可访问页会留下暂停原因。修复后可显式补采具体入口并重新导入。中断时用对应模式的 `--resume RUN_ID` 续接。日常模式扣除原时段已用时间及已尝试的条数，优先完成进行中的详情。保留单帖断点和累计滚动上限。

真实验收覆盖点赞列表与账户匹配、独立转帖列表和转发事件到原帖的解析。转发事件 ID 与原帖 ID 分开保存，同一内容因点赞和转发收录时共享一个入口。Note Tweet 的 `inline_media` 非空布局仍缺真实协议样本，保留明确缺口；X Articles 图文位置已支持。

## X 单帖与线程采集

```sh
chrome-devtools start --autoConnect --no-usage-statistics --no-performance-crux
python -m knowledge_archive.adapters.x.capture POST_ID \
  --output /path/to/private/capture --max-pages 12 --max-scrolls 6
# 中断或预算耗尽后恢复同一目录：
python -m knowledge_archive.adapters.x.capture POST_ID \
  --output /path/to/private/capture --resume
loom --root /path/to/archive ingest-x /path/to/private/capture
```

可用 `--devtools-command node /path/to/chrome-devtools.js` 指定已安装的官方 CLI。探针不自动重启共享 daemon，只关闭自己新开的标签页。它不点赞、转发、关注，不读取或导出 Cookie。

采集范围是作者线程、必要父上下文及它们的直接引用（含文章内嵌推文）。更深的引用保留链接，不递归追踪整张引用网络；报告中的 `reference_depth: 1` 与 `excluded_reference_edges` 明确这个边界。直接引用正文缺失仍标记 partial。

每次观察原文直接落盘，Agent 只接收报告；不需要逐字转写 JSON。检查 `status`、`pending_page_ids`、`extraction_issues`、各访问的 `stop_reason`。只对明确的展开回复按钮进行点击，不点击泛化“更多”菜单。到达累计滚动上限需人工检查，不能无界重试。

## 迁移旧 X 库

先备份并停止旧写入任务。为实例创建 archive.toml（参考 examples/demo，X 媒体通常配置 pbs.twimg.com 与 video.twimg.com）。

```sh
loom --root /path/to/old-archive migrate-x
loom --root /path/to/old-archive check
loom --root /path/to/old-archive build
```

迁移不覆盖已有新格式库。旧 JSON 保留作证据；确认新视图后，可将它们移到 raw/evidence/legacy，并更新实例维护契约。旧 tweets 表查询应改为 entries/records；文章文件名改用稳定记录身份。开发期可用本地包路径绑定实例，发布后固定版本。云盘可能给 `.pth` 标记隐藏属性，因此建议普通包安装而非 editable 安装。

## 测试与 Skill

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
node --test tests/*.cjs
```

[维护 Skill](skills/knowledge-archive/SKILL.md) 不含机器路径和账号，可安装到 Agent 的技能目录。[架构与数据边界](docs/architecture.md) 说明真源、证据和发布之间的关系。

## 在新会话中检索

安装 `skills/knowledge-search` 为独立只读检索 Skill；`skills/knowledge-archive` 负责写入和维护。这些 Skill 从本机 `~/.config/loom-of-threads/config.json` 的 `default_archive` 读取默认库路径，例如 `{"default_archive":"/path/to/private/archive"}`。配置不应提交到公共仓库。之后可直接说“从本地知识库查找 XXX”；无法自动选择时显式使用 `$knowledge-search`。检索脚本用 SQLite 只读连接，支持中文子串与多个关键词，不依赖浏览器。


## 审核后清理

[清理 Skill](skills/knowledge-cleanup/SKILL.md) 负责提出过时、重复或低质量条目的清单；用户确认具体条目、理由与关联修改后才执行删除。维护、检索和清理三个 Skill 均在本仓库版本控制，不含个人数据。可将技能目录链接或安装到宿主的 skills 目录。

```sh
loom cleanup-preview /path/to/request.json --output /path/to/plan.json
# 用户审核具体条目及关联修改并确认后，执行同一请求：
loom cleanup-apply /path/to/request.json
loom check
loom build
```

请求至少包含 `{"entries":[{"entry_id":"ENTRY_ID","reason":"理由"}]}`；如有综述或 note 引用，需显式提供替换文字，详见清理 Skill。预览列出影响和未修复引用。执行不需要 Token，也不绑定全库哈希；由 Agent 确认目标与文字修订仍符合用户授权，引擎按当前依赖保护共享内容。

此操作移除当前真源中的入口和不再被其他记录依赖的关联内容，保留共享来源。它保留不可变证据、媒体物理文件、`.archive/cleanup/` 操作前快照，不是磁盘彻底擦除，也不会操作 X 的点赞或转发。`deleted_entries` 保存来源身份与理由，阻止同步或手动导入自动重建已删入口；其他入口仍可引用该来源。该字段随 `raw/archive.json` 备份。尚无撤销删除命令，不要通过手改删除记录绕过决策；恢复需单独明确范围。


升级旧布局时，先确认根目录 `view` 是指向 `.archive/builds/` 的旧生成链接，再移除该链接并运行 build，生成普通目录。验证新视图后可删除旧 `.archive/builds/` 和已确认的 `view N` 副本；不要删除 raw 或 media。旧根目录 topics/articles/archive.db 别名不再需要，读取固定 view 下的对应路径即可。本引擎不再创建任何阅读视图符号链接；这不构成对网盘同步无冲突的保证。
