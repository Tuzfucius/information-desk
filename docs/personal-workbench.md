# 个人智能体原生情报工作台（Personal Intelligence Workbench）

> 本文档面向日常使用者与接入 MCP 的 AI 智能体，说明如何在 `information-desk` 中配置全球与中文高信噪比信源、媒体转写流水线、开源许可证边界以及渐进式披露（Progressive Disclosure）MCP 工作流。

## 1. 定位与核心原则

`information-desk` 的个人情报工作台定位为 **“精而深”的个人、智能体原生（Agent-Native）情报工作台**：

- **全球 + 中文高信噪比覆盖**：在原有 `arXiv`、`Hugging Face`（Papers / Models）、`GitHub` 一手科研/工程源基础上，新增 `RSS / Atom / Podcast RSS`（含 AI Lab 博客、Substack、全球与中文播客）、`YouTube` 频道订阅与字幕提取、`Bilibili` UP 主/收藏夹与 L1 官方/AI 字幕，以及严格进程隔离的小红书（Xiaohongshu）社区现场信号归一化能力。
- **一手事实与观点分层**：按信源可靠性分为三级：
  - **Tier 1（一手事实）**：论文（`arxiv`、`hf_paper`、`openreview`）、模型/代码仓库（`hf_model`、`github_repo`）、官方博客（`official_blog`）。
  - **Tier 2（深度解析）**：`YouTube` 视频（`youtube_video`）、`Bilibili` 视频（`bilibili_video`）、播客单集（`podcast_episode`）、深度 RSS/专栏（`rss_entry`）。
  - **Tier 3（现场信号）**：小红书笔记（`xhs_note` / `xhs_sidecar`）、社区讨论（`reddit`、`community`）、聚合快讯（`aihot`）。
- **低 Token 渐进式披露**：长音视频转写稿与 OCR 文本存入本地 SQLite `source_artifacts` 表（附 FTS5 + `trigram` 中文检索），不直接塞进 Agent 上下文。Agent 先读低开销雷达概览，再按需展开故事档案、章节大纲与带可点击时间戳的精准引用片段。
- **100% 宽松许可核心栈**：主仓库采用 [MIT 许可证](../LICENSE)，核心依赖与可选内联组件均限定在 `MIT / Apache-2.0 / BSD / Unlicense` 宽松许可范围内；涉及 GPL/AGPL 的生态工具一律通过独立进程/容器隔离。

## 2. 快速初始化与配置

### 2.1 初始化工作台配置文件

确保已运行 `info-desk init` 初始化本地数据目录与数据库（默认位于 `~/.information-desk`，可通过 `INFO_DESK_HOME` 覆盖），然后执行：

```bash
info-desk workbench init
```

该命令会在 `INFO_DESK_HOME` 下生成两份可编辑的本地配置（不会覆盖已有文件）：

1. `profile.md`：通过 Markdown 列表维护个人兴趣与降噪规则（同时支持中英文标题别名）：
   - `## Focus`（别名：`重点关注`、`研究方向`）：核心研究/工程主题。命中标题 `+2.0`，命中摘要/备注 `+1.0`（上限 `6.0`）。
   - `## Boost`（别名：`信号增强`、`加分`）：强证据关键词（如 `open weights`、`official code`、`ablation study`、`hardware evaluation`），每项 `+1.0`。
   - `## Mute`（别名：`屏蔽`、`过滤`、`降噪`）：低质量/营销噪声词（如 `giveaway`、`sponsored post`），每项 `-2.5`（下限 `-7.5`）。
2. `subscriptions.toml`：按五类通道维护 Tier 1/2/3 精选订阅源（默认模板中的条目均置为 `enabled = false`，取消注释或改为 `true` 后生效）：
   - `[[rss]]`：AI Lab 官方博客、Substack、技术周刊（`url`）。
   - `[[podcast]]`：全球播客 RSS 或自托管 RSSHub 转换的小宇宙等中文播客订阅（`url`，`auto_transcribe = true`）。
   - `[[youtube]]`：YouTube 频道（`channel_id`，形如 `UC...`）。
   - `[[bilibili]]`：Bilibili 收藏夹（`media_id`）或 UP 主空间（`mid`），支持 `min_fav_ratio` 收藏率预过滤（例如 `0.05` 表示收藏/播放 ≥ 5%）。
   - `[[xhs_sidecar]]`：本地进程隔离的小红书侧车 HTTP 接口（`endpoint`，例如 `http://127.0.0.1:8765`）。

