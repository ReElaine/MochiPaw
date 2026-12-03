"""Markdown sanitization, clean plain-text formatting, and Pillow card rendering for Official QQ Bot."""

from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.+)$")
_HR_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_INLINE_TOKEN_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*)")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_header(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    if "|" not in lines[idx]:
        return False
    return bool(_TABLE_SEP_RE.match(lines[idx + 1]))


def _parse_table_at(lines: list[str], idx: int) -> tuple[list[str], list[list[str]], int]:
    headers = _split_table_row(lines[idx])
    rows: list[list[str]] = []
    pos = idx + 2
    while pos < len(lines):
        ln = lines[pos]
        if not ln.strip() or "|" not in ln:
            break
        cells = _split_table_row(ln)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        elif len(cells) > len(headers) and headers:
            cells = cells[: len(headers)]
        rows.append(cells)
        pos += 1
    return headers, rows, pos


def _clean_links(text: str, *, for_markdown: bool) -> str:
    def _repl(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        if url.lower().startswith("file://"):
            return f"`{label}`" if for_markdown else label
        # QQ C2C frequently rejects unwhitelisted clickable URLs; keep clean human label
        if label and not label.lower().startswith(("http://", "https://")):
            return label
        return re.sub(r"^https?://", "", url, flags=re.IGNORECASE)

    return _LINK_RE.sub(_repl, text)


def _table_to_bullet_lines(headers: list[str], rows: list[list[str]], *, bold_key: bool) -> list[str]:
    out: list[str] = []
    for row in rows:
        if not any(c.strip() for c in row):
            continue
        first = row[0].strip() if row else ""
        rest_parts: list[str] = []
        for col_idx in range(1, len(row)):
            val = row[col_idx].strip()
            if not val:
                continue
            hdr = headers[col_idx].strip() if col_idx < len(headers) else ""
            if hdr:
                rest_parts.append(f"{hdr}: {val}")
            else:
                rest_parts.append(val)
        prefix = f"**{first}**" if (bold_key and first) else first
        if prefix and rest_parts:
            out.append(f"- {prefix}｜{' · '.join(rest_parts)}" if bold_key else f"• {prefix}｜{' · '.join(rest_parts)}")
        elif prefix:
            out.append(f"- {prefix}" if bold_key else f"• {prefix}")
        elif rest_parts:
            out.append(f"- {' · '.join(rest_parts)}" if bold_key else f"• {' · '.join(rest_parts)}")
    return out


def sanitize_for_qq_markdown(text: str) -> str:
    """Convert standard Markdown into QQ Official C2C-safe native Markdown (`msg_type: 2`).

    - Converts unsupported Markdown tables into clean bullet lines.
    - Strips `file:///` and unwhitelisted clickable URLs that QQ C2C may reject.
    - Preserves headings, bold/italic, inline code, fenced code blocks, lists, and quotes.
    """
    src = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not src:
        return ""

    lines = src.split("\n")
    out: list[str] = []
    in_code = False
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            in_code = not in_code
            out.append(ln)
            i += 1
            continue
        if in_code:
            out.append(ln)
            i += 1
            continue
        if _is_table_header(lines, i):
            headers, rows, next_i = _parse_table_at(lines, i)
            out.extend(_table_to_bullet_lines(headers, rows, bold_key=True))
            i = next_i
            continue
        out.append(_clean_links(ln, for_markdown=True))
        i += 1

    return "\n".join(out).strip()


def _strip_inline_md(text: str) -> str:
    s = _clean_links(text, for_markdown=False)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+)__", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", s)
    s = re.sub(r"~~([^~\n]+)~~", r"\1", s)
    return s


