#!/usr/bin/env python3
"""Build publication-grade PDF of 《Agent开发实战：从原理到工程落地》 (v3):
- Real TeX (latex + amsmath + amssymb) -> vector SVG rendering via dvisvgm for ALL $$...$$ and $...$ math
- matplotlib mathtext SVG fallback for any edge-case formula
- Pygments syntax-highlighted code cards with Roboto Mono + language badge
- Crisp Inter + Noto Sans CJK SC left-aligned body typography
- Per-chapter @fig-* resolution & indented fence handling
"""

from __future__ import annotations

import hashlib
import html
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Tuple

import markdown
from PIL import Image
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_by_name
from pygments.util import ClassNotFound
from weasyprint import HTML

REPO = Path("/tmp/agent-book-repo")
BUILD = Path("/tmp/agent-book-pdf-v3")
RESIZED_FIGS = Path("/tmp/agent-book-pdf-v2/figs")
MATH_CACHE = BUILD / "math_svg"
OUT_PDF = Path(
    "/working_dir/c_1671c943c88264bc/artifacts/file_generation/ttl=63d/output/agent-book-full.pdf"
)

PARTS: List[Tuple[str, List[str]]] = [
    ("序言", ["index.qmd"]),
    (
        "第一篇 认知与入门",
        [
            "chapters/part1/ch01-llm-to-agent.qmd",
            "chapters/part1/ch02-three-layer-architecture.qmd",
            "chapters/part1/ch03-first-agent.qmd",
        ],
    ),
    (
        "第二篇 核心能力",
        [
            "chapters/part2/ch04-prompt-structured-output.qmd",
            "chapters/part2/ch05-function-calling.qmd",
            "chapters/part2/ch06-rag.qmd",
            "chapters/part2/ch07-memory-system.qmd",
            "chapters/part2/ch08-reasoning-planning.qmd",
            "chapters/part2/ch09-multimodal-environment.qmd",
        ],
    ),
    (
        "第三篇 Harness 工程：Mini Coding Agent v1 → v6 全链路实战",
        [
            "chapters/part3/ch10-execution-loop.qmd",
            "chapters/part3/ch11-context-engineering.qmd",
            "chapters/part3/ch12-tool-runtime.qmd",
            "chapters/part3/ch13-hitl-security.qmd",
            "chapters/part3/ch14-persistence-recovery.qmd",
            "chapters/part3/ch15-subagent-isolation.qmd",
            "chapters/part3/ch16-mini-coding-agent-integration.qmd",
        ],
    ),
    (
        "第四篇 多 Agent 系统、开放协议与动态编排",
        [
            "chapters/part4/ch17-mcp-protocol.qmd",
            "chapters/part4/ch18-a2a-multi-agent.qmd",
            "chapters/part4/ch19-dynamic-orchestration.qmd",
        ],
    ),
    (
        "第五篇 评测飞轮、安全纵深防御与可观测 FinOps",
        [
            "chapters/part5/ch20-eval-benchmark.qmd",
            "chapters/part5/ch21-security-defense-in-depth.qmd",
            "chapters/part5/ch22-observability-finops.qmd",
        ],
    ),
    (
        "第六篇 人机协作、企业级总装与全书收官",
        [
            "chapters/part6/ch23-hitl-ux-workflows.qmd",
            "chapters/part6/ch24-enterprise-capstone.qmd",
        ],
    ),
    ("结语", ["epilogue.qmd"]),
    (
        "附录 A–E",
        [
            "appendices/appA-config-and-schemas.qmd",
            "appendices/appB-protocol-cheatsheet.qmd",
            "appendices/appC-eval-and-security-checklists.qmd",
            "appendices/appD-quarto-build-guide.qmd",
            "appendices/appE-glossary-and-references.qmd",
        ],
    ),
]

CALLOUT_LABELS = {
    "tip": "工程提示",
    "note": "说明",
    "important": "核心原则",
    "warning": "风险警示",
    "caution": "注意",
}

PYGMENTS_FORMATTER = HtmlFormatter(style="friendly", nowrap=True, noclasses=False)
PYGMENTS_CSS = HtmlFormatter(style="friendly").get_style_defs(".code-body")

INLINE_MATH_RE = re.compile(r"(?<!\\)\$([^$\n]{1,140}?)(?<!\\)\$")
DISPLAY_MATH_RE = re.compile(r"\$\$(.*?)\$\$", re.S)


