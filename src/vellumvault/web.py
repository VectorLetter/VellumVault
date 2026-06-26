"""VideoVault Web UI — lightweight built-in HTTP server + plain HTML.

No heavy frameworks. Just Python's http.server + JSON API + vanilla JS.
The web UI only submits tasks; the background daemon does all processing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from functools import partial
from http.server import HTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, urlparse

from .config import load_config, AppConfig
from .db import Database
from .models import TaskStatus
from .pipeline.archiver import Archiver
from .utils.logger import setup_logger, get_logger
from .utils.url_parser import detect_platform, extract_urls, is_valid_video_url


# ── Auth ──

_env_file = Path(__file__).resolve().parents[2] / ".env"
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

_AUTH_PASSWORD = os.getenv("VAULT_PASSWORD", "")
_AUTH_SECRET = os.getenv("VAULT_SECRET", hashlib.sha256(
    (_AUTH_PASSWORD + "vellumvault").encode()).hexdigest())
_AUTH_MAX_AGE = 30 * 24 * 3600  # 30 days


def _make_token(expire_ts: int) -> str:
    msg = f"{expire_ts}".encode()
    sig = hmac.new(_AUTH_SECRET.encode(), msg, hashlib.sha256).hexdigest()[:32]
    return f"{expire_ts}.{sig}"


def _verify_token(token: str) -> bool:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return False
        expire_ts = int(parts[0])
        if time.time() > expire_ts:
            return False
        expected = _make_token(expire_ts)
        return hmac.compare_digest(token, expected)
    except Exception:
        return False


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VellumVault - 登录</title>
<style>
  body { font-family: system-ui, sans-serif; background: #f0f2f5; display: flex;
         align-items: center; justify-content: center; min-height: 100vh; margin: 0; }
  .login-box { background: #fff; padding: 40px; border-radius: 12px;
               box-shadow: 0 2px 12px rgba(0,0,0,0.08); width: 340px; }
  h1 { font-size: 1.4em; margin: 0 0 24px; text-align: center; color: #1a1a2e; }
  input[type=password] { width: 100%; padding: 10px 12px; border: 1px solid #e4e7ec;
                          border-radius: 8px; font-size: 15px; box-sizing: border-box; }
  .remember { display: flex; align-items: center; gap: 6px; margin: 12px 0 20px;
              font-size: 14px; color: #6b7280; }
  button { width: 100%; padding: 10px; background: #6366f1; color: #fff; border: none;
           border-radius: 8px; font-size: 15px; cursor: pointer; }
  button:hover { background: #4f46e5; }
  .error { color: #ef4444; font-size: 13px; margin-top: 12px; text-align: center; }
</style>
</head>
<body>
<div class="login-box">
  <h1>🗄️ VellumVault</h1>
  <form method="POST" action="/login">
    <input type="password" name="password" placeholder="请输入密码" autofocus>
    <label class="remember"><input type="checkbox" name="remember" checked> 记住我（30天）</label>
    <button type="submit">登录</button>
    {error}
  </form>
</div>
</body>
</html>"""


# ── HTML Template ──

HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VellumVault</title>
<style>
  :root {
    --bg: #f0f2f5; --card: #ffffff; --border: #e4e7ec; --text: #1a1a2e;
    --text2: #6b7280; --accent: #6366f1; --accent-hover: #4f46e5;
    --accent-light: #eef2ff; --green: #10b981; --green-bg: #ecfdf5;
    --red: #ef4444; --red-bg: #fef2f2; --yellow: #f59e0b; --yellow-bg: #fffbeb;
    --blue: #3b82f6; --blue-bg: #eff6ff; --purple: #8b5cf6; --purple-bg: #f5f3ff;
    --radius: 16px; --radius-sm: 10px;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
         background: var(--bg); color: var(--text); min-height: 100vh; }
  .container { max-width: 1200px; margin: 0 auto; padding: 24px 20px; }

  /* Tables that may overflow on narrow viewports — wrap in a scroller */
  .table-scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .table-scroll table { min-width: 720px; }

  /* Header */
  .header { text-align: center; padding: 32px 0 24px; }
  .header h1 { font-size: 32px; font-weight: 700; letter-spacing: -0.5px;
               background: linear-gradient(135deg, var(--accent), #a855f7);
               -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
  .header p { color: var(--text2); font-size: 15px; margin-top: 6px; }

  /* Tabs */
  .tabs { display: flex; background: var(--card); border-radius: var(--radius);
          padding: 5px; margin-bottom: 24px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }
  .tab { flex: 1; text-align: center; padding: 11px 16px; cursor: pointer;
         font-weight: 500; font-size: 14px; color: var(--text2);
         border-radius: 12px; transition: all 0.2s; }
  .tab:hover { color: var(--text); background: var(--bg); }
  .tab.active { background: var(--accent); color: white; box-shadow: 0 2px 8px rgba(99,102,241,0.3); }

  /* Cards */
  .card { background: var(--card); border-radius: var(--radius); padding: 24px;
          margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.04), 0 1px 2px rgba(0,0,0,0.06); }
  .card h2 { font-size: 16px; font-weight: 600; margin-bottom: 16px; display: flex;
             align-items: center; gap: 8px; }
  .card h2 .icon { font-size: 20px; }

  /* Inputs */
  .input-group { position: relative; margin-bottom: 16px; }
  .input-group input[type=text] { width: 100%; padding: 14px 18px; border: 2px solid var(--border);
         border-radius: var(--radius-sm); font-size: 15px; transition: all 0.2s; background: #fafbfc; }
  .input-group input[type=text]:focus { outline: none; border-color: var(--accent);
         box-shadow: 0 0 0 4px rgba(99,102,241,0.1); background: white; }
  .input-group input[type=text]::placeholder { color: #9ca3af; }

  /* Select & buttons row */
  .action-row { display: flex; gap: 12px; align-items: center; }
  select { padding: 10px 14px; border: 2px solid var(--border); border-radius: var(--radius-sm);
           font-size: 14px; background: white; cursor: pointer; color: var(--text);
           min-width: 130px; transition: border-color 0.2s; }
  select:focus { outline: none; border-color: var(--accent); }

  /* Buttons */
  .btn { padding: 10px 22px; border: none; border-radius: var(--radius-sm); font-size: 14px;
         cursor: pointer; font-weight: 600; transition: all 0.2s; display: inline-flex;
         align-items: center; gap: 6px; }
  .btn-primary { background: var(--accent); color: white;
                 box-shadow: 0 2px 8px rgba(99,102,241,0.25); }
  .btn-primary:hover { background: var(--accent-hover); transform: translateY(-1px);
                       box-shadow: 0 4px 12px rgba(99,102,241,0.3); }
  .btn-primary:active { transform: translateY(0); }
  .btn-ghost { padding: 8px 14px; font-size: 13px; background: var(--bg); color: var(--text2);
               font-weight: 500; }
  .btn-ghost:hover { background: var(--border); color: var(--text); }

  /* File upload */
  .file-drop { border: 2px dashed var(--border); border-radius: var(--radius-sm); padding: 28px;
               text-align: center; cursor: pointer; transition: all 0.2s; background: #fafbfc; }
  .file-drop:hover { border-color: var(--accent); background: var(--accent-light); }
  .file-drop .hint { color: var(--text2); font-size: 14px; margin-top: 4px; }
  .file-drop input { display: none; }
  .file-list { margin-top: 10px; }
  .file-item { display: flex; align-items: center; gap: 8px; padding: 8px 12px;
               background: var(--accent-light); border-radius: 8px; margin-bottom: 6px;
               font-size: 14px; color: var(--text); }
  .file-item .fname { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-item .fsize { color: var(--text2); font-size: 12px; white-space: nowrap; }
  .file-item .fremove { background: none; border: none; color: var(--text2); cursor: pointer;
                         font-size: 16px; padding: 0 4px; line-height: 1; }
  .file-item .fremove:hover { color: var(--red); }

  /* Table */
  table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 13px; }
  thead th { text-align: left; padding: 10px 14px; color: var(--text2); font-weight: 500;
             font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px;
             border-bottom: 1px solid var(--border); }
  tbody td { padding: 12px 14px; border-bottom: 1px solid #f3f4f6; vertical-align: middle; }
  tbody tr { transition: background 0.15s; }
  tbody tr:hover { background: #f9fafb; }
  tbody tr:last-child td { border-bottom: none; }

  /* Status badges */
  .badge { display: inline-flex; align-items: center; gap: 5px; padding: 4px 10px;
           border-radius: 6px; font-size: 12px; font-weight: 500; white-space: nowrap; }
  .b-pending { background: var(--yellow-bg); color: #92400e; }
  .b-downloading { background: var(--blue-bg); color: #1e40af; }
  .b-transcribing { background: #f0fdf4; color: #166534; }
  .b-summarizing { background: var(--purple-bg); color: #5b21b6; }
  .b-archiving { background: var(--blue-bg); color: #1e40af; }
  .b-done { background: var(--green-bg); color: #065f46; }
  .b-failed { background: var(--red-bg); color: #991b1b; }
  .b-awaiting_manual { background: #ffe8d6; color: #b45309; }

  /* Messages */
  .toast { position: fixed; top: 20px; right: 20px; padding: 14px 20px; border-radius: var(--radius-sm);
           font-size: 14px; font-weight: 500; z-index: 999; animation: slideIn 0.3s ease;
           box-shadow: 0 4px 16px rgba(0,0,0,0.12); max-width: 400px; }
  .toast-ok { background: var(--green-bg); color: #065f46; border: 1px solid #a7f3d0; }
  .toast-err { background: var(--red-bg); color: #991b1b; border: 1px solid #fecaca; }
  .toast-warn { background: var(--yellow-bg); color: #92400e; border: 1px solid #fde68a; }
  @keyframes slideIn { from { transform: translateX(100px); opacity: 0; } to { transform: none; opacity: 1; } }

  /* Summary */
  .summary-box { background: #f8fafc; border: 1px solid var(--border); border-radius: var(--radius-sm);
                 padding: 20px; margin-top: 16px; max-height: 70vh; overflow-y: auto;
                 white-space: pre-wrap; font-size: 14px; line-height: 1.7; }
  .summary-box img { max-width: 100%; border-radius: 8px; border: 1px solid var(--border);
                     margin: 10px 0; display: block; }
  .summary-box h2 { font-size: 20px; margin: 16px 0 10px; white-space: normal; }
  .summary-box h3 { font-size: 16px; margin: 18px 0 8px; white-space: normal; }
  .summary-box h4 { font-size: 14px; color: var(--accent); margin: 14px 0 6px; white-space: normal; }
  .summary-box p { margin: 8px 0; white-space: normal; }
  .summary-box em { display: block; text-align: center; font-size: 12px;
                    color: var(--text2); margin: -4px 0 10px; }
  .summary-box code { background: var(--accent-light); color: var(--accent);
                      padding: 1px 6px; border-radius: 4px; font-size: 12px; }
  .summary-box blockquote { margin: 8px 0; padding-left: 12px; border-left: 3px solid var(--border);
                            color: var(--text2); white-space: normal; }
  .archive-item { cursor: pointer; }
  .archive-item:hover { background: var(--accent-light) !important; }
  .archive-item td:first-child { font-weight: 500; }

  .tab-content { display: none; }
  .tab-content.active { display: block; }
  .toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 16px; }
  .toolbar .spacer { flex: 1; }
  .auto-hint { font-size: 11px; color: var(--text2); }
  .empty { text-align: center; padding: 48px 20px; color: var(--text2); }
  .empty .empty-icon { font-size: 40px; margin-bottom: 8px; }
  .divider { height: 1px; background: var(--border); margin: 20px 0; }
  .title-cell { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
</head>
<body>
<div class="container">

<div class="header">
  <h1>🗄️ VellumVault</h1>
  <p>视频 · 文章 · 文档 → Markdown 存档库</p>
</div>

<!-- WeChat pending tasks banner -->
<div id="wechat-banner" style="display:none;background:#fff3e0;border:1px solid #ffcc02;border-radius:12px;padding:16px 20px;margin-bottom:20px">
  <div style="font-weight:600;color:#e65100;margin-bottom:10px">📱 有视频号任务等待处理</div>
  <div id="wechat-task-list"></div>
</div>

<div class="tabs">
  <div class="tab active" onclick="switchTab('submit')">提交任务</div>
  <div class="tab" onclick="switchTab('tasks')">任务队列</div>
  <div class="tab" onclick="switchTab('archive')">存档浏览</div>
</div>

<!-- Tab 1: Submit -->
<div id="tab-submit" class="tab-content active">
  <div class="card">
    <h2><span class="icon">🔗</span> 提交 URL</h2>
    <div class="input-group">
      <textarea id="url-input" rows="6"
                placeholder="粘贴链接（支持批量，每行一个）&#10;&#10;视频：YouTube / B站 / 抖音 / 视频号 / TikTok&#10;文章：微信公众号 / 知乎 / 小红书 / X / GitHub&#10;文档：直接指向 PDF / DOCX / DOC 的 URL"
                style="width:100%;padding:14px 18px;border:2px solid var(--border);border-radius:10px;font-size:14px;font-family:inherit;line-height:1.6;resize:vertical;outline:none;box-sizing:border-box;background:#fafbfc;transition:all 0.2s"
                onfocus="this.style.borderColor='var(--accent)';this.style.background='white';this.style.boxShadow='0 0 0 4px rgba(99,102,241,0.1)'"
                onblur="this.style.borderColor='var(--border)';this.style.background='#fafbfc';this.style.boxShadow='none'"
                onkeydown="if(event.key==='Enter'&&(event.metaKey||event.ctrlKey))submitUrl()"></textarea>
    </div>
    <div class="action-row">
      <select id="mode-select" title="处理模式（仅对视频生效；文章/文档总是完整提取）">
        <option value="完整处理">完整处理</option>
        <option value="下载+字幕">下载 + 字幕</option>
        <option value="只下载">仅下载</option>
        <option value="图文对照">图文对照（抽帧成图文文稿）</option>
      </select>
      <div style="flex:1"></div>
      <span style="color:var(--text2);font-size:12px;margin-right:8px">⌘+Enter 提交</span>
      <button class="btn btn-primary" onclick="submitUrl()">提交</button>
    </div>
  </div>

  <div class="card">
    <h2><span class="icon">📁</span> 上传本地文件</h2>
    <div class="file-drop" onclick="document.getElementById('file-input').click()" id="drop-zone">
      <div id="file-label">点击选择视频 / 音频 / 文档</div>
      <div class="hint">视频 MP4·MKV·MOV｜音频 MP3·WAV·FLAC·M4A｜文档 PDF·DOCX·DOC·TXT·MD</div>
      <input type="file" id="file-input" multiple
             accept=".mp4,.mkv,.avi,.mov,.webm,.mp3,.wav,.m4a,.flac,.aac,.pdf,.docx,.doc,.txt,.md"
             onchange="onFilesAdded(this.files)">
    </div>
    <div id="file-list" class="file-list"></div>
    <div class="action-row" style="margin-top:14px">
      <select id="file-mode-select"></select>
      <div style="flex:1"></div>
      <button class="btn btn-primary" onclick="submitFile()">提交文件</button>
    </div>
  </div>

  <div class="card">
    <h2><span class="icon">📂</span> 本地路径（推荐用于大文件）</h2>
    <div class="input-group">
      <input type="text" id="path-input"
             placeholder="本机文件的绝对路径，如 /Users/you/Downloads/讲座.mov（视频/音频/文档均可）">
    </div>
    <div style="font-size:12px;color:var(--text2);margin:-6px 0 12px">
      服务运行在本机，几百 MB 的本地文件走这里直接入队，不必经浏览器上传。
    </div>
    <div class="action-row">
      <select id="path-mode-select" title="处理模式（图文对照仅对视频生效）">
        <option value="完整处理">完整处理</option>
        <option value="下载+字幕">仅转录（不总结）</option>
        <option value="图文对照">图文对照（抽帧成图文文稿）</option>
      </select>
      <div style="flex:1"></div>
      <button class="btn btn-primary" onclick="submitPath()">提交路径</button>
    </div>
  </div>
</div>

<!-- Tab 2: Tasks -->
<div id="tab-tasks" class="tab-content">
  <div class="card">
    <div class="toolbar">
      <button class="btn btn-ghost" onclick="loadTasks()">🔄 刷新</button>
      <button class="btn btn-ghost" onclick="retryFailed()">🔁 重试失败</button>
      <div class="spacer"></div>
      <span class="auto-hint">每 5 秒自动刷新</span>
    </div>
    <div class="table-scroll"><table>
      <thead><tr><th>#</th><th>状态</th><th>标题</th><th>平台</th><th>模式</th><th>时间</th><th></th></tr></thead>
      <tbody id="task-body"><tr><td colspan="7" class="empty"><div class="empty-icon">📋</div>加载中...</td></tr></tbody>
    </table></div>
  </div>
</div>

<!-- Tab 3: Archive -->
<div id="tab-archive" class="tab-content">
  <div class="card">
    <div class="toolbar">
      <button class="btn btn-ghost" onclick="loadArchive()">🔄 刷新</button>
    </div>
    <div class="table-scroll"><table>
      <thead><tr><th>标题</th><th>平台</th><th>原链接</th><th>时长</th><th>大小</th><th>处理时间</th><th>摘要预览</th><th></th></tr></thead>
      <tbody id="archive-body"><tr><td colspan="8" class="empty"><div class="empty-icon">📦</div>加载中...</td></tr></tbody>
    </table></div>
    <div id="summary-box" class="summary-box" style="display:none"></div>
  </div>
</div>

</div><!-- container -->

<!-- Footer -->
<div style="text-align:center; padding: 24px 0 32px; color: var(--text2); font-size: 13px;">
  <span id="ytdlp-ver" style="margin-right:12px"></span>
  <button class="btn btn-ghost" onclick="upgradeYtdlp()" id="upgrade-btn"
          style="font-size:13px; padding:6px 14px;">
    ⬆️ 升级 yt-dlp
  </button>
  <button class="btn btn-ghost" onclick="checkHealth()" id="health-btn"
          style="font-size:13px; padding:6px 14px; margin-left:8px;">
    🩺 服务体检
  </button>
</div>

<!-- Health Modal -->
<div id="health-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:1000;align-items:center;justify-content:center" onclick="if(event.target===this)closeHealth()">
  <div style="background:white;border-radius:12px;max-width:680px;width:92%;max-height:88vh;overflow:auto;padding:24px;box-shadow:0 12px 40px rgba(0,0,0,.2)">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
      <h2 style="margin:0;font-size:18px">🩺 服务体检报告</h2>
      <button onclick="closeHealth()" style="border:none;background:none;font-size:24px;cursor:pointer;color:#999">×</button>
    </div>
    <div id="health-summary" style="margin:8px 0 16px;padding:12px 16px;border-radius:8px;font-size:14px"></div>
    <div id="health-body"></div>
    <div style="margin-top:16px;text-align:right">
      <button class="btn btn-ghost" onclick="checkHealth()" style="font-size:13px">🔄 重新检查</button>
      <button class="btn btn-ghost" onclick="closeHealth()" style="font-size:13px">关闭</button>
    </div>
  </div>
</div>

<div id="toast-container"></div>

<script>
function switchTab(name) {
  document.querySelectorAll('.tab').forEach((t,i) => {
    const names = ['submit','tasks','archive'];
    t.classList.toggle('active', names[i] === name);
  });
  document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
  document.getElementById('tab-'+name).classList.add('active');
  if (name==='tasks') loadTasks();
  if (name==='archive') loadArchive();
}

function showToast(text, type) {
  const el = document.createElement('div');
  el.className = 'toast toast-' + type;
  el.textContent = text;
  document.getElementById('toast-container').appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity 0.3s';
    setTimeout(() => el.remove(), 300); }, 3500);
}

async function api(path, data) {
  const resp = await fetch('/api/' + path, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(data || {})
  });
  return resp.json();
}

async function submitUrl() {
  const url = document.getElementById('url-input').value.trim();
  const mode = document.getElementById('mode-select').value;
  if (!url) { showToast('请输入 URL', 'err'); return; }
  const r = await api('submit_url', {url, mode});
  showToast(r.message, r.ok ? 'ok' : 'err');
  if (r.ok) document.getElementById('url-input').value = '';
}

async function submitPath() {
  const path = document.getElementById('path-input').value.trim();
  const mode = document.getElementById('path-mode-select').value;
  if (!path) { showToast('请输入本地文件路径', 'err'); return; }
  const r = await api('submit_path', {path, mode});
  showToast(r.message, r.ok ? 'ok' : 'err');
  if (r.ok) document.getElementById('path-input').value = '';
}

// Mode-dropdown options per file kind (AV = audio/video, DOC = pdf/doc/txt/md).
// For audio/video, the relevant step is transcription. For documents, it's
// extraction. The AI summary step is shared.
const AV_EXTS  = ['mp4','mkv','avi','mov','webm','mp3','wav','m4a','flac','aac'];
const DOC_EXTS = ['pdf','docx','doc','txt','md','markdown'];

function setFileModeOptions(fileName) {
  const sel = document.getElementById('file-mode-select');
  const ext = (fileName || '').split('.').pop().toLowerCase();
  let opts;
  if (DOC_EXTS.includes(ext)) {
    opts = [
      { v: '转录+总结',  t: '提取 Markdown + AI 总结' },
      { v: '仅转录',    t: '仅提取 Markdown' },
    ];
  } else {
    // Default to AV (also matches empty / unknown ext)
    opts = [
      { v: '转录+总结',  t: '转录 + AI 总结' },
      { v: '仅转录',    t: '仅转录' },
      { v: '图文对照',  t: '图文对照（抽帧成图文文稿）' },
    ];
  }
  sel.innerHTML = opts.map(o => `<option value="${o.v}">${o.t}</option>`).join('');
}

let selectedFiles = [];

function formatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / 1048576).toFixed(1) + ' MB';
}

function renderFileList() {
  const container = document.getElementById('file-list');
  const label = document.getElementById('file-label');
  if (!selectedFiles.length) {
    container.innerHTML = '';
    label.textContent = '点击选择视频 / 音频 / 文档';
    setFileModeOptions('');
    return;
  }
  label.textContent = `已选择 ${selectedFiles.length} 个文件（点击继续添加）`;
  const exts = {pdf:'📄',docx:'📄',doc:'📄',txt:'📝',md:'📝',
    mp4:'🎬',mkv:'🎬',mov:'🎬',avi:'🎬',webm:'🎬',
    mp3:'🎵',wav:'🎵',m4a:'🎵',flac:'🎵',aac:'🎵'};
  container.innerHTML = selectedFiles.map((f, i) => {
    const ext = f.name.split('.').pop().toLowerCase();
    const icon = exts[ext] || '📎';
    return `<div class="file-item">
      <span>${icon}</span>
      <span class="fname">${f.name}</span>
      <span class="fsize">${formatSize(f.size)}</span>
      <button class="fremove" onclick="removeFile(${i})" title="移除">✕</button>
    </div>`;
  }).join('');
  setFileModeOptions(selectedFiles[0]?.name || '');
}

function onFilesAdded(files) {
  if (!files || !files.length) return;
  for (const f of files) {
    if (!selectedFiles.some(s => s.name === f.name && s.size === f.size)) {
      selectedFiles.push(f);
    }
  }
  renderFileList();
}

function removeFile(index) {
  selectedFiles.splice(index, 1);
  renderFileList();
}

setFileModeOptions('');

async function submitFile() {
  if (!selectedFiles.length) { showToast('请选择文件', 'err'); return; }
  const fd = new FormData();
  for (const f of selectedFiles) fd.append('file', f);
  fd.append('mode', document.getElementById('file-mode-select').value);
  const resp = await fetch('/api/submit_file', {method:'POST', body: fd});
  const r = await resp.json();
  showToast(r.message, r.ok ? 'ok' : 'err');
  if (r.ok) { selectedFiles = []; renderFileList(); }
}

// Kept for backward compatibility / fallback only. Backend now returns
// `platform_label` per task/archive item (URL-aware), so prefer that.
const platformLabels = {youtube:'YouTube', bilibili:'B站', douyin:'抖音', tiktok:'TikTok',
                        twitter:'X', wechat:'视频号', local:'📁 本地',
                        article:'📝 文章', document:'📄 文档', other:''};

async function loadTasks() {
  const r = await api('tasks');
  const tbody = document.getElementById('task-body');
  if (!r.tasks.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty"><div class="empty-icon">📋</div>暂无任务</td></tr>';
    return;
  }
  tbody.innerHTML = r.tasks.map(t => {
    const wechatHint = '';
    let actionBtn = '';
    if (t.status === 'awaiting_manual') {
      actionBtn = `<button class="btn" style="padding:4px 10px;font-size:12px;background:#ff9800;color:white;border:none;border-radius:6px;cursor:pointer" onclick="manualProcessWechat(${t.id})">🖐️ 手动处理</button>
                   <button class="btn btn-ghost" style="padding:4px 8px;font-size:12px;margin-left:4px" onclick="deleteTask(${t.id})">删除</button>`;
    } else if (t.status === 'failed') {
      actionBtn = `<button class="btn btn-ghost" style="padding:4px 8px;font-size:12px" onclick="deleteTask(${t.id})">删除</button>`;
    }
    return `${wechatHint}<tr>
      <td style="color:var(--text2)">${t.id}</td>
      <td><span class="badge b-${t.status}">${t.status_icon} ${t.status}</span></td>
      <td class="title-cell" title="${t.url}">${t.title}</td>
      <td>${t.platform_label || platformLabels[t.platform] || t.platform}</td>
      <td>${t.mode}</td>
      <td style="color:var(--text2);font-size:12px">${t.created_at}</td>
      <td>${actionBtn}</td>
    </tr>`;
  }).join('');
}

async function retryFailed() {
  const r = await api('retry');
  showMsg('task-msg', r.message, r.ok ? 'ok' : 'warn');
  loadTasks();
}

async function deleteTask(id) {
  const r = await api('delete_task', {id});
  showMsg('task-msg', r.message, r.ok ? 'ok' : 'err');
  loadTasks();
}

async function manualProcessWechat(id) {
  if (!confirm(
    `重试视频号任务 #${id}？\n\n` +
    `将再次调用 sph 解析 API 自动获取视频地址。\n` +
    `若仍失败，建议用外部工具（如 ltaoo/wx_channels_download）\n` +
    `下载视频到本地，然后以"本地文件"方式重新提交。`
  )) return;
  // Reset to pending — daemon will pick it up and retry the auto path
  const r = await api('retry_wechat', {id});
  showMsg('task-msg', r.message, r.ok ? 'ok' : 'err');
  loadTasks();
}

async function loadArchive() {
  const r = await api('archive');
  const tbody = document.getElementById('archive-body');
  if (!r.items.length) {
    tbody.innerHTML = '<tr><td colspan="8" class="empty"><div class="empty-icon">📦</div>暂无存档</td></tr>';
    return;
  }
  const escAttr = (s) => (s || '').replace(/"/g, '&quot;');
  const renderLink = (url) => {
    if (!url) return '<span style="color:var(--text2)">-</span>';
    const isHttp = url.startsWith('http');
    const label = isHttp
      ? (url.length > 30 ? url.slice(0, 28) + '…' : url)
      : (url.split('/').pop() || url).slice(0, 30);
    if (isHttp) {
      return `<a href="${escAttr(url)}" target="_blank" rel="noopener" style="color:#4f46e5;text-decoration:none;font-size:12px" title="${escAttr(url)}">${label}</a>`;
    }
    return `<span style="color:var(--text2);font-size:12px" title="${escAttr(url)}">📁 ${label}</span>`;
  };
  tbody.innerHTML = r.items.map((a,i) => `<tr class="archive-item">
    <td style="font-weight:500;cursor:pointer;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" onclick="loadSummary(${i})" title="${escAttr(a.title)}">${a.title}</td>
    <td style="white-space:nowrap;font-size:12px">${a.platform_label || a.platform || '-'}</td>
    <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${renderLink(a.source_url)}</td>
    <td style="white-space:nowrap">${a.duration || '-'}</td>
    <td style="white-space:nowrap">${a.size}</td>
    <td style="white-space:nowrap;font-size:12px;color:var(--text2)">${a.created_at || '-'}</td>
    <td style="font-size:13px;color:var(--text2);max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${a.preview || '-'}</td>
    <td><button class="btn btn-ghost" style="padding:4px 10px;font-size:12px;white-space:nowrap" onclick="openFolder('${a.path.replace(/'/g,"\\'")}')">📂 打开</button></td>
  </tr>`).join('');
  window._archiveItems = r.items;
}

async function openFolder(path) {
  await api('open_folder', {path});
}

async function loadSummary(idx) {
  const item = window._archiveItems[idx];
  const r = await api('summary', {path: item.path});
  const box = document.getElementById('summary-box');
  box.style.display = 'block';
  if (r.rich) { box.innerHTML = renderMd(r.content); }
  else { box.textContent = r.content; }
  box.scrollIntoView({behavior:'smooth', block:'nearest'});
}

function escapeHtml(s){ return (s||'').replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

// Minimal markdown renderer for article.md / illustrated.md (controlled output:
// headings, inline images, blockquotes, paragraphs, **bold**).
function renderMd(md) {
  const inline = (s) => escapeHtml(s)
    .replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\\*([^*]+)\\*/g, '<em>$1</em>');
  const lines = md.split('\\n');
  let out = [], inFm = false;
  for (let raw of lines) {
    const line = raw.replace(/\\r$/, '');
    if (line.trim() === '---') { inFm = !inFm; continue; }
    if (inFm) continue;
    let m;
    if ((m = line.match(/^!\\[\\]\\((.+)\\)\\s*$/))) {
      out.push('<img src="' + m[1] + '" loading="lazy">');
    } else if (line.startsWith('### ')) {
      out.push('<h4>' + inline(line.slice(4)) + '</h4>');
    } else if (line.startsWith('## ')) {
      out.push('<h3>' + inline(line.slice(3)) + '</h3>');
    } else if (line.startsWith('# ')) {
      out.push('<h2>' + inline(line.slice(2)) + '</h2>');
    } else if (line.startsWith('> ')) {
      out.push('<blockquote>' + inline(line.slice(2)) + '</blockquote>');
    } else if (line.trim() === '') {
      // blank → paragraph break (handled by block elements)
    } else {
      out.push('<p>' + inline(line) + '</p>');
    }
  }
  return out.join('');
}

// Auto-refresh tasks every 5 seconds when on tasks tab
setInterval(() => {
  if (document.getElementById('tab-tasks').classList.contains('active')) loadTasks();
}, 5000);

async function upgradeYtdlp() {
  const btn = document.getElementById('upgrade-btn');
  btn.disabled = true;
  btn.textContent = '升级中...';
  showToast('正在升级 yt-dlp，请稍候...', 'ok');
  const r = await api('upgrade_ytdlp');
  btn.disabled = false;
  btn.textContent = '⬆️ 升级 yt-dlp';
  showToast(r.message, r.ok ? 'ok' : 'err');
  if (r.version) document.getElementById('ytdlp-ver').textContent = 'yt-dlp ' + r.version;
}

async function checkPendingWechat() {
  const r = await api('pending_wechat');
  const banner = document.getElementById('wechat-banner');
  const list = document.getElementById('wechat-task-list');
  if (!r.tasks || !r.tasks.length) {
    banner.style.display = 'none';
    return;
  }
  banner.style.display = 'block';
  list.innerHTML = r.tasks.map(t => `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;background:white;border-radius:8px;padding:8px 12px">
      <span style="color:#666;font-size:12px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">#${t.id} · ${t.created_at} · ${t.url}</span>
      <button onclick="startWechat(${t.id}, '${t.url}')"
        style="padding:6px 16px;border:none;border-radius:6px;background:#ff9800;color:white;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap">
        ▶ 立即处理
      </button>
    </div>`).join('');
}

async function startWechat(id, url) {
  const r = await api('process_wechat', {id});
  if (r.ok) {
    showToast('✅ 已启动！浏览器将自动打开视频页面', 'ok');
    // Switch to task queue tab so user can see progress
    switchTab('tasks');
    loadTasks();
    setTimeout(checkPendingWechat, 2000);
  } else {
    showToast('❌ ' + r.message, 'err');
  }
}

function copyUrl(url) {
  navigator.clipboard.writeText(url).then(() => {
    showToast('链接已复制', 'ok');
  });
}

async function loadYtdlpVersion() {
  const r = await api('ytdlp_version');
  if (r.version) document.getElementById('ytdlp-ver').textContent = 'yt-dlp ' + r.version;
}

function closeHealth() { document.getElementById('health-modal').style.display = 'none'; }

async function checkHealth() {
  const modal = document.getElementById('health-modal');
  const summary = document.getElementById('health-summary');
  const body = document.getElementById('health-body');
  modal.style.display = 'flex';
  summary.style.background = '#f3f4f6';
  summary.style.color = '#374151';
  summary.textContent = '⏳ 正在体检，约需 5-15 秒...';
  body.innerHTML = '';
  let r;
  try { r = await api('health'); }
  catch(e) { summary.textContent = '❌ 体检请求失败: ' + e; return; }

  const okCount = r.checks.filter(c => c.level === 'ok').length;
  const warnCount = r.checks.filter(c => c.level === 'warn').length;
  const errCount = r.checks.filter(c => c.level === 'err').length;

  if (errCount > 0) {
    summary.style.background = '#fef2f2';
    summary.style.color = '#991b1b';
    summary.innerHTML = `<strong>有 ${errCount} 项严重问题</strong>，部分功能可能不可用。${warnCount > 0 ? `另有 ${warnCount} 项警告。` : ''}`;
  } else if (warnCount > 0) {
    summary.style.background = '#fffbeb';
    summary.style.color = '#92400e';
    summary.innerHTML = `<strong>有 ${warnCount} 项警告</strong>，核心功能正常。`;
  } else {
    summary.style.background = '#ecfdf5';
    summary.style.color = '#065f46';
    summary.innerHTML = `<strong>✅ 一切正常</strong>（共 ${okCount} 项检查全部通过）`;
  }

  const icon = {ok: '✅', warn: '⚠️', err: '❌'};
  const tint = {ok: '#f0fdf4', warn: '#fffbeb', err: '#fef2f2'};
  body.innerHTML = r.checks.map(c => `
    <div style="margin-bottom:8px;padding:12px 14px;border-radius:8px;background:${tint[c.level]};border-left:3px solid ${c.level==='err'?'#dc2626':c.level==='warn'?'#f59e0b':'#10b981'}">
      <div style="font-weight:600;font-size:14px;margin-bottom:2px">${icon[c.level]} ${c.name}</div>
      <div style="font-size:13px;color:#374151">${c.message}</div>
      ${c.hint ? `<div style="font-size:12px;color:#6b7280;margin-top:4px">💡 ${c.hint}</div>` : ''}
    </div>
  `).join('');
}

// Initial load
loadTasks();
loadYtdlpVersion();
checkPendingWechat();

// Check for pending WeChat tasks every 30 seconds
setInterval(checkPendingWechat, 30000);
</script>
</body>
</html>"""




class Handler(BaseHTTPRequestHandler):
    """Simple request handler for the VideoVault web UI."""

    db: Database = None
    config: AppConfig = None

    def log_message(self, format, *args):
        """Suppress default access logs."""
        pass

    def _is_local(self) -> bool:
        if self.headers.get("Cf-Connecting-Ip") or self.headers.get("X-Forwarded-For"):
            return False
        addr = self.client_address[0]
        return addr in ("127.0.0.1", "::1", "localhost")

    def _is_authenticated(self) -> bool:
        if not _AUTH_PASSWORD:
            return True
        if self._is_local():
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        token_morsel = cookie.get("vv_auth")
        if token_morsel and _verify_token(token_morsel.value):
            return True
        return False

    def _send_login_page(self, error=""):
        err_html = f'<div class="error">{error}</div>' if error else ""
        page = LOGIN_PAGE.replace("{error}", err_html)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode())

    def do_GET(self):
        """Serve the HTML page."""
        path = urlparse(self.path).path
        if path == "/login":
            self._send_login_page()
            return
        if not self._is_authenticated():
            self._send_login_page()
            return
        # Static files under the archive root, so article.md's relative
        # ./keyframes/*.jpg can render in the browser.
        if path == "/files":
            self._serve_file()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML_PAGE.encode())

    def do_POST(self):
        """Handle API calls."""
        path = urlparse(self.path).path

        if path == "/login":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode()
            params = parse_qs(body)
            pw = params.get("password", [""])[0]
            remember = "remember" in params
            if hmac.compare_digest(pw, _AUTH_PASSWORD):
                max_age = _AUTH_MAX_AGE if remember else 24 * 3600
                token = _make_token(int(time.time()) + max_age)
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie",
                    f"vv_auth={token}; Path=/; Max-Age={max_age}; "
                    f"HttpOnly; SameSite=Lax; Secure")
                self.end_headers()
            else:
                self._send_login_page("密码错误")
            return

        if not self._is_authenticated():
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":false,"message":"unauthorized"}')
            return

        if path == "/api/submit_file":
            self._handle_file_upload()
            return

        # Read JSON body
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}

        routes = {
            "/api/submit_url": self._submit_url,
            "/api/tasks": self._get_tasks,
            "/api/retry": self._retry_failed,
            "/api/delete_task": self._delete_task,
            "/api/archive": self._get_archive,
            "/api/summary": self._get_summary,
            "/api/open_folder": self._open_folder,
            "/api/upgrade_ytdlp": self._upgrade_ytdlp,
            "/api/ytdlp_version": self._ytdlp_version,
            "/api/pending_wechat": self._get_pending_wechat,
            "/api/process_wechat": self._process_wechat_task,
            "/api/retry_wechat": self._retry_wechat_task,
            "/api/health": self._health_check,
            # Local-path submission (any task type) — avoids browser upload.
            "/api/submit_path": self._submit_path,
        }

        handler = routes.get(path)
        if handler:
            result = handler(body)
        else:
            result = {"ok": False, "message": f"Unknown endpoint: {path}"}

        self._json_response(result)

    def _json_response(self, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── API handlers ──

    def _submit_url(self, body):
        url_text = body.get("url", "").strip()
        mode = body.get("mode", "完整处理")

        if not url_text:
            return {"ok": False, "message": "请输入视频 URL"}

        urls = extract_urls(url_text)
        if not urls:
            if url_text.startswith("http"):
                urls = [url_text]
            else:
                return {"ok": False, "message": "没有找到有效的 URL"}

        options = self._options_for_mode(mode)

        # Pre-warm LM Studio in background if summarization will be needed
        if options.get("summarize"):
            from .utils.lm_studio import warm_up_async
            warm_up_async(self.config.summarizer.api_base, self.config.summarizer.model)

        results = []
        for url in urls:
            if not is_valid_video_url(url):
                results.append(f"无效 URL: {url}")
                continue

            platform = detect_platform(url)
            task = self.db.add_task(
                url=url,
                platform=platform.value,
                source="web",
                options=json.dumps(options),
            )

            if task is None:
                results.append(f"已在队列中: {url}")
            else:
                results.append(f"任务 #{task.id} 已提交")

        return {"ok": True, "message": " | ".join(results)}

    def _handle_file_upload(self):
        """Handle multipart file upload."""
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._json_response({"ok": False, "message": "Invalid request"})
            return

        # Parse boundary
        boundary = content_type.split("boundary=")[-1].encode()
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)

        # Simple multipart parser. Multiple files share the field name "file"
        # (browser FormData with a multi-select <input>), so collect all of
        # them rather than keeping only the last.
        parts = raw.split(b"--" + boundary)
        files: list[tuple[str, bytes]] = []
        mode = "完整处理"

        for part in parts:
            if b'name="file"' in part:
                header_end = part.find(b"\r\n\r\n")
                header = part[:header_end].decode(errors="replace")
                file_name = ""
                for seg in header.split(";"):
                    seg = seg.strip()
                    if seg.startswith('filename="'):
                        # Extract just the quoted filename; CRLFs and further
                        # headers (e.g. Content-Type) may follow on the same line.
                        rest = seg[len('filename="'):]
                        file_name = rest.split('"', 1)[0]
                file_data = part[header_end + 4:].rstrip(b"\r\n--")
                if file_name and file_data:
                    files.append((file_name, file_data))
            elif b'name="mode"' in part:
                header_end = part.find(b"\r\n\r\n")
                mode = part[header_end + 4:].rstrip(b"\r\n--").decode()

        if not files:
            self._json_response({"ok": False, "message": "未收到文件"})
            return

        # Local files always have transcribe=True (no download step). The mode
        # picks summarize / illustrate; '图文对照' opts into keyframe extraction.
        opts = self._options_for_mode(mode)
        summarize = bool(opts.get("summarize"))
        transcribe = True  # local file → always transcribe
        extra = {k: v for k, v in opts.items()
                 if k in ("illustrate", "illustrate_mode")}

        # Pre-warm LM Studio if summarization will be needed
        if summarize:
            from .utils.lm_studio import warm_up_async
            warm_up_async(self.config.summarizer.api_base, self.config.summarizer.model)

        results = []
        for file_name, file_data in files:
            results.append(self._submit_one_file(
                file_name, file_data, transcribe, summarize,
                extra_options=extra or None))

        self._json_response({"ok": True, "message": " | ".join(results)})

    def _submit_one_file(self, file_name: str, file_data: bytes, transcribe: bool,
                         summarize: bool, extra_options: Optional[dict] = None) -> str:
        """Save one uploaded file and create its task. Returns a status string.

        ``extra_options`` is merged into the task's options JSON — used by the
        图文对照 page to set ``illustrate`` / ``illustrate_mode``."""
        # Save to temp file. Prefix with a counter to avoid collisions when the
        # same filename is re-uploaded (the URL-based dedup in add_task handles
        # re-running a *finished* task, but a fresh temp path keeps in-flight
        # uploads from clobbering each other).
        uploads_dir = self.config.archive.root_path / ".tmp" / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = uploads_dir / file_name
        tmp_path.write_bytes(file_data)

        # Decide platform by extension
        ext = Path(file_name).suffix.lower()
        is_document = ext in (".pdf", ".docx", ".doc", ".txt", ".md", ".markdown")
        platform_label = "document" if is_document else "local"

        # Create task
        task_options = {"transcribe": transcribe, "summarize": summarize}
        if extra_options:
            task_options.update(extra_options)
        task = self.db.add_task(
            url=f"file://{tmp_path}",
            platform=platform_label,
            source="web",
            options=json.dumps(task_options),
        )

        if task is None:
            return f"已在队列中: {file_name}"

        # Document files: hand off to daemon (ConvertHandler will process when polled)
        if is_document:
            return f"文档已提交: {file_name} (任务 #{task.id})，daemon 将解析为 Markdown"

        # Audio/video files: still archive immediately so the daemon resumes transcribe→summarize
        try:
            archiver = Archiver(self.config.archive)
            from .models import VideoInfo
            video_info = VideoInfo(task_id=task.id, title=Path(file_name).stem, author="本地文件", duration=0)
            archive_dir = archiver.prepare_dir(video_info, "local")
            ext = Path(file_name).suffix.lower()
            is_audio = ext in (".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg", ".wma")

            if is_audio:
                dest = archive_dir / f"audio{ext}"
                shutil.copy2(str(tmp_path), str(dest))
                audio_path, video_path = str(dest), None
            else:
                dest = archive_dir / f"video{ext}"
                shutil.copy2(str(tmp_path), str(dest))
                video_path, audio_path = str(dest), None
                audio_dest = archive_dir / "audio.mp3"
                subprocess.run(
                    ["ffmpeg", "-i", str(dest), "-vn", "-acodec", "libmp3lame",
                     "-q:a", "2", "-y", str(audio_dest)],
                    capture_output=True, timeout=600)
                if audio_dest.exists():
                    audio_path = str(audio_dest)

            duration = 0
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(dest)],
                    capture_output=True, text=True, timeout=30)
                duration = int(float(probe.stdout.strip()))
            except Exception:
                pass

            self.db.add_video(
                task_id=task.id, title=video_info.title, author=video_info.author,
                duration=duration, video_path=video_path, audio_path=audio_path,
                archive_dir=str(archive_dir))

            tmp_path.unlink(missing_ok=True)
            return f"文件已提交: {file_name} (任务 #{task.id})"

        except Exception as e:
            self.db.update_task_status(task.id, TaskStatus.FAILED, str(e))
            return f"文件处理失败: {file_name} ({e})"

    @staticmethod
    def _platform_label(platform: str, url: str) -> str:
        """Map (platform, url) → human-readable label. Backend computes this
        so the UI doesn't need to duplicate URL-detection logic. Always returns
        a non-empty string."""
        u = (url or "").lower()
        # Specific site overrides win over generic platform categories. For
        # local files (no http URL) we fall through to the platform itself.
        if "mp.weixin.qq.com" in u:
            return "微信公众号"
        if "weixin.qq.com/sph/" in u or "channels.weixin.qq.com" in u:
            return "视频号"
        if "zhihu.com" in u:
            return "知乎"
        if "xiaohongshu.com" in u or "xhslink.com" in u:
            return "小红书"
        if "github.com" in u:
            return "GitHub"
        if "x.com" in u or "twitter.com" in u:
            return "X"
        if "youtu.be" in u or "youtube.com" in u:
            return "YouTube"
        if "bilibili.com" in u or "b23.tv" in u:
            return "B站"
        if "douyin.com" in u:
            return "抖音"
        if "tiktok.com" in u:
            return "TikTok"
        # Fall back to the broad platform category
        fallback = {
            "article": "📝 文章", "document": "📄 文档",
            "local": "📁 本地", "wechat": "视频号",
        }
        return fallback.get(platform, platform or "其他")

    def _get_tasks(self, body):
        rows = self.db.conn.execute(
            """SELECT t.id, t.url, t.platform, t.status, t.options,
                      v.title, t.created_at, t.error_message
               FROM tasks t LEFT JOIN videos v ON v.task_id = t.id
               ORDER BY t.id DESC LIMIT 50"""
        ).fetchall()

        icons = {"pending": "⏳", "downloading": "📥", "transcribing": "🎙️",
                 "summarizing": "🤖", "archiving": "📦", "done": "✅", "failed": "❌",
                 "awaiting_manual": "🖐️"}

        tasks = []
        for row in rows:
            title = row["title"] or row["url"][:50]
            if len(title) > 45:
                title = title[:45] + "..."

            opts = {}
            try:
                opts = json.loads(row["options"] or "{}")
            except Exception:
                pass
            platform = row["platform"] or ""
            is_local = platform == "local"
            is_content = platform in ("article", "document")
            transcribe = opts.get("transcribe", True)
            summarize = opts.get("summarize", True)
            if is_content:
                mode = "解析+总结" if summarize else "仅解析"
            elif is_local:
                mode = "转录+总结" if summarize else "仅转录"
            else:
                mode = "完整"
                if not transcribe:
                    mode = "仅下载"
                elif not summarize:
                    mode = "下载+字幕"

            tasks.append({
                "id": row["id"],
                "url": row["url"],
                "status": row["status"],
                "status_icon": icons.get(row["status"], "❓"),
                "title": title,
                "platform": row["platform"] or "",
                "platform_label": self._platform_label(row["platform"] or "", row["url"] or ""),
                "mode": mode,
                "created_at": (row["created_at"] or "")[:16],
                "error": row["error_message"] or "",
            })

        return {"ok": True, "tasks": tasks}

    def _retry_failed(self, body):
        cursor = self.db.conn.execute(
            "UPDATE tasks SET status = 'pending', error_message = NULL WHERE status = 'failed'"
        )
        self.db.conn.commit()
        count = cursor.rowcount
        return {"ok": count > 0, "message": f"重置了 {count} 个失败任务" if count else "没有失败任务"}

    def _delete_task(self, body):
        task_id = body.get("id")
        if not task_id:
            return {"ok": False, "message": "缺少任务 ID"}
        self.db.conn.execute("DELETE FROM summaries WHERE video_id IN (SELECT id FROM videos WHERE task_id = ?)", (task_id,))
        self.db.conn.execute("DELETE FROM transcripts WHERE video_id IN (SELECT id FROM videos WHERE task_id = ?)", (task_id,))
        self.db.conn.execute("DELETE FROM videos WHERE task_id = ?", (task_id,))
        self.db.conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        self.db.conn.commit()
        return {"ok": True, "message": f"已删除任务 #{task_id}"}

    def _get_archive(self, body):
        archive_root = self.config.archive.root_path / "videos"
        if not archive_root.exists():
            return {"ok": True, "items": []}

        # Build {archive_dir → (source_url, platform)} from the DB so we can
        # show the original link in the archive list (video metadata.json
        # doesn't store the request URL).
        url_map: dict[str, tuple[str, str]] = {}
        try:
            rows = self.db.conn.execute(
                """SELECT v.archive_dir, t.url, t.platform
                     FROM videos v JOIN tasks t ON t.id = v.task_id"""
            ).fetchall()
            for row in rows:
                if row["archive_dir"]:
                    url_map[row["archive_dir"]] = (
                        row["url"] or "", row["platform"] or "",
                    )
        except Exception:
            pass

        items = []
        for d in archive_root.iterdir():
            if not d.is_dir():
                continue
            title = d.name
            preview = ""
            created_at = ""
            duration_str = ""
            source_url = ""
            platform = ""
            meta_file = d / "metadata.json"
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text())
                    title = meta.get("title", d.name)
                    created_at = meta.get("archived_at", meta.get("created_at", ""))[:16]
                    source_url = meta.get("source_url", "") or ""
                    platform = meta.get("platform", "") or ""
                    dur = meta.get("duration", 0)
                    if dur:
                        mins, secs = divmod(int(dur), 60)
                        duration_str = f"{mins}:{secs:02d}"
                except Exception:
                    pass
            if not created_at:
                # Fallback: use directory modification time
                import time
                mtime = d.stat().st_mtime
                created_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            # Fill in source_url / platform from DB if metadata didn't have it
            if not source_url or not platform:
                db_url, db_plat = url_map.get(str(d), ("", ""))
                source_url = source_url or db_url
                platform = platform or db_plat
            # Strip file:// prefix for cleaner display of uploaded files
            if source_url.startswith("file://"):
                source_url = source_url[len("file://"):]
            summary_file = d / "summary.md"
            if summary_file.exists():
                try:
                    preview = summary_file.read_text()[:80] + "..."
                except Exception:
                    pass
            total_size = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
            items.append({
                "title": title,
                "size": f"{total_size / 1024 / 1024:.1f} MB",
                "preview": preview,
                "path": str(d),
                "created_at": created_at,
                "duration": duration_str,
                "source_url": source_url,
                "platform": platform,
                "platform_label": self._platform_label(platform, source_url),
                "_sort_key": created_at,  # used only for sorting; not exposed in UI
            })

        # Sort newest first, by archived_at (created_at as fallback)
        items.sort(key=lambda x: x.get("_sort_key") or "", reverse=True)
        for item in items:
            item.pop("_sort_key", None)
        return {"ok": True, "items": items}

    def _ytdlp_version(self, body):
        try:
            import sys
            ytdlp = str(Path(sys.executable).parent / "yt-dlp")
            result = subprocess.run([ytdlp, "--version"], capture_output=True, text=True, timeout=5)
            return {"ok": True, "version": result.stdout.strip()}
        except Exception as e:
            return {"ok": False, "version": "", "message": str(e)}

    def _upgrade_ytdlp(self, body):
        try:
            import sys
            venv_dir = str(Path(sys.executable).parent.parent)  # .venv/
            project_dir = str(Path(sys.executable).parent.parent.parent)  # project root
            uv = "/opt/homebrew/bin/uv"
            result = subprocess.run(
                [uv, "pip", "install", "--upgrade", "yt-dlp"],
                capture_output=True, text=True, timeout=120,
                cwd=project_dir,
                env={**__import__("os").environ, "VIRTUAL_ENV": venv_dir}
            )
            if result.returncode == 0:
                ytdlp = str(Path(sys.executable).parent / "yt-dlp")
                ver = subprocess.run([ytdlp, "--version"], capture_output=True, text=True).stdout.strip()
                return {"ok": True, "message": f"✅ 升级成功！当前版本: {ver}", "version": ver}
            else:
                return {"ok": False, "message": f"❌ 升级失败: {result.stderr[:200]}"}
        except Exception as e:
            return {"ok": False, "message": f"❌ 出错: {e}"}

    def _get_pending_wechat(self, body):
        """Get WeChat tasks parked as AWAITING_MANUAL after auto-fetch failed."""
        rows = self.db.conn.execute(
            "SELECT id, url, created_at FROM tasks "
            "WHERE platform = 'wechat' AND status = 'awaiting_manual' "
            "ORDER BY id ASC"
        ).fetchall()
        tasks = [{"id": r["id"], "url": r["url"],
                  "created_at": (r["created_at"] or "")[:16]} for r in rows]
        return {"ok": True, "tasks": tasks}

    def _retry_wechat_task(self, body):
        """Reset an AWAITING_MANUAL/FAILED WeChat task back to pending so daemon retries."""
        task_id = body.get("id")
        if not task_id:
            return {"ok": False, "message": "缺少任务 ID"}
        from .models import TaskStatus
        self.db.update_task_status(task_id, TaskStatus.PENDING, error_message=None)
        return {"ok": True, "message": f"任务 #{task_id} 已重置为待处理，将被自动重试"}

    def _process_wechat_task(self, body):
        """User clicked '手动处理' — force manual mode (proxy + browser + wait)."""
        task_id = body.get("id")
        if not task_id:
            return {"ok": False, "message": "缺少任务 ID"}

        row = self.db.conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND platform = 'wechat'",
            (task_id,)
        ).fetchone()
        if not row:
            return {"ok": False, "message": "任务不存在"}
        if row["status"] not in ("awaiting_manual", "pending", "failed"):
            return {"ok": False, "message": f"任务当前状态: {row['status']}，无法手动处理"}

        import threading
        from .pipeline.runner import PipelineRunner
        from .models import TaskStatus

        task = self.db._row_to_task(row)

        def run():
            runner = PipelineRunner(self.config, self.db)
            # Bypass runner.process_task auto path — call wechat downloader directly in manual_only mode
            try:
                from .pipeline.wechat_downloader import WeChatDownloader
                tmp_dir = self.config.archive.root_path / ".tmp" / str(task.id)
                tmp_dir.mkdir(parents=True, exist_ok=True)
                self.db.update_task_status(task.id, TaskStatus.DOWNLOADING)
                wechat_dl = WeChatDownloader(tmp_dir)
                video_info = wechat_dl.download(
                    task.url, task.id,
                    feishu_chat_id=task.feishu_chat_id,
                    feishu_config=self.config.feishu,
                    manual_only=True,
                )
                # Re-run rest of pipeline by reusing process_task: reset to pending and let it run
                # the downloaded file is already on disk → the smart-resume in process_task
                # will skip download and continue transcribe/summarize.
                from .pipeline.archiver import VideoArchiver
                archiver = VideoArchiver(self.config.archive.root_path)
                archive_dir = archiver.prepare_dir(video_info, task.platform)
                video_info.archive_dir = str(archive_dir)
                runner._move_files(tmp_dir, archive_dir, video_info)
                self.db.add_video(
                    task_id=task.id,
                    title=video_info.title, description=video_info.description,
                    author=video_info.author, channel_url=video_info.channel_url,
                    duration=video_info.duration, upload_date=video_info.upload_date,
                    thumbnail_url=video_info.thumbnail_url, tags=video_info.tags,
                    video_path=video_info.video_path, audio_path=video_info.audio_path,
                    archive_dir=str(archive_dir),
                )
                # Reset to pending so the daemon picks up transcribe/summarize via resume
                self.db.update_task_status(task.id, TaskStatus.PENDING)
            except Exception as e:
                import logging
                logging.getLogger("vellumvault").error(f"[{task.id}] 手动处理失败: {e}", exc_info=True)
                self.db.update_task_status(task.id, TaskStatus.FAILED, error_message=str(e))

        t = threading.Thread(target=run, daemon=True)
        t.start()

        return {"ok": True, "message": f"任务 #{task_id} 已开始手动处理。系统代理已开启，请在 Mac 浏览器登录视频号网页版后播放该视频。"}

    def _open_folder(self, body):
        path = body.get("path", "")
        if path and Path(path).exists():
            subprocess.Popen(["open", path])
            return {"ok": True, "message": "已打开文件夹"}
        return {"ok": False, "message": "路径不存在"}

    # ── 图文对照 (separate page) ──────────────────────────────────────────────

    def _serve_file(self):
        """Serve a static file, restricted to the archive root (anti-traversal).
        Lets illustrated.md's ./keyframes/*.jpg render in the browser."""
        import mimetypes
        qs = parse_qs(urlparse(self.path).query)
        raw = qs.get("path", [""])[0]
        root = self.config.archive.root_path.resolve()
        try:
            target = Path(raw).resolve()
        except Exception:
            target = None
        if not raw or target is None or not (target == root or root in target.parents):
            self.send_response(403)
            self.end_headers()
            return
        if not target.is_file():
            self.send_response(404)
            self.end_headers()
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    _MEDIA_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".webm",
                   ".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg", ".wma")
    _DOC_EXTS = (".pdf", ".docx", ".doc", ".txt", ".md", ".markdown")

    @staticmethod
    def _options_for_mode(mode: str) -> dict:
        """Map a UI mode label → task options. '图文对照' opts into keyframe
        extraction; the rest are the existing transcribe/summarize combos."""
        if mode in ("图文对照", "图文"):
            return {"transcribe": True, "summarize": False,
                    "illustrate": True, "illustrate_mode": "auto"}
        if mode in ("只下载", "仅转录"):
            return {"transcribe": mode == "仅转录", "summarize": False}
        if mode in ("下载+字幕",):
            return {"transcribe": True, "summarize": False}
        # 完整处理 / 转录+总结 / default
        return {"transcribe": True, "summarize": True}

    def _submit_path(self, body):
        """Enqueue a file already on the server's disk by path — works for any
        task type (video/audio → pipeline, document → ConvertHandler). Avoids
        pushing large files through the browser; the web UI runs locally."""
        raw = (body.get("path") or "").strip().strip('"').strip("'")
        mode = body.get("mode", "完整处理")
        if not raw:
            return {"ok": False, "message": "请输入本地文件路径"}
        src = Path(raw).expanduser()
        if not src.is_file():
            return {"ok": False, "message": f"文件不存在: {src}"}
        ext = src.suffix.lower()
        options = self._options_for_mode(mode)

        if ext in self._DOC_EXTS:
            # Documents are read in place by ConvertHandler; no copy/illustrate.
            options.pop("illustrate", None)
            options.pop("illustrate_mode", None)
            task = self.db.add_task(
                url=f"file://{src}", platform="document", source="web",
                options=json.dumps(options))
            if task is None:
                return {"ok": False, "message": f"已在队列中: {src.name}"}
            return {"ok": True, "message": f"文档已提交: {src.name} (任务 #{task.id})"}

        if ext not in self._MEDIA_EXTS:
            return {"ok": False, "message": f"不支持的文件类型: {ext}"}

        # Local media → always transcribe (no download step).
        options["transcribe"] = True
        task = self.db.add_task(
            url=f"file://{src}", platform="local", source="web",
            options=json.dumps(options))
        if task is None:
            return {"ok": False, "message": f"已在队列中: {src.name}"}
        # Guard as DOWNLOADING so the daemon won't grab it while we copy the file
        # + extract audio in the background; flipped to PENDING when ready.
        self.db.update_task_status(task.id, TaskStatus.DOWNLOADING)
        threading.Thread(
            target=self._prepare_local_video, args=(task.id, src), daemon=True
        ).start()
        return {"ok": True, "message": f"任务 #{task.id} 已创建（{src.name} 准备中…）"}

    def _prepare_local_video(self, task_id: int, src: Path):
        """Copy a local media file into its archive dir, extract audio, record the
        video row, then release the task to the daemon. Runs in a background
        thread so a large copy doesn't block the HTTP server."""
        try:
            archiver = Archiver(self.config.archive)
            from .models import VideoInfo
            vi = VideoInfo(task_id=task_id, title=src.stem, author="本地文件", duration=0)
            archive_dir = archiver.prepare_dir(vi, "local")
            ext = src.suffix.lower()
            is_audio = ext in (".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg", ".wma")
            if is_audio:
                dest = archive_dir / f"audio{ext}"
                shutil.copy2(str(src), str(dest))
                video_path, audio_path = None, str(dest)
            else:
                dest = archive_dir / f"video{ext}"
                shutil.copy2(str(src), str(dest))
                video_path, audio_path = str(dest), None
                audio_dest = archive_dir / "audio.mp3"
                subprocess.run(
                    ["ffmpeg", "-i", str(dest), "-vn", "-acodec", "libmp3lame",
                     "-q:a", "2", "-y", str(audio_dest)],
                    capture_output=True, timeout=1800)
                if audio_dest.exists():
                    audio_path = str(audio_dest)
            duration = 0
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(dest)],
                    capture_output=True, text=True, timeout=30)
                duration = int(float(probe.stdout.strip()))
            except Exception:
                pass
            self.db.add_video(
                task_id=task_id, title=vi.title, author=vi.author, duration=duration,
                video_path=video_path, audio_path=audio_path, archive_dir=str(archive_dir))
            self.db.update_task_status(task_id, TaskStatus.PENDING)  # release to daemon
        except Exception as e:
            get_logger().error(f"[{task_id}] local prepare failed: {e}", exc_info=True)
            self.db.update_task_status(task_id, TaskStatus.FAILED, error_message=str(e))

    def _get_summary(self, body):
        path = body.get("path", "")
        archive_dir = Path(path)

        # 图文文稿优先：article.md（精修图文）→ illustrated.md（原始）。These embed
        # images, so rewrite ./keyframes & ./images refs to the /files endpoint
        # and flag the response as rich markdown for the front-end renderer.
        for name in ("article.md", "illustrated.md"):
            f = archive_dir / name
            if f.exists():
                text = self._rewrite_local_images(f.read_text(), archive_dir)
                return {"ok": True, "content": text, "rich": True}

        summary_file = archive_dir / "summary.md"
        if summary_file.exists():
            return {"ok": True, "content": summary_file.read_text()}

        transcript_file = archive_dir / "transcript.txt"
        if transcript_file.exists():
            content = transcript_file.read_text()
            return {"ok": True, "content": f"📝 转录文本（无AI摘要）\n\n{content[:3000]}"}

        return {"ok": True, "content": "仅下载模式，无摘要"}

    @staticmethod
    def _rewrite_local_images(text: str, archive_dir: Path) -> str:
        """Rewrite relative ./keyframes/* and ./images/* image refs to absolute
        /files?path= URLs so the browser can load them."""
        import re as _re

        def _abs(m):
            rel = m.group(1)
            target = (archive_dir / rel[2:]).resolve()  # strip leading "./"
            return f"![](/files?path={quote(str(target))})"

        return _re.sub(r"!\[\]\((\.\/(?:keyframes|images)\/[^)]+)\)", _abs, text)

    def _health_check(self, body):
        """Run a series of health checks. Each returns:
           {name, level: 'ok'|'warn'|'err', message, hint?}
        """
        import shutil, socket as _socket
        checks = []

        # 1) Daemon 进程是否在跑（必要）
        try:
            r = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5)
            if "com.vellumvault.daemon" in r.stdout:
                # 解析 PID
                pid_line = [l for l in r.stdout.splitlines() if "com.vellumvault.daemon" in l]
                pid = pid_line[0].split()[0] if pid_line else "?"
                if pid != "-" and pid != "?":
                    checks.append({"name": "后台处理服务", "level": "ok",
                                   "message": f"运行中（PID {pid}），会自动处理你提交的任务"})
                else:
                    checks.append({"name": "后台处理服务", "level": "err",
                                   "message": "已注册但未在运行（PID 为空），任务无法被处理",
                                   "hint": "终端执行：launchctl start com.vellumvault.daemon"})
            else:
                checks.append({"name": "后台处理服务", "level": "err",
                               "message": "未注册到 launchd，任务无法被处理",
                               "hint": "重装 LaunchAgent：launchctl load ~/Library/LaunchAgents/com.vellumvault.daemon.plist"})
        except Exception as e:
            checks.append({"name": "后台处理服务", "level": "warn",
                           "message": f"无法检测：{e}"})

        # 2) 数据库可读写
        try:
            self.db.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
            checks.append({"name": "数据库", "level": "ok",
                           "message": "正常（任务、视频记录都存在这里）"})
        except Exception as e:
            checks.append({"name": "数据库", "level": "err",
                           "message": f"读取失败：{e}",
                           "hint": "检查 ~/VideoArchive/db/archive.db 是否存在或损坏"})

        # 3) LM Studio (本地 AI 总结)
        api_base = (self.config.summarizer.api_base or "").rstrip("/")
        try:
            r = subprocess.run(
                ["curl", "-fsS", "--max-time", "3", f"{api_base}/models"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0 and r.stdout:
                data = json.loads(r.stdout)
                models = [m.get("id", "?") for m in data.get("data", [])]
                if models:
                    checks.append({"name": "本地 AI（LM Studio）", "level": "ok",
                                   "message": f"已加载模型：{', '.join(models[:3])}"})
                else:
                    checks.append({"name": "本地 AI（LM Studio）", "level": "warn",
                                   "message": "服务在跑但没有加载模型，无法生成 AI 总结",
                                   "hint": "在 LM Studio 里加载一个模型，或交给系统自动唤醒"})
            else:
                checks.append({"name": "本地 AI（LM Studio）", "level": "warn",
                               "message": "未运行 — 提交任务时系统会自动唤醒它",
                               "hint": f"若长期无法自动唤醒，手动打开 LM Studio 应用"})
        except Exception as e:
            checks.append({"name": "本地 AI（LM Studio）", "level": "warn",
                           "message": f"检测失败：{e}"})

        # 4) yt-dlp + ffmpeg 命令存在
        for cmd_name, cmd_path, label, ver_flag in [
            ("yt-dlp", str(Path(sys.executable).parent / "yt-dlp"), "视频下载器（yt-dlp）", "--version"),
            ("ffmpeg", shutil.which("ffmpeg") or "ffmpeg", "音视频处理（ffmpeg）", "-version"),
        ]:
            try:
                r = subprocess.run([cmd_path, ver_flag], capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    ver = (r.stdout.splitlines()[0] if r.stdout else "").strip()[:60]
                    checks.append({"name": label, "level": "ok",
                                   "message": f"已安装 — {ver}"})
                else:
                    checks.append({"name": label, "level": "err",
                                   "message": f"已找到但无法运行 (exit {r.returncode})"})
            except FileNotFoundError:
                checks.append({"name": label, "level": "err",
                               "message": "未安装",
                               "hint": f"brew install {cmd_name}" if cmd_name == "ffmpeg" else "pip install yt-dlp"})
            except Exception as e:
                checks.append({"name": label, "level": "warn", "message": f"检测失败：{e}"})

        # 5) 飞书（如果配了）— 网络抖动重试一次
        feishu = self.config.feishu
        if feishu and feishu.app_id and feishu.app_secret:
            from .feishu.client import FeishuClient
            import time as _time
            last_err = None
            for attempt in range(3):
                if attempt > 0:
                    _time.sleep(0.5)
                try:
                    client = FeishuClient(feishu.app_id, feishu.app_secret)
                    token = client._get_token()
                    client.close()
                    if token:
                        last_err = None
                        break
                    last_err = "拿不到 token"
                except Exception as e:
                    last_err = str(e)
            if last_err is None:
                checks.append({"name": "飞书机器人", "level": "ok",
                               "message": "已配置且可正常通信（用于消息触发任务）"})
            else:
                checks.append({"name": "飞书机器人", "level": "warn",
                               "message": f"通信异常：{last_err[:100]}",
                               "hint": "可能是网络瞬时抖动或密钥失效；不影响本地提交任务，下一轮轮询会自动恢复"})
        else:
            checks.append({"name": "飞书机器人", "level": "ok",
                           "message": "未配置（如不需要消息触发可忽略）"})

        # 6) 视频号 sph 解析 API — 直连 → 失败再走本地代理（与 wechat_downloader 一致）
        from .pipeline.wechat_downloader import _detect_local_proxy
        def _probe_sph(via_proxy: str = None) -> tuple[bool, str]:
            cmd = ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                   "--max-time", "10"]
            if via_proxy:
                cmd.extend(["-x", via_proxy])
            cmd.append("https://sph.litao.workers.dev/")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
                code = r.stdout.strip()
                return code.startswith(("2", "3", "4")), code or "no-response"
            except Exception as e:
                return False, str(e)[:80]

        ok_direct, code_direct = _probe_sph()
        if ok_direct:
            checks.append({"name": "视频号解析服务", "level": "ok",
                           "message": "可直连（视频号链接将自动下载）"})
        else:
            local_proxy = _detect_local_proxy()
            if local_proxy:
                ok_proxy, code_proxy = _probe_sph(via_proxy=local_proxy)
                if ok_proxy:
                    checks.append({"name": "视频号解析服务", "level": "ok",
                                   "message": f"经本地代理 {local_proxy} 可达（视频号链接将自动下载）"})
                else:
                    checks.append({"name": "视频号解析服务", "level": "warn",
                                   "message": f"直连失败（{code_direct}）且代理 {local_proxy} 也失败（{code_proxy}）",
                                   "hint": "检查 Shadowrocket/Clash 是否能正常上网；视频号任务会挂为 awaiting_manual"})
            else:
                checks.append({"name": "视频号解析服务", "level": "warn",
                               "message": f"直连失败（{code_direct}），且未检测到本地代理",
                               "hint": "打开 Shadowrocket/Clash 等代理工具，系统会自动切换；否则视频号任务会挂为 awaiting_manual"})

        # 7) 下载代理（如果配了）
        proxy = getattr(self.config.downloader, "proxy", "") or ""
        if proxy:
            try:
                host_port = proxy.replace("http://", "").replace("https://", "").split("/")[0]
                host, port = host_port.split(":")
                with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
                    s.settimeout(2)
                    s.connect((host, int(port)))
                checks.append({"name": "下载代理", "level": "ok",
                               "message": f"已连通 {proxy}（用于下载 YouTube/X/TikTok）"})
            except Exception:
                checks.append({"name": "下载代理", "level": "warn",
                               "message": f"配置了 {proxy} 但连不上",
                               "hint": "打开 Shadowrocket/Clash 等代理应用；不影响国内平台（B站/抖音/视频号）"})
        else:
            checks.append({"name": "下载代理", "level": "warn",
                           "message": "未配置 — YouTube/X/TikTok 在国内将无法下载",
                           "hint": "在 config.yaml 设置 download.proxy"})

        # 8) 磁盘空间
        try:
            root = str(self.config.archive.root_path)
            total, used, free = shutil.disk_usage(root)
            free_gb = free / 1024**3
            used_pct = used / total * 100
            if free_gb < 5:
                checks.append({"name": "存档目录磁盘", "level": "err",
                               "message": f"剩余 {free_gb:.1f} GB（已用 {used_pct:.0f}%）— 几乎写满，下载会失败",
                               "hint": f"清理 {root} 或移动到其他磁盘"})
            elif free_gb < 20:
                checks.append({"name": "存档目录磁盘", "level": "warn",
                               "message": f"剩余 {free_gb:.1f} GB（已用 {used_pct:.0f}%）"})
            else:
                checks.append({"name": "存档目录磁盘", "level": "ok",
                               "message": f"剩余 {free_gb:.1f} GB（已用 {used_pct:.0f}%）"})
        except Exception as e:
            checks.append({"name": "存档目录磁盘", "level": "warn", "message": f"检测失败：{e}"})

        # 9) 任务概览
        try:
            rows = self.db.conn.execute(
                "SELECT status, COUNT(*) as c FROM tasks GROUP BY status"
            ).fetchall()
            counts = {r["status"]: r["c"] for r in rows}
            parts = []
            if counts.get("pending"): parts.append(f"⏳ 等待 {counts['pending']}")
            if counts.get("downloading") or counts.get("transcribing") or counts.get("summarizing"):
                running = sum(counts.get(s, 0) for s in ("downloading", "transcribing", "summarizing", "archiving"))
                parts.append(f"🔄 处理中 {running}")
            if counts.get("awaiting_manual"): parts.append(f"🖐️ 待手动 {counts['awaiting_manual']}")
            if counts.get("failed"): parts.append(f"❌ 失败 {counts['failed']}")
            if counts.get("done"): parts.append(f"✅ 完成 {counts['done']}")
            level = "warn" if counts.get("failed", 0) > 5 else "ok"
            msg = "、".join(parts) if parts else "暂无任务"
            checks.append({"name": "任务概览", "level": level, "message": msg})
        except Exception as e:
            checks.append({"name": "任务概览", "level": "warn", "message": f"统计失败：{e}"})

        # 10) Markdown 转换模块（URL/PDF → MD）
        md_libs = {
            "trafilatura": "通用网页正文提取",
            "pymupdf4llm": "PDF 转 Markdown",
            "mammoth": "DOCX 转 Markdown",
            "markitdown": "旧 DOC 格式（legacy）",
            "readability": "网页可读性后备",
            "markdownify": "HTML → Markdown",
        }
        missing = []
        for mod, _ in md_libs.items():
            try:
                __import__(mod)
            except ImportError:
                missing.append(mod)
        if not missing:
            checks.append({"name": "Markdown 转换模块", "level": "ok",
                           "message": "已安装（文章/文档 → Markdown 全部可用）"})
        elif len(missing) < len(md_libs):
            checks.append({"name": "Markdown 转换模块", "level": "warn",
                           "message": f"部分可用，缺：{', '.join(missing)}",
                           "hint": "运行 uv pip install -e . 重新安装项目依赖"})
        else:
            checks.append({"name": "Markdown 转换模块", "level": "err",
                           "message": "未安装任何转换库，文章/文档功能不可用",
                           "hint": "运行 uv pip install -e ."})

        # 11) Web 服务自身
        checks.append({"name": "Web 界面", "level": "ok",
                       "message": "你能看到这个报告，说明它在正常工作 :)"})

        return {"ok": True, "checks": checks}


def launch(config_path: str = None, share: bool = False):
    """Launch the web UI."""
    config = load_config(config_path) if config_path else load_config()
    log_dir = config.archive.root_path / "logs"
    setup_logger(config.logging.level, log_dir)

    db_path = config.archive.root_path / "db" / "archive.db"
    db = Database(db_path)

    Handler.db = db
    Handler.config = config

    server = HTTPServer(("0.0.0.0", 7860), Handler)

    # Get local and Tailscale IPs for display
    import socket
    local_ip = socket.gethostbyname(socket.gethostname())
    tailscale_ip = ""
    try:
        import subprocess
        result = subprocess.run(["tailscale", "ip", "-4"],
                                capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            tailscale_ip = result.stdout.strip()
    except Exception:
        pass

    print(f"\n  🎬 VellumVault Web UI")
    print(f"  本机访问:     http://127.0.0.1:7860")
    print(f"  局域网访问:   http://{local_ip}:7860")
    if tailscale_ip:
        print(f"  Tailscale:   http://{tailscale_ip}:7860")
    public_url = os.getenv("VAULT_PUBLIC_URL", "")
    if public_url:
        print(f"  公网访问:     {public_url}")
    print()

    import webbrowser
    webbrowser.open("http://127.0.0.1:7860")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()
        db.close()
