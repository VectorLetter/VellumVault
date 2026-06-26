"""
Vision-LLM-powered PDF extraction.

Renders each PDF page to a PNG, then asks a local vision model (qwen3-vl etc.
via LM Studio's OpenAI-compatible API) to transcribe the page as Markdown.

Modes:
  - force: run every page through the VL model (highest quality, slowest)
  - auto:  only run pages whose pymupdf4llm text length is below a threshold
           (typically scanned / slide-style pages)

Calls the model in parallel up to `concurrency` requests. LM Studio batches them
fine for non-GPU constrained setups; tune down if your machine struggles.
"""
from __future__ import annotations

import base64
import concurrent.futures as cf
import os
import re
import sys
from pathlib import Path

import httpx
import pymupdf  # PyMuPDF, comes with pymupdf4llm

DEFAULT_PROMPT = (
    "你是一个文档转 Markdown 助手。请把这一页 PDF 的内容完整转写成 Markdown：\n"
    "- 保留标题层级（用 # / ## / ### 表示）\n"
    "- 表格用 Markdown table 语法，表头和分隔行的列数必须一致\n"
    "- 列表用 - 或数字\n"
    '- 图表中的数字必须尽力读出（柱状图上方/旁边的百分比、饼图的数字等），宁可读错也不要写"看不清"\n'
    '- 实在无法辨认的数据才写"（图中数据不清晰）"\n'
    "- 不要输出页眉、页脚、页码\n"
    "- 不要做总结、不要发表评论，只转写本页内容\n"
    "- 直接输出 Markdown，不要套 ```markdown 代码块\n"
)


PPT_PROMPT = """你正在把一页 **PPT 风格的报告 PDF** 转写成 Markdown。

## 标题层级规则（最重要）

- 页面上最大的标题用 `#`（H1）
- 如果页面有"PART1 / PART2 / PART3"之类的章节大标题，它是 `#`（H1）
- 章节大标题下的小节标题用 `##`
- 小节下的子标题用 `###`
- 表格和数据分区的标题用 `###` 或 `####`

## 数据图表规则（必须读数字）

**柱状图 / 饼图 / 条形图上的数字必须读出来。** 仔细看图上标注的百分比、数值。

- 柱状图：每根柱子上方或旁边通常标注了数字（如 69%、31%），**必须逐个读出并写入表格**
- 饼图：每个扇区标注了百分比，必须全部读出
- 条形图：每个条的末端有数字，必须读出
- 堆叠图 / 分组图：每个分段都有数字，全部读出
- 数据表格：完整转写所有行列，**表头列数和分隔行列数必须一致**

**宁可读错一个数字，也不要写"（图中数据不清晰）"。** 只有在完全无法辨认时才用此标记。如果能看到大概范围（比如"大约30-40%"），就写最可能的值。

### 对齐规则

不要从左到右扫描数据点。**先把横轴标签写下来，然后对每个标签查找它正上方/下方的数据点**。

如果某一列正下方没数字，就写"（无数据）"，**绝不要把相邻列的数字挪过来填**。

## 矩阵 / 四象限图规则

如果看到 **2×2 矩阵**（如 KANO 矩阵、波士顿矩阵、优先级矩阵）：

**不要用表格**，用嵌套列表：

```
#### 第一象限（期望特性）：Better高，Worse高
说明文字...

#### 第二象限（魅力特性）：Better高，Worse低
说明文字...

#### 第三象限（无差异特性）：Better低，Worse低
说明文字...

#### 第四象限（必备特性）：Better低，Worse高
说明文字...
```

## 分组归属图规则

如果版面上有【列标签】和【行元素】，元素的水平位置表示它属于哪一列。用 Markdown 表格保留列对齐。

## 流程图带痛点标签

**痛点必须归属到正上方的流程节点**。用嵌套列表表示从属关系。

## 其他规则

核心原则：【提炼信息】而不是【描述视觉】。

**按页面类型采用不同策略：**

1. **封面 / 章节页**：写出标题（用 #），副标题/作者/日期。不要描述配图。
2. **目录页**：`## 目录` 加列表。
3. **结论页 / 要点页**：`## 标题` 加列表，保留分组归属，用嵌套列表表达从属关系。
4. **数据图表**：用 Markdown 表格写出所有数据点和具体数值。
5. **流程图 / 矩阵图**：用嵌套列表或表格保留结构关系。

**严格禁止：**
- 不要描述装饰元素
- 不要输出页眉页脚页码
- 不要总结、不要评论
- 不要套 ```markdown 代码块
- 不要凭空发明数据

只输出本页的 Markdown 内容。"""