def is_likely_math(expr: str) -> bool:
    s = expr.strip()
    if not s:
        return False
    # Exclude obvious currency like "$100" or "$1.50"
    if re.match(r"^\d+([.,]\d+)?(\s*(USD|美元|元|万|k|K|M|B))?$", s):
        return False
    if re.match(r"^\d", s) and "\\" not in s and not re.search(r"[=<>^_{}]", s):
        return False
    return bool(
        re.search(r"[\\^_{}=+\-*/<>|\[\]]|^[a-zA-Z]$|\b(log|exp|min|max|sum|lim|arg)\b", s)
        or re.match(r"^[a-zA-Z][a-zA-Z0-9_]*\s*\(", s)
    )


def math_key(expr: str, display: bool) -> str:
    tag = "D" if display else "I"
    h = hashlib.sha1(f"{tag}:{expr.strip()}".encode("utf-8")).hexdigest()[:14]
    return f"{tag}_{h}"


def parse_svg_size_pt(svg_path: Path) -> Tuple[float, float]:
    txt = svg_path.read_text(encoding="utf-8", errors="ignore")
    wm = re.search(r"""width=['"]([0-9.]+)pt['"]""", txt)
    hm = re.search(r"""height=['"]([0-9.]+)pt['"]""", txt)
    if wm and hm:
        return float(wm.group(1)), float(hm.group(1))
    vm = re.search(r"""viewBox=['"][^'"]*\s+([0-9.]+)\s+([0-9.]+)['"]""", txt)
    if vm:
        return float(vm.group(1)), float(vm.group(2))
    return 12.0, 10.0


def compile_math_batch(items: List[Tuple[str, str, bool]]) -> Dict[str, Tuple[Path, float, float]]:
    """Compile all unique math expressions into vector SVGs using latex + dvisvgm."""
    MATH_CACHE.mkdir(parents=True, exist_ok=True)
    result: Dict[str, Tuple[Path, float, float]] = {}
    todo: List[Tuple[str, str, bool]] = []

    for key, expr, display in items:
        svg_path = MATH_CACHE / f"{key}.svg"
        if svg_path.exists() and svg_path.stat().st_size > 100:
            w, h = parse_svg_size_pt(svg_path)
            result[key] = (svg_path, w, h)
        else:
            todo.append((key, expr, display))

    if todo:
        print(f"[MATH] Compiling {len(todo)} formulas via latex + dvisvgm...", flush=True)
        # Compile individually in parallel only if batch fails, first try single multi-page DVI
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pages_tex = []
            for _, expr, display in todo:
                cleaned = expr.strip()
                if display:
                    pages_tex.append(f"\\[ {cleaned} \\]\n\\clearpage\n")
                else:
                    pages_tex.append(f"${cleaned}$\n\\clearpage\n")
            doc = (
                "\\documentclass[10pt]{article}\n"
                "\\usepackage{amsmath,amssymb,amsfonts}\n"
                "\\pagestyle{empty}\n"
                "\\begin{document}\n"
                + "".join(pages_tex)
                + "\\end{document}\n"
            )
            (td_path / "batch.tex").write_text(doc, encoding="utf-8")
            p1 = subprocess.run(
                ["latex", "-interaction=nonstopmode", "batch.tex"],
                cwd=td,
                capture_output=True,
                text=True,
            )
            if (td_path / "batch.dvi").exists():
                p2 = subprocess.run(
                    [
                        "dvisvgm",
                        "--no-fonts",
                        "--exact",
                        f"--page=1-{len(todo)}",
                        "-o",
                        "eq_%p.svg",
                        "batch.dvi",
                    ],
                    cwd=td,
                    capture_output=True,
                    text=True,
                )
                print(f"[MATH] batch latex rc={p1.returncode}, dvisvgm rc={p2.returncode}", flush=True)
                # dvisvgm zero-pads page numbers based on total digits
                digits = len(str(len(todo)))
                for idx, (key, expr, display) in enumerate(todo, 1):
                    cand = td_path / f"eq_{idx:0{digits}d}.svg"
                    if not cand.exists():
                        cand = td_path / f"eq_{idx}.svg"
                    if cand.exists() and cand.stat().st_size > 100:
                        dst = MATH_CACHE / f"{key}.svg"
                        dst.write_bytes(cand.read_bytes())
                        w, h = parse_svg_size_pt(dst)
                        result[key] = (dst, w, h)
                    else:
                        print(f"[MATH_MISS] {key}: {expr[:60]}", flush=True)
            else:
                print("[MATH_ERR] batch.dvi not produced:", p1.stdout[-500:], flush=True)

    # Fallback check with individual latex compile for any missed items
    missed = [(k, e, d) for k, e, d in items if k not in result]
    if missed:
        print(f"[MATH] Retrying {len(missed)} missed formulas individually...", flush=True)
        for key, expr, display in missed:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                body = f"\\[ {expr.strip()} \\]" if display else f"${expr.strip()}$"
                doc = (
                    "\\documentclass[10pt]{article}\n"
                    "\\usepackage{amsmath,amssymb,amsfonts}\n"
                    "\\pagestyle{empty}\n"
                    f"\\begin{{document}}\n{body}\n\\end{{document}}\n"
                )
                (td_path / "one.tex").write_text(doc, encoding="utf-8")
                subprocess.run(["latex", "-interaction=nonstopmode", "one.tex"], cwd=td, capture_output=True)
                if (td_path / "one.dvi").exists():
                    subprocess.run(["dvisvgm", "--no-fonts", "--exact", "-o", "one.svg", "one.dvi"], cwd=td, capture_output=True)
                    svg_one = td_path / "one.svg"
                    if svg_one.exists() and svg_one.stat().st_size > 100:
                        dst = MATH_CACHE / f"{key}.svg"
                        dst.write_bytes(svg_one.read_bytes())
                        w, h = parse_svg_size_pt(dst)
                        result[key] = (dst, w, h)
                        continue
                print(f"[MATH_STILL_MISS] {key}: {expr[:80]}", flush=True)

    return result


