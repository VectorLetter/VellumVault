# 微信视频号下载方案

> 最后更新：2026-06-07

记录 VellumVault 如何处理微信视频号（`weixin.qq.com/sph/...` 短链）任务、踩过的坑、以及未来调优方向。

---

## 当前方案

调用第三方公开 API **`https://sph.litao.workers.dev/api/fetch_video_profile`** 解析 sph 短链，拿到 CDN 视频地址后用 `curl` 带 Referer 直接下载。

```
任务进入 daemon
  ↓
POST sph 短链到 litao API
  ↓ JSON 返回 H265/H264 视频 URL + 元数据
curl 下载视频 (Referer: channels.weixin.qq.com)
  ↓
ffmpeg 抽音频 → Whisper 转录 → LM Studio 总结
```

**好处**：
- 零依赖：不需要 mitmproxy、Playwright、浏览器、登录、证书
- 纯自动：一次 HTTP POST，秒级返回
- 元数据完整：标题、作者、发布时间、封面、点赞/评论数都有
- H265 优先：体积小、质量同

**代价**：
- 依赖第三方 Cloudflare Worker 服务，可能挂/收费/失效
- API 域名是 `*.workers.dev`，国内直连不稳，需要科学上网兜底

---

## 网络/代理处理

`sph.litao.workers.dev` 是 Cloudflare Worker，国内直连 TLS 握手经常被中间设备干扰，表现为 `SSL_ERROR_SYSCALL` / handshake timeout。

`wechat_downloader.py` 的策略：

1. **直连优先** — 大部分网络下直连一次就能成功
2. **失败自动降级到本地代理** — 探测以下端口，第一个 listening 的就用：
   | 端口 | 工具 |
   |------|------|
   | 1082 | Shadowrocket (本机) |
   | 7890 | ClashX / Mihomo |
   | 6152 | Surge |
   | 10809 | V2RayN |
3. **代理也失败** → 任务挂为 `awaiting_manual`，不报失败

代码入口：`pipeline/wechat_downloader.py` 的 `_fetch_profile()` + `_detect_local_proxy()`。新增代理工具时往 `LOCAL_PROXY_CANDIDATES` 加端口即可。

**重要**：CDN 视频下载（`finder.video.qq.com`）走直连，腾讯国内 CDN，不能也不需要走代理。

---

## 任务状态机

| 状态 | 含义 | 谁来推进 |
|------|------|---------|
| `pending` | 待处理 | daemon 自动取 |
| `downloading` / `transcribing` / `summarizing` / `archiving` | 各步骤进行中 | daemon |
| `done` | 完成 | — |
| `failed` | 真的失败（视频文件损坏、Whisper 错误等） | 用户重试/删除 |
| `awaiting_manual` | **视频号专用**：自动获取视频地址失败 | 用户在 Web UI 点"重试 API"按钮 |

**关键设计**：daemon 的 `get_pending_tasks()` 只取 `status='pending'`，**不会反复重试 `awaiting_manual` 的任务**。这避免了"明知短时间内不可能成功还一直跑"的浪费。

---

## 踩过的坑

### 1. URL 检测漏匹配

`utils/url_parser.py` 一开始没有 `weixin.qq.com/sph/` 这条规则，导致 sph 短链被识别为 `OTHER` 平台，走了 yt-dlp，报 `Unsupported URL`。

→ **教训**：新平台规则要覆盖所有 URL 变体（短链、长链、移动端、桌面端）。

### 2. launchctl 进程的 PATH 缺 `/usr/sbin`

第一版用 `subprocess.run(["networksetup", ...])` 设系统代理，在 daemon 环境下报 `No such file or directory: 'networksetup'`。

→ **教训**：launchctl 启动的进程 PATH 跟交互 shell 不同，调用系统工具要么写绝对路径（`/usr/sbin/networksetup`），要么在 plist 里显式设置 PATH。

### 3. mitmproxy 解密 HTTPS 看 URL 这条路根本走不通

最初想用 mitmproxy + Playwright 抓视频号 CDN URL：
- 无头浏览器加载页面 → mitmproxy 抓 HTTPS → 找视频 URL