# ---------------------------------------------------------------------------
# Page rendering
# ---------------------------------------------------------------------------
def render_pages(pdf_path: Path, *, dpi: int = 200) -> list[bytes]:
    """Render each page to PNG bytes. 200 DPI gives better chart readability."""
    doc = pymupdf.open(pdf_path)
    pages: list[bytes] = []
    zoom = dpi / 72
    matrix = pymupdf.Matrix(zoom, zoom)
    try:
        for page in doc:
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            pages.append(pix.tobytes("png"))
    finally:
        doc.close()
    return pages


# ---------------------------------------------------------------------------
# Vision client (OpenAI-compatible)
# ---------------------------------------------------------------------------
def _config(vision_config=None) -> dict:
    """Resolve the vision endpoint. A VisionConfig (config.yaml) takes
    precedence; env vars are the fallback for backward compatibility."""
    if vision_config is not None:
        return {
            "url": vision_config.api_base.rstrip("/"),
            "key": vision_config.api_key,
            "model": vision_config.model,
        }
    return {
        "url": os.getenv("VISION_API_URL", "http://localhost:1234/v1").rstrip("/"),
        "key": os.getenv("VISION_API_KEY", "lm-studio"),
        "model": os.getenv("VISION_MODEL", "qwen3-vl-30b-a3b-instruct"),
    }


# ── Frame classification (keyframe → type label) ──────────────────────────────
# Shared taxonomy for the keyframe image-keep rules (see docs/keyframe-image-rules.md).
FRAME_TYPES = [
    "封面", "目录", "章节过渡", "文字页", "表格", "图表", "示意图",
    "UI界面", "实拍", "演示录屏", "讲话头", "转场", "其它",
]
# Types whose value is the on-screen text → worth OCR-ing even in scene mode.
SLIDE_LIKE = {"封面", "目录", "文字页", "表格", "图表", "示意图", "UI界面"}

_TYPE_HINTS = (
    "判定要点：\n"
    "- 封面：**整个演讲的扉页/标题页**，通常只有大标题+作者/日期、几乎没有正文，一次演讲一般只有一张；\n"
    "- 文字页：有小标题+要点列表或成段文字的**内容页**（顶部即使有标题也算文字页，不是封面）；\n"
    "- 图表：柱状/折线/饼图等数据图；表格：表格；示意图：流程图/架构图/矩阵图/关系图；\n"
    "- UI界面：软件或产品界面截图；实拍：真实场景/人物/实物的拍摄画面；演示录屏：屏幕操作过程；\n"
    "- 讲话头：画面主体是对着镜头说话的人；章节过渡：只有章节名的分隔页；转场：黑场/片头片尾/logo。"
)

_CLASSIFY_PROMPT = (
    "判断这张视频画面属于哪一类，只回答**一个**类型名（下列之一），不要解释、不要标点：\n"
    + " / ".join(FRAME_TYPES) + "\n" + _TYPE_HINTS
)


def classify_frame(png_bytes: bytes, *, vision_config=None,
                   timeout: float = 60.0) -> str:
    """Return one frame-type label from FRAME_TYPES (lightweight, no OCR)."""
    out = _vl_complete(png_bytes, _CLASSIFY_PROMPT, vision_config,
                       max_tokens=16, timeout=timeout).strip()
    if out in FRAME_TYPES:          # clean exact answer (preferred)
        return out
    for t in FRAME_TYPES:           # substring fallback for verbose answers
        if t in out:
            return t
    return "其它"