def markdown_to_clean_text(text: str) -> str:
    """Render Markdown into clean, readable QQ plain text without ugly raw `#` / `**` / ``` clutter."""
    src = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not src:
        return ""

    lines = src.split("\n")
    out: list[str] = []
    in_code = False
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if stripped.startswith("```"):
            if not in_code:
                in_code = True
                lang = stripped[3:].strip()
                out.append(f"─── {lang} ───" if lang else "──────────")
            else:
                in_code = False
                out.append("──────────")
            i += 1
            continue
        if in_code:
            out.append(ln)
            i += 1
            continue
        if _is_table_header(lines, i):
            headers, rows, next_i = _parse_table_at(lines, i)
            cleaned_headers = [_strip_inline_md(h) for h in headers]
            cleaned_rows = [[_strip_inline_md(c) for c in r] for r in rows]
            out.extend(_table_to_bullet_lines(cleaned_headers, cleaned_rows, bold_key=False))
            i = next_i
            continue

        m_h = _HEADING_RE.match(stripped)
        if m_h:
            title = _strip_inline_md(m_h.group(2))
            out.append(f"【{title}】")
            i += 1
            continue
        if _HR_RE.match(stripped):
            out.append("──────────")
            i += 1
            continue
        if stripped.startswith(">"):
            quote_body = _strip_inline_md(stripped.lstrip(">").strip())
            out.append(f"▎ {quote_body}" if quote_body else "▎")
            i += 1
            continue
        m_ul = _UL_RE.match(ln)
        if m_ul:
            indent = "  " * (len(m_ul.group(1)) // 2)
            out.append(f"{indent}• {_strip_inline_md(m_ul.group(2))}")
            i += 1
            continue
        m_ol = _OL_RE.match(ln)
        if m_ol:
            indent = "  " * (len(m_ol.group(1)) // 2)
            out.append(f"{indent}{m_ol.group(2)}. {_strip_inline_md(m_ol.group(3))}")
            i += 1
            continue

        out.append(_strip_inline_md(ln))
        i += 1

    # Collapse excessive blank lines
    compact = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    return compact


def has_rich_markdown(text: str) -> bool:
    """Return True if the message contains enough Markdown structure to benefit from a rendered card image."""
    src = (text or "").replace("\r\n", "\n").strip()
    if not src:
        return False
    lines = src.split("\n")
    if "```" in src:
        return True
    for idx in range(len(lines)):
        if _is_table_header(lines, idx):
            return True
        st = lines[idx].strip()
        if _HEADING_RE.match(st):
            return True
        if st.startswith("> "):
            return True
    list_count = sum(1 for ln in lines if _UL_RE.match(ln) or _OL_RE.match(ln))
    if list_count >= 3:
        return True
    has_inline = bool(re.search(r"(\*\*[^*\n]+\*\*|`[^`\n]+`)", src))
    if has_inline and (len(src) >= 140 or len(lines) >= 4):
        return True
    return False


# ---------------------------------------------------------------------------
# Pillow High-DPI Markdown Card Renderer
# ---------------------------------------------------------------------------


@dataclass
class _MdBlock:
    kind: str  # heading | paragraph | code | table | list_item | quote | hr
    text: str = ""
    level: int = 1
    meta: Any = None


def _parse_markdown_blocks(text: str) -> list[_MdBlock]:
    src = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = src.split("\n")
    blocks: list[_MdBlock] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        st = ln.strip()
        if not st:
            i += 1
            continue
        if st.startswith("```"):
            lang = st[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            blocks.append(_MdBlock(kind="code", text="\n".join(code_lines), meta=lang))
            continue
        if _is_table_header(lines, i):
            headers, rows, next_i = _parse_table_at(lines, i)
            blocks.append(_MdBlock(kind="table", meta=(headers, rows)))
            i = next_i
            continue
        m_h = _HEADING_RE.match(st)
        if m_h:
            blocks.append(_MdBlock(kind="heading", level=len(m_h.group(1)), text=_clean_links(m_h.group(2), for_markdown=False)))
            i += 1
            continue
        if _HR_RE.match(st):
            blocks.append(_MdBlock(kind="hr"))
            i += 1
            continue
        if st.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(_clean_links(lines[i].strip().lstrip(">").strip(), for_markdown=False))
                i += 1
            blocks.append(_MdBlock(kind="quote", text="\n".join(q_lines)))
            continue
        m_ul = _UL_RE.match(ln)
        if m_ul:
            indent_lvl = len(m_ul.group(1)) // 2
            blocks.append(_MdBlock(kind="list_item", level=indent_lvl, text=_clean_links(m_ul.group(2), for_markdown=False), meta="•"))
            i += 1
            continue
        m_ol = _OL_RE.match(ln)
        if m_ol:
            indent_lvl = len(m_ol.group(1)) // 2
            blocks.append(_MdBlock(kind="list_item", level=indent_lvl, text=_clean_links(m_ol.group(3), for_markdown=False), meta=f"{m_ol.group(2)}."))
            i += 1
            continue

        para_lines = [_clean_links(ln, for_markdown=False)]
        i += 1
        while i < len(lines):
            nxt = lines[i]
            nxt_st = nxt.strip()
            if (
                not nxt_st
                or nxt_st.startswith("```")
                or nxt_st.startswith(">")
                or _HEADING_RE.match(nxt_st)
                or _HR_RE.match(nxt_st)
                or _UL_RE.match(nxt)
                or _OL_RE.match(nxt)
                or _is_table_header(lines, i)
            ):
                break
            para_lines.append(_clean_links(nxt, for_markdown=False))
            i += 1
        blocks.append(_MdBlock(kind="paragraph", text="\n".join(para_lines)))
    return blocks


def _find_font_path(candidates: list[str]) -> str | None:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    search_dirs = [
        Path(windir) / "Fonts",
        Path("/usr/share/fonts"),
        Path("/System/Library/Fonts"),
    ]
    for cand in candidates:
        p = Path(cand)
        if p.is_file():
            return str(p)
        for d in search_dirs:
            fp = d / cand
            if fp.is_file():
                return str(fp)
    return None


def _load_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _find_font_path(candidates)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: Any) -> float:
    if not text:
        return 0.0
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])