实际问题一堆：
- **`weixin.qq.com/sph/...` 是预览页，根本没视频流**，只有二维码引导
- **Mac 微信桌面客户端不走系统 HTTP 代理**（有自己的网络栈），所以"手动播放"也抓不到
- mitmproxy 解密 HTTPS 需要 CA 证书装到系统 keychain 并被信任，daemon 进程的 keychain 访问还有 sandbox 限制
- 系统代理一开，整个 Mac 流量都被劫持，Chromium/飞书 SDK 没装 mitmproxy CA → 全炸 (`ERR_CONNECTION_CLOSED` / `UNEXPECTED_EOF_WHILE_READING`)
- 即使能抓到 URL，也常常是封面图（image/jpeg）而不是视频，因为视频号 CDN 用同一个 `stodownload?encfilekey=...` 端点服务图片和视频

→ **教训**：第一性思考，先确认目标 URL 在浏览器里**确实能播放视频**再上 Playwright；类似 sph 这种引导页根本不在这条路上。

### 4. Cloudflare Worker 国内直连不稳

第一版用 `urllib` 调 sph API，daemon 下 SSL 握手超时；改 `curl` 直连还是 `SSL_ERROR_SYSCALL`。

最终发现：shell 能通是因为 shell env 里有 `HTTP_PROXY=http://127.0.0.1:1082`（Shadowrocket）。launchctl 启动的 daemon 没继承这个 env，直连 cloudflare workers 域名在国内常被干扰。

→ **教训**：调用境外 API 时考虑本地代理探测；不要假设 launchctl 进程能继承用户 shell 的 env。

### 5. plist 改了不生效

`launchctl stop` + `launchctl start` 不会重新加载 plist。必须 `launchctl bootout gui/<uid>/<label>` + `launchctl bootstrap gui/<uid> <plist-path>`。

→ **教训**：plist 改 env 后用 bootout/bootstrap 而不是 stop/start。

### 6. urllib 在 launchctl 下 SSL handshake timeout

daemon 进程用 `urllib.request.urlopen()` 调 HTTPS 时报 `SSL handshake operation timed out`，shell 下用 `curl` 同样的 URL 能通。

原因不完全清楚，可能跟 launchctl 进程的 keychain 访问 / SSL context 默认设置有关。

→ **教训**：daemon 里访问外部 HTTPS API 优先用 `subprocess.run(["curl", ...])` 而非 Python 自带 HTTP 客户端，证书源更可靠。

### 7. 断点续传被损坏文件误导

任务失败留下 0 字节的 `video.mp4`，下次重试时 runner 的智能断点续传认为"已下载"跳过下载，直接喂给 Whisper 报 `IndexError: tuple index out of range`（faster-whisper 处理空音频崩）。

→ **教训**：失败任务清理时，连同部分下载的临时文件一起删。或者断点续传检查文件大小阈值。

### 8. WeChat CDN 要求 Referer

```
curl -o video.mp4 'https://finder.video.qq.com/...'
# → 27 KB 文件，内容是 JPEG 错误响应
```

`finder.video.qq.com` 校验 Referer，必须带 `https://channels.weixin.qq.com/`：

```bash
curl --referer https://channels.weixin.qq.com/ \
     -H "Origin: https://channels.weixin.qq.com" \
     --user-agent "Mozilla/5.0 ..." \
     -o video.mp4 '<CDN URL>'
```

→ **教训**：CDN 失败时先用 `head -c 200` 看响应字节，常能直接看出是错误页还是 IIS/Nginx error。

---

## 未来注意事项

### 1. litao API 哪天挂了怎么办

替代方案，由优到劣：