> [!NOTE]
> `RssFeedAdapter` 抓取与检查订阅源及文章时仅允许 `https://` 协议且拒绝包含账号密码凭证的 URL；仅 `[[xhs_sidecar]]` 等本地回环侧车接口可使用 `http://127.0.0.1:<port>`。

### 2.2 `config.toml` 与环境变量

参考仓库根目录的 [config.example.toml](../config.example.toml)，在 `~/.information-desk/config.toml` 中按需启用 `[workbench]` 配置块：

```toml
[workbench]
enabled = true
briefing_export_dir = "~/Obsidian/InformationDesk"
# 可选值: subtitle_only | local_faster_whisper | local_funasr | openai_compatible
asr_backend = "subtitle_only"
# 仅在 asr_backend = "openai_compatible" 时需要
asr_endpoint = "https://api.openai.com/v1"
```

密钥与认证信息**必须通过进程环境变量注入**，严禁写入 `config.toml` 或提交到仓库：

| 环境变量 | 用途 | 安全说明 |
| --- | --- | --- |
| `BILIBILI_SESSDATA` | Bilibili `BilibiliAdapter` 拉取 `/x/player/v2` L1 官方/AI 字幕及收藏夹/空间列表时使用的 Cookie | 仅发送至 `api.bilibili.com` 受控认证请求；绝不发送给 `aisubtitle.hdslb.com` 字幕 CDN 或 `/x/web-interface/view`，且不写入日志 |
| `INFO_DESK_ASR_API_KEY` | `OpenAICompatibleAsrBackend` 调用 `/v1/audio/transcriptions` 时的 Bearer Key | 仅通过请求头发送，不写入数据库或错误信息 |
| `GITHUB_TOKEN` / `HF_TOKEN` | 原有 GitHub / Hugging Face 公开源速率提升 | 公开源无令牌亦可工作 |

## 3. 媒体转写与信源归一化策略

工作台通过 `src/info_desk/workbench/transcription.py` 中的可插拔后端完成“零算力字幕优先 → 按需音频转写 → 多图 OCR 归一化”的流水线，所有转写/OCR 产物统一标记为 `untrusted_external` 不可信外部数据。

### 3.1 YouTube（`YouTubeAdapter`）

- **发现**：轮询官方频道 Atom Feed（`https://www.youtube.com/feeds/videos.xml?channel_id=<UC...>`），仅接受 `www.youtube.com` / `youtube.com` / `youtu.be` HTTPS 链接或 11 位视频 ID。
- **L1 零算力快速路径（默认）**：`inspect` 解析视频页 `ytInitialPlayerResponse` 中的 `captionTracks`，按“人工中文 > 人工英文 > 自动中文 > 自动英文 > 其他人工 > 其他自动”优先级下载 TimedText（支持 `json3` 与经典/srv3 XML），经 `SubtitlePassThroughBackend` 直接生成带时间戳的 `source_artifacts` 转写稿与章节大纲（`transcript_status = "fetched_subtitle"`）。
- **L2 按需回退**：无可用字幕轨时标记 `transcript_status = "needs_asr"`，可按需启用可选依赖 `yt-dlp`（Unlicense）+ `faster-whisper`（MIT）执行仅音频下载与本地转写（`LocalAsrBackend(engine="faster_whisper")`），或回退到 `OpenAICompatibleAsrBackend`。

### 3.2 Bilibili（`BilibiliAdapter`）

- **发现与精准预过滤**：支持按收藏夹（`media_id`）调用 `/x/v3/fav/resource/list` 或按 UP 主空间（`mid`）调用 `/x/space/wbi/arc/search`；归一化时自动计算收藏率 `fav_ratio = favorite / max(view, 1)`，配合 `subscriptions.toml` 中的 `min_fav_ratio`（评分逻辑中 `fav_ratio >= 0.05` 额外加分 `+0.6`），先筛掉低信息密度视频再触发转写。
- **L1 官方/AI 字幕 API**：当配置 `BILIBILI_SESSDATA` 时，调用 `/x/player/v2` 获取字幕轨（优先级：`zh-cn` > `zh-hans` > `zh-hant` > `zh-tw` > `zh-hk` > `ai-zh` > `en-us` > `en` > `ai-en`），并仅允许从 `https://aisubtitle.hdslb.com` 拉取字幕 JSON（不携带 Cookie），经 `SubtitlePassThroughBackend` 入库。
- **L2 音频转写回退**：无字幕或未配置 `BILIBILI_SESSDATA` 时保持 `transcript_status = "needs_asr"`；需深度解析时走 `LocalAsrBackend` 的 `yt-dlp`（仅音频 `bestaudio/best`）+ `FunASR` / `SenseVoice`（`engine="funasr"`，默认模型 `iic/SenseVoiceSmall`）或 `faster-whisper`（`engine="faster_whisper"`）。
- **风控与限流**：适配器声明最小请求间隔 `2.0s`，并对 HTTP `412` 及 B 站风控码（`-412`、`-352`、`-101`、`-403`）明确分类为 `UPSTREAM_FORBIDDEN`，对 `-509`/`-429` 分类为 `RATE_LIMITED`。