def _tokenize_inline(text: str) -> list[tuple[str, str]]:
    """Split text into [(style, content)] where style is 'normal' | 'bold' | 'code'."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            tokens.append(("normal", text[pos : m.start()]))
        raw = m.group(0)
        if raw.startswith("`") and raw.endswith("`"):
            tokens.append(("code", raw[1:-1]))
        elif (raw.startswith("**") and raw.endswith("**")) or (raw.startswith("__") and raw.endswith("__")):
            tokens.append(("bold", raw[2:-2]))
        elif raw.startswith("*") and raw.endswith("*"):
            tokens.append(("bold", raw[1:-1]))
        else:
            tokens.append(("normal", raw))
        pos = m.end()
    if pos < len(text):
        tokens.append(("normal", text[pos:]))
    return tokens or [("normal", "")]


def _wrap_styled_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    fonts: dict[str, Any],
) -> list[list[tuple[str, str]]]:
    """Wrap multi-line inline-styled text by character width (CJK & Latin friendly)."""
    result: list[list[tuple[str, str]]] = []
    for raw_line in text.split("\n"):
        tokens = _tokenize_inline(raw_line)
        cur_line: list[tuple[str, str]] = []
        cur_w = 0.0
        for style, seg in tokens:
            font = fonts["code"] if style == "code" else (fonts["bold"] if style == "bold" else fonts["regular"])
            pad = 10.0 if style == "code" else 0.0
            buf = ""
            for ch in seg:
                ch_w = _text_width(draw, ch, font)
                extra = pad if not buf else 0.0
                if cur_w + ch_w + extra > max_width and (cur_line or buf):
                    if buf:
                        cur_line.append((style, buf))
                        buf = ""
                    result.append(cur_line)
                    cur_line = []
                    cur_w = 0.0
                    extra = pad
                buf += ch
                cur_w += ch_w + extra
            if buf:
                cur_line.append((style, buf))
        result.append(cur_line)
    return result


def _wrap_plain(draw: ImageDraw.ImageDraw, text: str, max_width: float, font: Any) -> list[str]:
    lines_out: list[str] = []
    for raw_line in text.split("\n"):
        if not raw_line:
            lines_out.append("")
            continue
        buf = ""
        cur_w = 0.0
        for ch in raw_line:
            w = _text_width(draw, ch, font)
            if cur_w + w > max_width and buf:
                lines_out.append(buf)
                buf = ch
                cur_w = w
            else:
                buf += ch
                cur_w += w
        if buf:
            lines_out.append(buf)
    return lines_out or [""]


def render_markdown_card_png(
    text: str,
    *,
    width: int = 860,
    max_height: int = 4200,
) -> bytes:
    """Render Markdown text into a crisp, high-contrast dark-mode PNG card using Pillow."""
    blocks = _parse_markdown_blocks(text)
    if not blocks:
        blocks = [_MdBlock(kind="paragraph", text=text or "")]

    regular_cands = ["msyh.ttc", "Microsoft YaHei.ttf", "simhei.ttf", "NotoSansCJK-Regular.ttc", "DejaVuSans.ttf"]
    bold_cands = ["msyhbd.ttc", "msyh.ttc", "simhei.ttf", "DejaVuSans-Bold.ttf"]
    mono_cands = ["consola.ttf", "CascadiaMono.ttf", "msyh.ttc", "DejaVuSansMono.ttf"]

    fonts = {
        "regular": _load_font(regular_cands, 25),
        "bold": _load_font(bold_cands, 25),
        "code": _load_font(mono_cands, 22),
        "code_block": _load_font(mono_cands, 21),
        "code_lang": _load_font(mono_cands, 17),
        "h1": _load_font(bold_cands, 34),
        "h2": _load_font(bold_cands, 29),
        "h3": _load_font(bold_cands, 26),
        "table_hdr": _load_font(bold_cands, 22),
        "table_cell": _load_font(regular_cands, 22),
    }

    # Colors: sleek twilight/starlight slate palette
    bg_outer = (22, 24, 34)
    bg_card = (30, 33, 46)
    border_card = (58, 64, 88)
    accent_bar = (158, 134, 255)
    c_text = (234, 238, 248)
    c_bold = (255, 255, 255)
    c_h1 = (182, 168, 255)
    c_h2 = (144, 198, 255)
    c_h3 = (176, 218, 255)
    c_muted = (164, 174, 198)
    c_code_bg = (42, 47, 66)
    c_code_fg = (158, 222, 255)
    c_block_bg = (21, 24, 34)
    c_block_border = (54, 61, 84)
    c_tbl_hdr = (44, 50, 72)
    c_tbl_alt = (35, 39, 54)
    c_hr = (64, 70, 94)

    outer_pad = 22
    card_pad_x = 34
    card_pad_y = 30
    content_w = width - 2 * (outer_pad + card_pad_x)
    line_h = 37
    code_line_h = 30

    # Measure pass on a dummy canvas
    dummy = Image.new("RGB", (width, 100), bg_outer)
    mdraw = ImageDraw.Draw(dummy)

    layout_items: list[tuple[str, Any, int]] = []
    cur_y = outer_pad + 8 + card_pad_y  # +8 for top accent strip

    for blk in blocks:
        if blk.kind == "heading":
            fk = "h1" if blk.level == 1 else ("h2" if blk.level == 2 else "h3")
            fnt = fonts[fk]
            wrapped = _wrap_plain(mdraw, _strip_inline_md(blk.text), content_w, fnt)
            lh = 46 if blk.level == 1 else (40 if blk.level == 2 else 36)
            cur_y += 8 if layout_items else 0
            layout_items.append(("heading", (blk.level, wrapped, lh, fnt), cur_y))
            cur_y += len(wrapped) * lh + (14 if blk.level <= 2 else 8)
        elif blk.kind == "hr":
            cur_y += 6
            layout_items.append(("hr", None, cur_y))
            cur_y += 18
        elif blk.kind == "paragraph":
            wrapped = _wrap_styled_lines(mdraw, blk.text, content_w, fonts)
            layout_items.append(("styled", (wrapped, 0), cur_y))
            cur_y += len(wrapped) * line_h + 12
        elif blk.kind == "list_item":
            indent_px = 26 + blk.level * 22
            wrapped = _wrap_styled_lines(mdraw, blk.text, max(160.0, content_w - indent_px), fonts)
            layout_items.append(("list_item", (blk.meta, indent_px, wrapped), cur_y))
            cur_y += len(wrapped) * line_h + 8
        elif blk.kind == "quote":
            wrapped = _wrap_styled_lines(mdraw, blk.text, max(160.0, content_w - 28), fonts)
            layout_items.append(("quote", wrapped, cur_y))
            cur_y += len(wrapped) * line_h + 14
        elif blk.kind == "code":
            lang = str(blk.meta or "")
            wrapped_code = _wrap_plain(mdraw, blk.text, content_w - 32, fonts["code_block"])
            hdr_h = 26 if lang else 0
            box_h = 24 + hdr_h + len(wrapped_code) * code_line_h
            layout_items.append(("code", (lang, wrapped_code, box_h, hdr_h), cur_y))
            cur_y += box_h + 14
        elif blk.kind == "table":
            headers, rows = blk.meta
            ncols = max(1, len(headers))
            col_w = content_w / ncols
            cell_pad_x = 12
            cell_pad_y = 9
            tbl_line_h = 30
            hdr_wrapped = [_wrap_plain(mdraw, _strip_inline_md(h), max(50.0, col_w - 2 * cell_pad_x), fonts["table_hdr"]) for h in headers]
            hdr_h = max(1, max(len(w) for w in hdr_wrapped)) * tbl_line_h + 2 * cell_pad_y
            rows_wrapped: list[tuple[list[list[str]], int]] = []
            total_h = hdr_h
            for r in rows:
                rw = [_wrap_plain(mdraw, _strip_inline_md(r[c] if c < len(r) else ""), max(50.0, col_w - 2 * cell_pad_x), fonts["table_cell"]) for c in range(ncols)]
                rh = max(1, max(len(w) for w in rw)) * tbl_line_h + 2 * cell_pad_y
                rows_wrapped.append((rw, rh))
                total_h += rh
            layout_items.append(("table", (ncols, col_w, hdr_wrapped, hdr_h, rows_wrapped, total_h, cell_pad_x, cell_pad_y, tbl_line_h), cur_y))
            cur_y += total_h + 16

    total_height = min(max_height, max(160, cur_y + card_pad_y + outer_pad))
    img = Image.new("RGB", (width, total_height), bg_outer)
    draw = ImageDraw.Draw(img)

    # Card frame & subtle lavender top bar
    card_rect = (outer_pad, outer_pad, width - outer_pad, total_height - outer_pad)
    draw.rounded_rectangle(card_rect, radius=20, fill=bg_card, outline=border_card, width=2)
    draw.rounded_rectangle((outer_pad + 2, outer_pad + 2, width - outer_pad - 2, outer_pad + 9), radius=4, fill=accent_bar)

    base_x = outer_pad + card_pad_x

    def _draw_styled_lines(lines_tokens: list[list[tuple[str, str]]], x0: int, y0: int, *, default_color: tuple[int, int, int] = c_text) -> None:
        yy = y0
        for line_toks in lines_tokens:
            if yy > total_height - outer_pad - 20:
                return
            xx = float(x0)
            for style, seg in line_toks:
                if style == "code":
                    fnt = fonts["code"]
                    w = _text_width(draw, seg, fnt)
                    draw.rounded_rectangle((xx, yy + 1, xx + w + 10, yy + 31), radius=6, fill=c_code_bg)
                    draw.text((xx + 5, yy + 3), seg, font=fnt, fill=c_code_fg)
                    xx += w + 12
                elif style == "bold":
                    fnt = fonts["bold"]
                    draw.text((xx, yy), seg, font=fnt, fill=c_bold)
                    xx += _text_width(draw, seg, fnt)
                else:
                    fnt = fonts["regular"]
                    draw.text((xx, yy), seg, font=fnt, fill=default_color)
                    xx += _text_width(draw, seg, fnt)
            yy += line_h

    for kind, payload, y in layout_items:
        if y > total_height - outer_pad - 24:
            break
        if kind == "heading":
            lvl, wrapped, lh, fnt = payload
            color = c_h1 if lvl == 1 else (c_h2 if lvl == 2 else c_h3)
            yy = y
            for ln in wrapped:
                draw.text((base_x, yy), ln, font=fnt, fill=color)
                yy += lh
            if lvl <= 2:
                draw.line((base_x, yy + 2, base_x + content_w, yy + 2), fill=c_hr, width=1)
        elif kind == "hr":
            draw.line((base_x, y + 4, base_x + content_w, y + 4), fill=c_hr, width=2)
        elif kind == "styled":
            wrapped, offset_x = payload
            _draw_styled_lines(wrapped, base_x + offset_x, y)
        elif kind == "list_item":
            bullet, indent_px, wrapped = payload
            draw.text((base_x + indent_px - 22, y), str(bullet), font=fonts["bold"], fill=accent_bar)
            _draw_styled_lines(wrapped, base_x + indent_px, y)
        elif kind == "quote":
            wrapped = payload
            qh = len(wrapped) * line_h
            draw.rounded_rectangle((base_x, y + 2, base_x + 5, y + qh - 4), radius=2, fill=accent_bar)
            _draw_styled_lines(wrapped, base_x + 20, y, default_color=c_muted)
        elif kind == "code":
            lang, wrapped_code, box_h, hdr_h = payload
            y2 = min(total_height - outer_pad - 10, y + box_h)
            draw.rounded_rectangle((base_x, y, base_x + content_w, y2), radius=12, fill=c_block_bg, outline=c_block_border, width=1)
            yy = y + 10
            if lang:
                draw.text((base_x + 16, yy), lang, font=fonts["code_lang"], fill=c_muted)
                yy += hdr_h
            for cln in wrapped_code:
                if yy > y2 - 18:
                    break
                draw.text((base_x + 16, yy), cln, font=fonts["code_block"], fill=c_code_fg)
                yy += code_line_h
        elif kind == "table":
            ncols, col_w, hdr_wrapped, hdr_h, rows_wrapped, total_h, cpx, cpy, tlh = payload
            y2 = min(total_height - outer_pad - 10, y + total_h)
            draw.rounded_rectangle((base_x, y, base_x + content_w, y2), radius=10, fill=c_block_bg, outline=c_block_border, width=1)
            draw.rectangle((base_x + 1, y + 1, base_x + content_w - 1, min(y2, y + hdr_h)), fill=c_tbl_hdr)
            for ci, hlines in enumerate(hdr_wrapped):
                cx = base_x + ci * col_w + cpx
                cy = y + cpy
                for hl in hlines:
                    draw.text((cx, cy), hl, font=fonts["table_hdr"], fill=c_bold)
                    cy += tlh
            ry = y + hdr_h
            for ridx, (rw, rh) in enumerate(rows_wrapped):
                if ry >= y2:
                    break
                if ridx % 2 == 1:
                    draw.rectangle((base_x + 1, ry, base_x + content_w - 1, min(y2, ry + rh)), fill=c_tbl_alt)
                draw.line((base_x, ry, base_x + content_w, ry), fill=c_block_border, width=1)
                for ci, clines in enumerate(rw):
                    cx = base_x + ci * col_w + cpx
                    cy = ry + cpy
                    for cl in clines:
                        if cy > y2 - 16:
                            break
                        draw.text((cx, cy), cl, font=fonts["table_cell"], fill=c_text)
                        cy += tlh
                ry += rh
            for ci in range(1, ncols):
                vx = base_x + ci * col_w
                draw.line((vx, y, vx, y2), fill=c_block_border, width=1)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