- **方案 B**：本地跑 [ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download)（Go），它解决了 Mac 微信流量拦截。集成方式：subprocess 调用其 CLI 模式，或者把它的 sph 解析逻辑用 Python 重写
- **方案 C**：[putyy/res-downloader](https://github.com/putyy/res-downloader)
- **方案 D**：[qiye45/wechatVideoDownload](https://github.com/qiye45/wechatVideoDownload)（支持视频/直播回放/直播流/图片）

`awaiting_manual` 状态的设计就是为了未来无缝接入这些方案：把"重试 API"按钮改成"用本地工具处理"即可。

### 2. URL 类型扩展

目前只支持 `weixin.qq.com/sph/<id>` 短链。其他可能的格式：
- `https://channels.weixin.qq.com/feed?id=...`（完整链接）
- `https://finder.weixin.qq.com/...`
- `https://mpvideo.qpic.cn/...`（直接 CDN）

`is_wechat_channel_url()` 和 `url_parser.py` 的 `PLATFORM_PATTERNS` 都已经匹配这些前缀，但 litao API **只接受 sph 格式**。如果想支持完整链接，得：
- 自己解析完整链接里的 fid
- 或者把完整链接转回 sph 短链
- 或者改用本地工具

### 3. 代理端口可能变

`LOCAL_PROXY_CANDIDATES` 是硬编码的常见端口。如果哪天用户换了不在列表里的工具：
- 加端口到 `LOCAL_PROXY_CANDIDATES`
- 或者让 daemon 启动时读环境变量 `VIDEOVAULT_FALLBACK_PROXY`

### 4. 飞书/其他外网 API 失败的兜底

目前飞书轮询走直连。如果飞书域名也开始不稳，可以用同样的 `_detect_local_proxy()` 套路给它加兜底。但飞书目前国内访问稳定，先不动。

### 5. 任务列表的"重试 API"按钮

`awaiting_manual` 状态在 Web UI 显示 🖐️ + "重试 API" 按钮。点击调用 `/api/retry_wechat`，把状态置回 `pending` 让 daemon 自动重试。适用于：
- 用户后来开了代理
- litao API 临时挂掉后恢复
- 网络环境变化（换 Wi-Fi）

---

## 关键代码位置

| 文件 | 职责 |
|------|------|
| `src/vellumvault/pipeline/wechat_downloader.py` | sph API 调用、代理探测、视频下载 |
| `src/vellumvault/utils/url_parser.py` | 视频号 URL 模式匹配 |
| `src/vellumvault/pipeline/runner.py:259` | 捕获 `WeChatNeedsManual` 异常，挂为 `awaiting_manual` |
| `src/vellumvault/models.py:19` | `TaskStatus.AWAITING_MANUAL` 枚举 |
| `src/vellumvault/web.py` 的 `_retry_wechat_task` | 重试按钮后端 |
| `~/Library/LaunchAgents/com.vellumvault.daemon.plist` | daemon 启动配置（**不在**这里设 `HTTP_PROXY`，由代码内自适应） |

---

## 故障排查

| 现象 | 第一怀疑 |
|------|---------|
| `sph 解析 API 不可达，且未检测到本地代理` | 用户没开 Shadowrocket/Clash，且直连不通。让用户开代理后点"重试 API" |
| `sph 解析 API 直连和代理均失败` | 代理在跑但出墙线路断了；或代理端口不在 `LOCAL_PROXY_CANDIDATES` 里 |
| `API 返回结果未包含视频地址` | 1. 视频被作者删了；2. sph API 服务异常；3. URL 格式新变种 |
| `下载失败：文件过小 (XX bytes)` | CDN URL 过期（要重新解析）或 Referer 被拒（curl 命令检查） |
| 任务一直卡在 `awaiting_manual` | 正常，等用户点按钮；daemon 不会自动重试这个状态 |
| daemon 启动后立刻挂 | 看 `~/VideoArchive/logs/daemon_stderr.log`；常见是 `uv run` 找不到、PATH 配错、依赖装错 |
| 改了 plist 但行为不变 | 用 `launchctl bootout` + `bootstrap`，**不要**用 `stop/start` |

---

## 相关链接

- [ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download) — litao API 的同作者本地工具
- [sph.litao.workers.dev](https://sph.litao.workers.dev/) — 在线解析页面
- [putyy/res-downloader](https://github.com/putyy/res-downloader) — 多平台资源下载器
- [kanadeblisst00/WechatVideoSniffer2.0](https://github.com/kanadeblisst00/WechatVideoSniffer2.0) — 视频号嗅探，litao API 解密逻辑参考它