_TYPED_OCR_PROMPT = (
    "第一行只输出 `类型：X`，X 从下列选一个最贴切的：\n"
    + " / ".join(FRAME_TYPES) + "\n" + _TYPE_HINTS + "\n\n"
    "从第二行开始，把这张幻灯片的文字内容转写成 Markdown：保留标题层级（# ## ###）、"
    "列表用 - 或数字、表格用 Markdown 表格、图表上的数字尽力读出；不要总结、不要评论、"
    "不要套 ```markdown 代码块；若没有文字内容则第二行起留空。"
)


def classify_and_transcribe(png_bytes: bytes, *, vision_config=None,
                            timeout: float = 180.0) -> tuple[str, str]:
    """One vision call → (frame_type, markdown). Used by slides mode so we get
    both the type label and the OCR text without a second request."""
    raw = _vl_complete(png_bytes, _TYPED_OCR_PROMPT, vision_config,
                       max_tokens=4096, timeout=timeout)
    raw = raw.strip()
    ftype = "其它"
    lines = raw.split("\n")
    m = re.match(r"\s*类型[:：]\s*(.+)", lines[0]) if lines else None
    if m:
        label = m.group(1).strip()
        ftype = next((t for t in FRAME_TYPES if t in label), "其它")
        body = "\n".join(lines[1:]).strip()
    else:
        body = raw
    body = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", body).strip()
    return ftype, body


def _vl_complete(png_bytes: bytes, prompt: str, vision_config,
                 *, max_tokens: int, timeout: float) -> str:
    """One vision-LLM chat completion over a single image. Shared by OCR and
    classification."""
    cfg = _config(vision_config)
    b64 = base64.b64encode(png_bytes).decode()
    payload = {
        "model": cfg["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    r = httpx.post(
        f"{cfg['url']}/chat/completions", json=payload,
        headers={"Authorization": f"Bearer {cfg['key']}"}, timeout=timeout,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def transcribe_page(png_bytes: bytes, *, prompt: str = DEFAULT_PROMPT,
                    timeout: float = 180.0, vision_config=None) -> str:
    cfg = _config(vision_config)
    b64 = base64.b64encode(png_bytes).decode()
    payload = {
        "model": cfg["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
        # Keep it deterministic and let it go long enough for dense pages.
        "temperature": 0.0,
        "max_tokens": 4096,
    }
    r = httpx.post(
        f"{cfg['url']}/chat/completions",
        json=payload,
        headers={"Authorization": f"Bearer {cfg['key']}"},
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json()
    return data["choices"][0]["message"]["content"].strip()


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------
def vision_pages(
    pdf_path: Path,
    *,
    pages_to_process: list[int] | None = None,
    concurrency: int = 2,
    dpi: int = 200,
    prompt: str = DEFAULT_PROMPT,
) -> dict[int, str]:
    """
    Return {page_index: markdown_string} for the requested page indices.
    If pages_to_process is None, processes every page.
    """
    pngs = render_pages(pdf_path, dpi=dpi)
    if pages_to_process is None:
        pages_to_process = list(range(len(pngs)))

    out: dict[int, str] = {}
    print(f"[info] vision: {len(pages_to_process)} pages → {_config()['model']}",
          file=sys.stderr)

    def _one(idx: int) -> tuple[int, str]:
        try:
            return idx, transcribe_page(pngs[idx], prompt=prompt)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] vision page {idx + 1} failed: {e}", file=sys.stderr)
            return idx, ""

    with cf.ThreadPoolExecutor(max_workers=concurrency) as pool:
        for i, (idx, md) in enumerate(pool.map(_one, pages_to_process), 1):
            out[idx] = md
            print(f"[info]   page {idx + 1} done ({i}/{len(pages_to_process)})",
                  file=sys.stderr)
    return out


def merge_vision_with_text(
    text_md: str,
    vision_pages_md: dict[int, str],
    page_breaks: list[int] | None = None,
) -> str:
    """
    For 'auto' mode: text_md from pymupdf4llm has page-break markers (we use
    the convention of a HR `-----` between pages, which pymupdf4llm doesn't
    emit by default). Simpler approach: just concatenate vision_pages_md.

    In 'force' mode this function isn't needed; just join vision outputs.
    """
    # Sort by page index, join with double newline.
    return "\n\n".join(vision_pages_md[i] for i in sorted(vision_pages_md))