### 3.3 播客（`RssFeedAdapter`：全球 RSS & 小宇宙/RSSHub）

- **发现**：原生解析 RSS 2.0 与 Atom 1.0，自动识别 `<enclosure>` 或 Atom `rel="enclosure"` 中的音频附件（支持 `audio/*` MIME 及 `.mp3` / `.m4a` / `.wav` / `.ogg` / `.aac` / `.opus` / `.flac`），归一化为 `source_type = "podcast_episode"` 并记录 `audio_url`、`audio_type`、`duration_sec` 与 `transcript_status = "needs_asr"`。
- **中文播客接入**：小宇宙等未提供原生 RSS 的平台可通过独立部署的 **RSSHub Docker 容器** 转为标准 RSS 供订阅。
- **异步转写**：通过 `MediaEnrichmentWorker` 按时间预算（`time_budget_sec`）与单条超时（`per_item_timeout_sec`）批处理 `enrichment_jobs` 队列，调用本地 `LocalAsrBackend` 或云端 `OpenAICompatibleAsrBackend` 生成章节大纲。

### 3.4 小红书（Xiaohongshu：严格进程隔离）

小红书被定位为 **Tier 3 现场信号**，严禁将高风控爬取脚本或 GPL/AGPL 爬虫代码混入 `information-desk` 主进程：

- **推荐方式**：在独立进程/容器中运行可选的 Apache-2.0 许可 `xiaohongshu-mcp` 侧车服务，在 `subscriptions.toml` 中通过 `[[xhs_sidecar]]` 指向本地回环地址（如 `http://127.0.0.1:8765`）。
- **多图 OCR 与热评归一化**：使用 `XiaohongshuNoteNormalizer` 结合可选依赖 `rapidocr-onnxruntime`（`RapidOCR`，Apache-2.0）将笔记正文、多图 OCR 文本与前若干条高赞评论合并为结构化 Markdown，并在头部写入 `<!-- trust: untrusted_external -->` 提示词注入防护标记。未安装 `rapidocr-onnxruntime` 时默认优雅降级（`skip_ocr_if_missing=True`）并记录 warning，不阻塞正文入库。
- **风险提示**：切勿使用高频无节制爬取、逆向签名或共享主力账号 Cookie 的方案；切勿将 GPL/AGPL 爬虫仓库的代码直接复制到本项目 `src/` 目录中。

## 4. 开源许可证合规矩阵（License Hygiene）

| 组件 / 项目 | 许可协议 | 集成方式 | 合规说明 |
| --- | --- | --- | --- |
| `information-desk` 本项目 | MIT | 主仓库 | 见根目录 [LICENSE](../LICENSE) |
| `httpx` / `pydantic` / `mcp` / `portalocker` | BSD / MIT | 核心运行时依赖 | 宽松许可，可直接随主包分发 |
| `yt-dlp` | Unlicense | 可选延迟导入（L2 音频提取） | 仅在用户显式安装并使用 `LocalAsrBackend` 时导入 |
| `faster-whisper` / `FunASR` (`SenseVoice`) | MIT | 可选延迟导入（L2 本地 ASR） | 按需安装，不增加核心包体积 |
| `rapidocr-onnxruntime` (`RapidOCR`) | Apache-2.0 | 可选延迟导入（小红书多图 OCR） | 按需安装，未安装时自动跳过 OCR |
| `xiaohongshu-mcp` | Apache-2.0 | 独立进程侧车（HTTP） | 建议独立运行，通过 `[[xhs_sidecar]]` 隔离调用 |
| **RSSHub** | GPL-3.0 / AGPL 生态约束 | **严格进程/容器隔离**（Docker） | 仅通过标准 HTTP/RSS 协议读取输出，禁止拷贝源码或库内链接 |
| **TrendRadar** 等热榜哨兵 | GPL / AGPL 等传染性许可 | **严格进程/容器隔离**（外部哨兵） | 仅作为独立外部服务参考或消费其公开输出，禁止混入主代码库 |

