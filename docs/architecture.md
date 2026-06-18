# VellumVault 技术方案

> 全部本地运行，零云端 AI 依赖。将任意来源的内容统一转换为 Markdown 并归档。

## 一、系统概览

VellumVault 是一个本地部署的内容归档系统，支持将视频、文章、文档文件（PDF/DOCX）统一转换为结构化 Markdown，由本地 LLM 生成摘要，存入统一归档目录。

**核心能力**：视频下载转写 · 网页文章提取 · PDF 视觉识别 · DOCX 解析 · LLM 总结 · 统一归档

## 二、输入渠道

| 渠道 | 入口 | 说明 |
|---|---|---|
| Web UI | `localhost:7860` / `your-subdomain.example.com` | 提交 URL 或上传文件，查看任务状态和归档 |
| 飞书机器人 | 群聊/私聊发链接 | 守护进程轮询消息，提取 URL 入队，处理完飞书回调通知 |
| CLI | `vellumvault add <url>` | 命令行提交，支持 `--download-only` / `--no-summary` |
| HTTP API | `POST /api/submit_url` | JSON API，本地免认证，可供其他服务调用 |
| 文件上传 | Web UI 拖拽/选择 | `POST /api/submit_file`，支持 PDF/DOCX/音视频 |

## 三、任务队列

- **SQLite** 数据库 `~/VideoArchive/db/archive.db`
- 表结构：`tasks`（url, platform, status, options, error_message, feishu_chat_id）、`videos`、`transcripts`、`summaries`
- 状态流转：`pending → downloading → transcribing → summarizing → archiving → done`
- 微信视频号有特殊状态 `awaiting_manual`（自动获取失败时挂起等待手动处理）
- 守护进程启动时自动重置卡在中间态的任务

## 四、Pipeline 路由

`PipelineRunner.process_task()` 根据 `task.platform` 分流：

| platform 值 | 路由目标 | 说明 |
|---|---|---|
| `youtube` `bilibili` `douyin` `tiktok` `wechat` `local` 等 | 视频 Pipeline | yt-dlp 下载 → 转写 → 总结 |
| `article` `twitter` | ConvertHandler | 网页/推文提取 → Markdown → 总结 |
| `document` | ConvertHandler | PDF/DOCX → Markdown → 总结 |

**智能降级**：X/Twitter 链接先尝试视频下载，若无视频内容自动降级为文章流程。

## 五、视频/音频 Pipeline

```
URL → yt-dlp 下载(视频+字幕) → 转写 → LLM 总结 → 归档
```

### 5.1 下载
- **yt-dlp**：YouTube / B站 / 抖音 / TikTok / 视频号等
- **微信视频号**专属下载器（`wechat_downloader.py`），自动获取失败可挂起等待手动处理
- 默认格式：`bestvideo[height<=1080]+bestaudio/best`

### 5.2 转写
- **优先使用平台字幕**（`prefer_platform_subs: true`），无字幕时走 faster-whisper
- **faster-whisper**：模型 `large-v3-turbo`，本地 GPU 推理
- 已有转写结果时自动跳过（断点续传）

### 5.3 总结
- **qwen3-14b** via LM Studio
- 长文本走 **map-reduce**：分块（2500 字）→ 每块提取要点 → 合并总结
- 结构化输出：核心观点 + 关键要点 + 标签
- **LM Studio 预热**：提交任务时异步触发模型加载，减少等待

## 六、文章/网页 Pipeline

```
URL → 平台识别 → 专属提取器 → Markdown → 后处理 → LLM 总结 → 归档
```

### 6.1 平台识别与专属提取器

`convert/convert.py` 根据 URL 域名分发：

| 模块 | 平台 | 特殊处理 |
|---|---|---|
| `wechat.py` | 微信公众号 | 处理反爬、JS 渲染 |
| `zhihu.py` | 知乎 | 专栏/回答/问题 |
| `xiaohongshu.py` | 小红书 | 图文 OCR + 视频转写（`[[VV-OCR-IMAGES]]` / `[[VV-VIDEO-TRANSCRIBE:...]]` 标记） |
| `x.py` | X/Twitter | 推文内容 + 引用链接 |
| `web.py` | 通用网页 | trafilatura + readability 回退 |

### 6.2 标记解析机制

小红书等平台的提取器在 Markdown 中插入 `[[VV-...]]` 标记，`ConvertHandler._resolve_markers()` 在总结之前解析：
- `[[VV-VIDEO-TRANSCRIBE:audio.mp3]]` → faster-whisper 转写 + LLM 总结
- `[[VV-OCR-IMAGES]]` → Vision LLM 逐图 OCR，自动去重滚动重叠内容

### 6.3 Markdown 后处理（10 步清洗流水线）

```
NFKC 正规化 → normalize_part_headings（PARTx→H1）→ demote_kv_headings
→ collapse_dot_ratings → fix_table_columns → auto_strip_inline_repeats
→ strip_repeated_watermarks → collapse_repeated_runs → normalize_bold
→ unescape_cjk_punct → drop_empty_bullets
```

## 七、文档 Pipeline（PDF / DOCX）

### 7.1 PDF 处理

**体裁检测** `_detect_pdf_genre()`：根据页面宽高比、文字密度、图片覆盖率分为三类：