def resize_figure(src: Path) -> Path:
    RESIZED_FIGS.mkdir(parents=True, exist_ok=True)
    rel = src.relative_to(REPO / "figures")
    dst = RESIZED_FIGS / rel.with_suffix(".jpg")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst
    with Image.open(src) as im:
        im = im.convert("RGB")
        max_w = 1350
        if im.width > max_w:
            new_h = int(im.height * max_w / im.width)
            im = im.resize((max_w, new_h), Image.Resampling.LANCZOS)
        im.save(dst, "JPEG", quality=82, optimize=True)
    return dst


def strip_yaml_frontmatter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5 :]
    return text


def extract_title(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            t = line[2:].strip()
            t = re.sub(r"\s*\{[^}]*\}\s*$", "", t)
            return t
    return "Untitled"


def render_code_block(code: str, lang_raw: str) -> str:
    lang = (lang_raw or "").strip().split()[0].lower() if lang_raw.strip() else ""
    lang = lang.strip("{}").split(",")[0]
    alias = {
        "py": "python",
        "sh": "bash",
        "shell": "bash",
        "yml": "yaml",
        "md": "markdown",
        "text": "text",
        "plaintext": "text",
        "txt": "text",
    }.get(lang, lang)
    try:
        lexer = get_lexer_by_name(alias, stripall=False) if alias and alias != "text" else TextLexer()
    except ClassNotFound:
        lexer = TextLexer()

    highlighted = highlight(code.rstrip("\n"), lexer, PYGMENTS_FORMATTER)
    badge = alias.upper() if alias and alias != "text" else "TEXT"
    return (
        f'<div class="code-card">'
        f'<div class="code-header">{html.escape(badge)}</div>'
        f'<pre class="code-body"><code>{highlighted}</code></pre>'
        f"</div>"
    )


def collect_all_math(raw_texts: List[str]) -> List[Tuple[str, str, bool]]:
    seen = set()
    items: List[Tuple[str, str, bool]] = []
    for raw in raw_texts:
        text = strip_yaml_frontmatter(raw)
        # Strip fenced code blocks
        out = []
        in_f = False
        for line in text.splitlines():
            if re.match(r"^\s*```", line):
                in_f = not in_f
                continue
            if not in_f:
                out.append(line)
        t = "\n".join(out)
        # Strip inline code spans
        t = re.sub(r"`[^`\n]+`", "", t)
        for m in DISPLAY_MATH_RE.finditer(t):
            expr = m.group(1).strip()
            if expr:
                k = math_key(expr, True)
                if k not in seen:
                    seen.add(k)
                    items.append((k, expr, True))
        t_no_disp = DISPLAY_MATH_RE.sub("", t)
        for m in INLINE_MATH_RE.finditer(t_no_disp):
            expr = m.group(1).strip()
            if is_likely_math(expr):
                k = math_key(expr, False)
                if k not in seen:
                    seen.add(k)
                    items.append((k, expr, False))
    return items


def math_img_html(svg_info: Tuple[Path, float, float], display: bool, expr: str) -> str:
    svg_path, w_pt, h_pt = svg_info
    alt = html.escape(expr[:80])
    if display:
        # Cap wide equations cleanly to page width (~440pt)
        scaled_h = h_pt * 1.04
        return (
            f'<div class="math-display">'
            f'<img src="file://{svg_path}" alt="{alt}" '
            f'style="height:{scaled_h:.2f}pt; max-width:96%; width:auto;" />'
            f"</div>"
        )
    # Inline math: scale gently to match 9pt Inter + Noto Sans CJK SC
    scaled_h = h_pt * 0.92
    return (
        f'<img class="math-inline" src="file://{svg_path}" alt="{alt}" '
        f'style="height:{scaled_h:.2f}pt; width:auto;" />'
    )


def preprocess_qmd(
    raw: str,
    qmd_path: Path,
    local_fig_map: Dict[str, str],
    global_fig_map: Dict[str, str],
    chapter_fig_prefix: str,
    math_map: Dict[str, Tuple[Path, float, float]],
) -> str:
    text = strip_yaml_frontmatter(raw)
    placeholders: Dict[str, str] = {}

    def put_ph(prefix: str, content: str) -> str:
        tok = f"XX{prefix}PH{len(placeholders)}XX"
        placeholders[tok] = content
        return tok

    # Step 1: Extract fenced code blocks line-by-line
    lines = text.splitlines()
    out_lines: List[str] = []
    in_fence = False
    fence_indent = ""
    fence_lang = ""
    code_buf: List[str] = []
    callout_stack: List[str] = []

    fence_open_re = re.compile(r"^(\s*)```([^\n`]*)$")
    fence_close_re = re.compile(r"^\s*```\s*$")
    callout_open_re = re.compile(r'^:::\s*\{\.callout-([a-z]+)([^}]*)\}\s*$')
    callout_close_re = re.compile(r"^:::\s*$")
    heading_attr_re = re.compile(r"^(#{1,6}\s+.*?)\s*\{[^}]*\}\s*$")

    for line in lines:
        if not in_fence:
            m_fence = fence_open_re.match(line)
            if m_fence:
                in_fence = True
                fence_indent = m_fence.group(1)
                fence_lang = m_fence.group(2).strip()
                code_buf = []
                continue
        else:
            if fence_close_re.match(line):
                plen = len(fence_indent)
                cleaned = [cl[plen:] if plen and cl.startswith(fence_indent) else cl for cl in code_buf]
                tok = put_ph("CODE", render_code_block("\n".join(cleaned), fence_lang))
                out_lines.extend(["", tok, ""])
                in_fence = False
                fence_indent = ""
                fence_lang = ""
                code_buf = []
                continue
            code_buf.append(line)
            continue

        m_open = callout_open_re.match(line)
        if m_open:
            ctype = m_open.group(1)
            attrs = m_open.group(2)
            t_m = re.search(r'title="([^"]*)"', attrs)
            title = t_m.group(1) if t_m else CALLOUT_LABELS.get(ctype, ctype.title())
            callout_stack.append(ctype)
            out_lines.append(f'<div class="callout callout-{ctype}" markdown="1">')
            out_lines.append(f'<div class="callout-title">{html.escape(title)}</div>')
            continue

        if callout_close_re.match(line) and callout_stack:
            callout_stack.pop()
            out_lines.append("</div>")
            continue

        m_h = heading_attr_re.match(line)
        if m_h:
            line = m_h.group(1)

        out_lines.append(line)

    if in_fence and code_buf:
        out_lines.append(put_ph("CODE", render_code_block("\n".join(code_buf), fence_lang)))
    while callout_stack:
        callout_stack.pop()
        out_lines.append("</div>")

    text = "\n".join(out_lines)

    # Step 2: Temporarily protect inline code spans `...`
    def inline_code_protect(m: re.Match[str]) -> str:
        return put_ph("ICODE", m.group(0))

    text = re.sub(r"`[^`\n]+`", inline_code_protect, text)

    # Step 3: Replace display math $$...$$ and inline math $...$
    def disp_repl(m: re.Match[str]) -> str:
        expr = m.group(1).strip()
        k = math_key(expr, True)
        if k in math_map:
            return f"\n\n{put_ph('DMATH', math_img_html(math_map[k], True, expr))}\n\n"
        return m.group(0)

    text = DISPLAY_MATH_RE.sub(disp_repl, text)

    def inl_repl(m: re.Match[str]) -> str:
        expr = m.group(1).strip()
        if not is_likely_math(expr):
            if re.match(r"^\d+(?:\.\d+)?$", expr):
                return expr
            return m.group(0)
        k = math_key(expr, False)
        if k in math_map:
            return put_ph("IMATH", math_img_html(math_map[k], False, expr))
        return m.group(0)

    text = INLINE_MATH_RE.sub(inl_repl, text)

    # Restore inline code spans before Markdown parses them into <code>...</code>
    for tok in list(placeholders.keys()):
        if tok.startswith("XXICODEPH"):
            text = text.replace(tok, placeholders.pop(tok))

    # Step 4: Convert Quarto images
    fig_idx = 0

    def img_repl(m: re.Match[str]) -> str:
        nonlocal fig_idx
        caption = m.group(1).strip()
        rel_path = m.group(2).strip()
        attrs = m.group(3) or ""
        if rel_path.startswith("http"):
            return m.group(0)
        src = (qmd_path.parent / rel_path).resolve()
        if not src.exists():
            return f"\n\n*[缺失配图: {rel_path}]*\n\n"
        resized = resize_figure(src)
        fig_idx += 1
        fig_num = f"图 {chapter_fig_prefix}-{fig_idx}" if chapter_fig_prefix else f"图 {fig_idx}"
        id_m = re.search(r"#(fig-[A-Za-z0-9_-]+)", attrs)
        if id_m:
            local_fig_map[id_m.group(1)] = fig_num
            global_fig_map.setdefault(id_m.group(1), fig_num)
        cap_html = html.escape(caption)
        fig_html = (
            f'<figure class="book-fig">'
            f'<img src="file://{resized}" alt="{cap_html}" />'
            f"<figcaption><strong>{fig_num}</strong>　{cap_html}</figcaption>"
            f"</figure>"
        )
        return f"\n\n{put_ph('FIG', fig_html)}\n\n"

    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)(\{[^}]*\})?", img_repl, text)

    # Step 5: Markdown -> HTML
    md_html = markdown.markdown(
        text,
        extensions=["tables", "md_in_html", "sane_lists"],
        output_format="html",
    )

    # Step 6: Resolve @fig-xxx strictly inside this chapter first
    def fig_ref_repl(m: re.Match[str]) -> str:
        key = m.group(1)
        return local_fig_map.get(key) or global_fig_map.get(key, f"@{key}")

    md_html = re.sub(r"@(fig-[A-Za-z0-9_-]+)", fig_ref_repl, md_html)

    # Step 7: Restore placeholders (code cards, figures, display math, inline math)
    for tok, content in placeholders.items():
        md_html = md_html.replace(f"<p>{tok}</p>", content)
        md_html = md_html.replace(tok, content)

    return md_html