## 5. 常用 CLI 命令

```bash
# 初始化 profile.md 与 subscriptions.toml（不覆盖现有文件）
info-desk workbench init

# 生成低 Token 雷达候选列表
info-desk workbench radar --days 3 --limit 10

# 查看单个故事的多视角档案（按条目 ID 或聚类 key 二选一）
info-desk workbench dossier --item-id 42
info-desk workbench dossier --cluster-id story_a1b2c3d4e5f6

# 渐进式披露：先看长视频/播客大纲，再按关键词或时间窗拉取片段
info-desk workbench outline 17
info-desk workbench chunks 17 --query "ablation" --start-sec 600 --end-sec 1800

# 批量处理本地媒体转写 / 字幕入库队列
info-desk workbench enrich --limit 10
```

## 6. Agent-Native 渐进式披露 MCP 工作流

在 `standard` profile 且 `[workbench].enabled = true` 时，MCP 服务端注册以下 6 个工作台工具（`read-only` profile 仍严格保持仅 3 个本地只读核心工具：`search_items`、`list_events`、`get_sync_status`）。

推荐 AI 智能体严格遵循以下四步调用顺序，以最小 Token 成本完成高精度情报研判：

### 第 1 步：`workbench_get_radar_candidates`（低开销雷达概览）

先拉取按 `profile.md`（Focus / Boost / Mute）、信源 Tier 权重、证据质量（代码/论文/字幕/收藏率）、跨源共鸣及历史反馈计算得分的候选列表与故事聚类（`clusters` / `top_items`）。

- 不要一上来调用全文搜索或拉取全部转写文本。
- 根据 `signal_score`、`tier_mask` 与 `reasons` 挑选值得深挖的 3–5 个故事。

### 第 2 步：`workbench_get_story_dossier`（多视角故事档案）

对选定故事调用 `workbench_get_story_dossier`，获取结构化的 `StoryDossier`：

- `first_party_facts`（Tier 1 一手论文/仓库/官方公告事实）
- `deep_analysis`（Tier 2 视频/播客/深度博客分析）
- `field_signals`（Tier 3 社区反馈与现场讨论）
- `cross_source_links`（跨源实体关联，如共同引用的 `arxiv:` ID 或 `github:` 仓库）
- `artifact_outlines`（已入库的媒体大纲摘要）与 `delta_notes`（是否缺少一手证据、是否已有代码可复现）
- `suggested_action`：`Learn` / `Test` / `Watch` / `Skip`

### 第 3 步：`workbench_get_artifact_outline` → `workbench_query_artifact_chunks`（精准引证，防上下文爆炸）

当需要核实某个视频或播客中的具体论断、超参数或实验细节时：

1. 先调用 `workbench_get_artifact_outline(source_id=...)` 读取章节时间段、发言人、字数与高频关键词。
2. 再调用 `workbench_query_artifact_chunks(source_id=..., query=..., start_sec=..., end_sec=..., limit=5)` 仅取回最相关的有限片段。
3. 片段自带可点击的 `deep_link`（YouTube / Bilibili 自动附加 `?t=<秒数>`，其他链接附加 `#t=<秒数>`），写入简报时务必保留原始时间戳链接供人工回查。

### 第 4 步：`workbench_save_briefing` 与 `workbench_record_feedback`（闭环沉淀）

研判完成后：

1. 调用 `workbench_save_briefing` 将日报/周报/专题简报（`daily` / `weekly` / `topic`）写入 SQLite `briefings` 表，附带每条项目的行动决策（`Learn` / `Test` / `Watch` / `Skip`）。当启用 `export_obsidian=true` 时，通过 `export_briefing_markdown` 安全导出带 YAML Frontmatter 的 Markdown 文件至 `briefing_export_dir`（或默认 `INFO_DESK_HOME/briefings`），内置路径穿越防护。
2. 调用 `workbench_record_feedback` 记录显式反馈信号（`boost` / `mute` / `learn` / `test` / `watch` / `skip`），用于后续雷达排名的确定性调权（`boost` `+2.0`、`test` `+1.5`、`learn` `+1.2`、`watch` `+0.6`、`skip` `-1.5`、`mute` `-3.0`，单条累计限幅 `[-5.0, +5.0]`）。

> [!IMPORTANT]
> 简报撰写与行动判定规范（证据来源、推断边界及 `Learn / Test / Watch / Skip` 定义）请参阅[一手信源和研究判断规范](research-intelligence.md)。