| 体裁 | 判断依据 | 处理方式 |
|---|---|---|
| `ppt` | 宽高比偏横/偏正方 | 全页 → Vision LLM（PPT 专用 prompt） |
| `scan` | 图片覆盖率高、文字极少 | 全页 → Vision LLM |
| `doc` | 正常纵向、文字密集 | **混合模式**：稀疏页→Vision LLM，密集页→pymupdf4llm |

**Vision LLM 配置**：
- 模型：`qwen3-vl-30b-a3b-instruct`（MoE，30B 总参/3B 激活）
- DPI：200
- PPT prompt 专项优化：标题层级规则、图表数据激进读取、KANO 等象限图用嵌套列表

### 7.2 DOCX 处理

自研 `docx_reader.py`，基于 python-docx：
- 保留表格结构
- 提取嵌入图片
- 保持标题层级

### 7.3 标题层级修正

当文档存在多个 H1 时，自动将所有标题下移一级，确保层级合理。

## 八、HTTP API 端点

所有 API 均为 POST，本地请求免认证，外网需 Cookie 认证。

| 端点 | 用途 |
|---|---|
| `/api/submit_url` | 提交 URL（支持批量），`{"url":"...", "mode":"完整处理\|只下载\|下载+字幕"}` |
| `/api/submit_file` | 上传文件（multipart/form-data） |
| `/api/tasks` | 查询任务列表 |
| `/api/retry` | 重试失败任务 |
| `/api/delete_task` | 删除任务 |
| `/api/archive` | 获取归档内容 |
| `/api/summary` | 获取摘要 |
| `/api/health` | 健康检查 |
| `/api/open_folder` | 打开归档文件夹（Finder） |
| `/api/pending_wechat` | 获取待处理微信视频号任务 |
| `/api/process_wechat` | 处理微信视频号任务 |
| `/api/upgrade_ytdlp` | 升级 yt-dlp |
| `/api/ytdlp_version` | 查询 yt-dlp 版本 |

## 九、认证方案

- **密码**：`.env` 文件中 `VAULT_PASSWORD`
- **Token 生成**：HMAC-SHA256 签名，格式 `{expire_ts}.{sig}`
- **Cookie**：`vv_auth={token}; HttpOnly; SameSite=Lax; Secure`
- **记住我**：勾选后 Cookie 有效期 30 天，否则 24 小时
- **本地免密**：通过 `Cf-Connecting-Ip` / `X-Forwarded-For` 头判断是否来自 Cloudflare Tunnel，本地直连无需登录

## 十、基础设施

| 组件 | 选型 | 说明 |
|---|---|---|
| LLM 推理 | LM Studio | localhost:1234，OpenAI 兼容 API |
| 文本模型 | qwen3-14b | 总结、map-reduce |
| 视觉模型 | qwen3-vl-30b-a3b-instruct | PDF 转写、图片 OCR |
| 语音转写 | faster-whisper large-v3-turbo | 本地 GPU |
| 数据库 | SQLite | tasks / videos / transcripts / summaries |
| Web 服务 | Python http.server | 端口 7860，内置 JSON API + HTML UI |
| 公网暴露 | Cloudflare Tunnel | your-subdomain.example.com → localhost:7860 |
| 守护进程 | `vellumvault run` | 轮询飞书 + 处理队列，LaunchAgent 管理 |

### Cloudflare Tunnel 配置

```yaml
# ~/.cloudflared/config.yml
tunnel: <tunnel-id>
credentials-file: ~/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: your-subdomain.example.com
    service: http://localhost:7860
  - service: http_status:404
```

`cloudflared tunnel route dns <tunnel-name> <subdomain>` 自动创建 CNAME。同一条 Tunnel 可通过添加 ingress 规则暴露多个服务。

## 十一、归档结构

```
~/VideoArchive/
├── db/archive.db
├── logs/
└── videos/
    └── YYYY-MM-DD_platform_title/
        ├── content.md          # 原文 Markdown（所有类型都有）
        ├── summary.md          # LLM 摘要
        ├── metadata.json       # 元数据
        ├── images/             # 文章内嵌图片
        ├── video.mp4           # 视频原件
        ├── transcript.txt      # 转写文本
        └── original.*          # 原始文件备份（上传的 PDF/DOCX）
```

## 十二、依赖清单

```
# 核心
yt-dlp, faster-whisper, openai, httpx, typer, rich, pydantic, pyyaml

# 网页提取
trafilatura, readability-lxml, beautifulsoup4, lxml, markdownify

# 文档处理
pymupdf4llm, pymupdf, python-docx, mammoth, markitdown, Pillow
```

## 十三、复用指南

将此系统复用到新服务时：

1. **LM Studio 共享**：多服务共用 localhost:1234，按需切换模型
2. **Tunnel 共享**：同一条 Tunnel 加 ingress 规则即可暴露新服务
3. **认证复用**：HMAC Cookie 方案直接复制，改 `.env` 密码
4. **Pipeline 模式**：SQLite 队列 + 轮询 + 飞书通知的模式可直接套用
5. **API 调用**：本地服务可直接 `curl POST http://localhost:7860/api/submit_url` 免密提交任务