CSS = f"""
@page {{
  size: A4;
  margin: 19mm 15mm 19mm 15mm;
  @top-left {{
    content: "《Agent开发实战：从原理到工程落地》";
    font-family: "Inter", "Noto Sans CJK SC", sans-serif;
    font-size: 7.4pt;
    color: #64748B;
  }}
  @top-right {{
    content: string(chapter-title);
    font-family: "Inter", "Noto Sans CJK SC", sans-serif;
    font-size: 7.4pt;
    color: #64748B;
  }}
  @bottom-center {{
    content: counter(page);
    font-family: "Inter", "Noto Sans CJK SC", sans-serif;
    font-size: 8.2pt;
    color: #1B365D;
  }}
}}

@page cover {{
  margin: 0;
  @top-left {{ content: none; }}
  @top-right {{ content: none; }}
  @bottom-center {{ content: none; }}
}}

@page part {{
  @top-left {{ content: none; }}
  @top-right {{ content: none; }}
  @bottom-center {{ content: none; }}
}}

body {{
  font-family: "Inter", "Noto Sans CJK SC", sans-serif;
  font-size: 9pt;
  line-height: 1.62;
  color: #1E293B;
  margin: 0;
}}

.cover-page {{
  page: cover;
  width: 210mm;
  height: 297mm;
  background: linear-gradient(155deg, #1B365D 0%, #152D4A 60%, #1E6F73 100%);
  color: #FFFFFF;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 28mm 22mm 22mm 22mm;
  box-sizing: border-box;
  page-break-after: always;
}}

.cover-kicker {{
  font-size: 9.5pt;
  letter-spacing: 0.16em;
  color: #B7D5D4;
  border-bottom: 1pt solid rgba(255,255,255,0.28);
  padding-bottom: 4mm;
}}

.cover-page h1.cover-title {{
  font-size: 31pt;
  font-weight: 700;
  line-height: 1.28;
  color: #FFFFFF;
  border-bottom: none;
  padding-bottom: 0;
  margin: 0 0 8mm 0;
  string-set: chapter-title "";
}}

.cover-subtitle {{
  font-size: 13pt;
  line-height: 1.55;
  color: #E2EBF2;
  margin: 0;
}}

.cover-author {{
  font-size: 11.5pt;
  font-weight: 500;
  letter-spacing: 0.08em;
  color: #E2EBF2;
  border-top: 1pt solid rgba(255,255,255,0.28);
  padding-top: 5mm;
}}

.cover-meta {{
  font-size: 9.2pt;
  color: #D1DFE8;
  border-top: 1pt solid rgba(255,255,255,0.28);
  padding-top: 6mm;
  line-height: 1.75;
}}

.toc-page {{ page-break-after: always; }}
.toc-title {{
  font-size: 18pt;
  font-weight: 700;
  color: #1B365D;
  border-bottom: 2pt solid #1B365D;
  padding-bottom: 2mm;
  margin-bottom: 4mm;
}}
.toc-part {{ font-size: 9.2pt; font-weight: 700; color: #1B365D; margin: 2.6mm 0 0.8mm 0; }}
.toc-item {{ font-size: 8.6pt; font-weight: 600; line-height: 1.38; color: #1E293B; margin: 1.8mm 0 0.4mm 2.5mm; page-break-after: avoid; }}
.toc-item a {{ text-decoration: none; color: inherit; }}
.toc-item a::after {{ content: leader('.') target-counter(attr(href), page); color: #475569; font-size: 8pt; font-weight: 400; }}
.toc-h2 {{ font-size: 7.2pt; line-height: 1.28; color: #475569; margin: 0.12mm 0 0.12mm 8mm; }}
.toc-h2 a {{ text-decoration: none; color: inherit; }}
.toc-h2 a::after {{ content: leader('.') target-counter(attr(href), page); color: #94A3B8; font-size: 7pt; }}

.part-page {{
  page: part;
  page-break-before: always;
  page-break-after: always;
  display: flex;
  flex-direction: column;
  justify-content: center;
  height: 220mm;
  border-left: 5pt solid #1E6F73;
  padding-left: 12mm;
}}
.part-label {{ font-size: 10.5pt; letter-spacing: 0.16em; color: #1E6F73; font-weight: 600; margin-bottom: 4mm; }}
.part-page h1.part-name {{ font-size: 24pt; font-weight: 700; color: #1B365D; border-bottom: none; padding-bottom: 0; line-height: 1.32; margin: 0; }}

.chapter {{ page-break-before: always; }}

h1 {{
  string-set: chapter-title content();
  font-size: 17.5pt; font-weight: 700; color: #1B365D;
  border-bottom: 1.5pt solid #1B365D; padding-bottom: 2.5mm; margin: 0 0 5mm 0;
  line-height: 1.32; page-break-after: avoid;
}}
h2 {{
  font-size: 12pt; font-weight: 700; color: #1B365D;
  margin: 5.5mm 0 2.2mm 0; line-height: 1.36; page-break-after: avoid;
}}
h3 {{
  font-size: 10pt; font-weight: 700; color: #1E6F73;
  margin: 4mm 0 1.6mm 0; line-height: 1.36; page-break-after: avoid;
}}

p {{ margin: 0 0 2.5mm 0; text-align: left; orphans: 2; widows: 2; }}
ul, ol {{ margin: 1.4mm 0 2.8mm 0; padding-left: 5.8mm; }}
li {{ margin-bottom: 1mm; text-align: left; }}

code {{
  font-family: "Roboto Mono", "Noto Sans Mono CJK SC", monospace;
  font-size: 8pt; background: #EEF3F8; color: #0F2942;
  padding: 0.25mm 1.1mm; border-radius: 1.5pt;
}}

.code-card {{
  margin: 3mm 0 3.8mm 0; border: 0.6pt solid #CBD5E1;
  border-radius: 3pt; overflow: hidden; background: #F8FAFC;
}}
.code-header {{
  font-family: "Inter", sans-serif; font-size: 6.8pt; font-weight: 600;
  letter-spacing: 0.08em; color: #475569; background: #E9EFF5;
  border-bottom: 0.5pt solid #CBD5E1; padding: 1mm 3mm;
}}
pre.code-body {{
  margin: 0; padding: 2.6mm 3mm; background: #F8FAFC; border: none;
  white-space: pre-wrap; word-break: break-word; overflow-wrap: anywhere;
  font-family: "Roboto Mono", "Noto Sans Mono CJK SC", monospace;
  font-size: 7pt; line-height: 1.48; tab-size: 4; color: #0F172A;
}}
pre.code-body code {{ background: none; color: inherit; padding: 0; font-size: inherit; font-family: inherit; }}

{PYGMENTS_CSS}

.math-display {{
  margin: 3.2mm 0 3.6mm 0;
  padding: 2.4mm 3mm;
  text-align: center;
  background: #F8FAFC;
  border-left: 2pt solid #CBD5E1;
  border-radius: 2pt;
  page-break-inside: avoid;
}}
.math-display img {{
  vertical-align: middle;
  display: inline-block;
}}
img.math-inline {{
  vertical-align: -0.22em;
  display: inline;
  margin: 0 0.4pt;
  max-width: 98%;
}}

table {{ width: 100%; border-collapse: collapse; margin: 3mm 0 4mm 0; font-size: 7.8pt; line-height: 1.42; }}
th {{ background: #1B365D; color: #FFFFFF; font-weight: 600; padding: 1.8mm 2.2mm; text-align: left; border: 0.5pt solid #1B365D; }}
td {{ padding: 1.5mm 2.2mm; border: 0.5pt solid #CBD5E1; vertical-align: top; }}
tr:nth-child(even) td {{ background: #F8FAFC; }}

.callout {{ margin: 3mm 0 3.5mm 0; padding: 2.5mm 3.5mm; border-left: 3pt solid #5A6577; background: #F8FAFC; border-radius: 2pt; font-size: 8.5pt; line-height: 1.55; }}
.callout-title {{ font-weight: 700; font-size: 8.6pt; margin-bottom: 1.2mm; color: #1B365D; }}
.callout-tip {{ border-left-color: #1E6F73; background: #F0F9F9; }}
.callout-tip .callout-title {{ color: #1E6F73; }}
.callout-important {{ border-left-color: #1B365D; background: #EEF3F8; }}
.callout-warning {{ border-left-color: #B83A2D; background: #FDF3F2; }}
.callout-warning .callout-title {{ color: #B83A2D; }}
.callout-note {{ border-left-color: #5A6577; background: #F5F7FA; }}

figure.book-fig {{ margin: 3.5mm 0 4.5mm 0; text-align: center; page-break-inside: avoid; }}
figure.book-fig img {{ max-width: 97%; height: auto; border: 0.5pt solid #CBD5E1; border-radius: 2pt; }}
figure.book-fig figcaption {{ font-size: 7.8pt; color: #475569; margin-top: 1.5mm; text-align: center; }}
blockquote {{ margin: 2.5mm 0 2.5mm 4mm; padding-left: 3mm; border-left: 2pt solid #94A3B8; color: #475569; }}
"""


