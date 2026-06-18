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
def _config() -> dict:
    return {
        "url": os.getenv("VISION_API_URL", "http://localhost:1234/v1").rstrip("/"),
        "key": os.getenv("VISION_API_KEY", "lm-studio"),
        "model": os.getenv("VISION_MODEL", "qwen3-vl-30b-a3b-instruct"),
    }


def transcribe_page(png_bytes: bytes, *, prompt: str = DEFAULT_PROMPT,
                    timeout: float = 180.0) -> str:
    cfg = _config()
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