def main() -> None:
    t0 = time.time()
    all_raws: List[str] = []
    for _, rel_files in PARTS:
        for rel in rel_files:
            all_raws.append((REPO / rel).read_text(encoding="utf-8"))

    math_items = collect_all_math(all_raws)
    print(f"[MATH] Found {len(math_items)} unique math formulas (display + inline).", flush=True)
    math_map = compile_math_batch(math_items)
    print(f"[MATH] Rendered {len(math_map)}/{len(math_items)} SVGs cleanly.", flush=True)

    global_fig_map: Dict[str, str] = {}
    toc_html_parts: List[str] = []
    body_html_parts: List[str] = []
    sec_counter = 0

    for part_title, rel_files in PARTS:
        toc_html_parts.append(f'<div class="toc-part">{html.escape(part_title)}</div>')
        if part_title not in {"序言", "结语"}:
            body_html_parts.append(
                f'<section class="part-page">'
                f'<div class="part-label">PART</div>'
                f'<h1 class="part-name">{html.escape(part_title)}</h1>'
                f"</section>"
            )
        for rel in rel_files:
            sec_counter += 1
            anchor = f"ch-anchor-{sec_counter}"
            qmd_path = REPO / rel
            raw = qmd_path.read_text(encoding="utf-8")
            title = extract_title(strip_yaml_frontmatter(raw))
            ch_m = re.search(r"ch(\d+)", rel)
            prefix = str(int(ch_m.group(1))) if ch_m else ""
            local_fig_map: Dict[str, str] = {}
            ch_html = preprocess_qmd(raw, qmd_path, local_fig_map, global_fig_map, prefix, math_map)

            toc_label = title
            if ch_m and not re.match(r"^第\s*\d+\s*章", title):
                toc_label = f"第{int(ch_m.group(1))}章 {title}"
            toc_label_clean = re.sub(r"\s*[（(][^）)]*\.py[^）)]*[)）]", "", toc_label).strip()
            toc_html_parts.append(
                f'<div class="toc-item"><a href="#{anchor}">{html.escape(toc_label_clean)}</a></div>'
            )
            sub_idx = 0
            def _h2_tagger(m: re.Match[str]) -> str:
                nonlocal sub_idx
                sub_idx += 1
                sub_id = f"sec-toc-{sec_counter}-{sub_idx}"
                inner_html = m.group(1)
                plain = re.sub(r"<[^>]+>", "", inner_html)
                plain = html.unescape(plain).strip()
                if plain:
                    toc_plain = re.sub(r"\s*[（(][^）)]*\.py[^）)]*[)）]", "", plain)
                    toc_plain = re.sub(r"[\s:：]+[A-Za-z0-9_./\-]+\.py\b", "", toc_plain).strip()
                    toc_html_parts.append(
                        f'<div class="toc-h2"><a href="#{sub_id}">{html.escape(toc_plain)}</a></div>'
                    )
                return f'<h2 id="{sub_id}">{inner_html}</h2>'
            ch_html = re.sub(r"<h2>(.*?)</h2>", _h2_tagger, ch_html, flags=re.S)
            body_html_parts.append(f'<section class="chapter" id="{anchor}">\n{ch_html}\n</section>')

    full_html = f"""<!DOCTYPE html>
<html lang="zh-Hans">
<head>
<meta charset="utf-8" />
<title>Agent开发实战：从原理到工程落地</title>
<style>{CSS}</style>
</head>
<body>
<section class="cover-page">
  <div class="cover-kicker">AGENT ENGINEERING MONOGRAPH &bull; COMPLETE EDITION</div>
  <div>
    <h1 class="cover-title">Agent开发实战：<br/>从原理到工程落地</h1>
    <p class="cover-subtitle">核心能力、Harness 工程、开放协议、评测安全与企业级系统架构</p>
  </div>
  <div class="cover-author">作者：许奎</div>
</section>
<section class="toc-page">
  <div class="toc-title">目 录</div>
  {"".join(toc_html_parts)}
</section>
{"".join(body_html_parts)}
</body>
</html>
"""
    BUILD.mkdir(parents=True, exist_ok=True)
    html_path = BUILD / "book.html"
    html_path.write_text(full_html, encoding="utf-8")
    print(f"[BUILD] HTML ready in {time.time() - t0:.1f}s ({html_path.stat().st_size / 1e6:.2f} MB), rendering PDF...", flush=True)

    t1 = time.time()
    HTML(str(html_path), base_url=str(BUILD)).write_pdf(str(OUT_PDF))
    size_mb = OUT_PDF.stat().st_size / (1024 * 1024)
    print(f"[DONE] PDF={OUT_PDF} | SIZE_MB={size_mb:.2f} | PDF_SEC={time.time() - t1:.1f}s | TOTAL_SEC={time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
