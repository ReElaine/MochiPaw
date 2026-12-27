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


def _load_optional_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | None:
    path = _find_font_path(candidates)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            pass
    return None


# Punctuation prohibited from starting a wrapped line (CJK kinsoku + Latin closing punct)
_NO_LINE_START_PUNCT = frozenset("、，。：；！？）》】」』”’·….,:;!?)]}%")
_NUMERIC_CELL_RE = re.compile(r"^[+-]?\d[\d,./:%×xX\s天小时分钟秒次个件%]*$")


def _is_emoji_codepoint(cp: int) -> bool:
    return (
        0x1F300 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0x2B50, 0x2B55, 0x203C, 0x2049, 0x2139, 0x2194, 0x2195, 0x21A9, 0x21AA, 0x3030, 0x303D, 0x3297, 0x3299)
    )


def _is_cjk_or_non_mono(ch: str) -> bool:
    cp = ord(ch)
    if cp <= 0x024F:
        return False
    # Common box drawing / arrows / math symbols supported by Consolas & CascadiaMono
    if 0x2010 <= cp <= 0x2027 or 0x2190 <= cp <= 0x2199 or 0x2500 <= cp <= 0x257F:
        return False
    return True


def _split_grapheme_clusters(text: str) -> list[str]:
    """Group base characters with trailing variation selectors, combining marks, and ZWJ emoji sequences."""
    clusters: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        cur = ch
        i += 1
        while i < n:
            nxt = text[i]
            ncp = ord(nxt)
            if ncp in (0xFE0F, 0xFE0E, 0x20E3) or 0x1F3FB <= ncp <= 0x1F3FF:
                cur += nxt
                i += 1
            elif ncp == 0x200D and i + 1 < n:
                cur += nxt + text[i + 1]
                i += 2
            else:
                break
        clusters.append(cur)
    return clusters


def _cluster_font_kind(cluster: str, style: str, has_emoji_font: bool) -> str:
    if not cluster:
        return style
    cp0 = ord(cluster[0])
    if _is_emoji_codepoint(cp0):
        return "emoji" if has_emoji_font else "regular"
    if style in ("code", "code_block"):
        if _is_cjk_or_non_mono(cluster[0]):
            return "code_cjk" if style == "code" else "code_block_cjk"
        return style
    if style == "italic":
        if ord(cluster[0]) <= 0x024F:
            return "italic_latin"
        return "regular"
    return style


def _normalize_emoji_cluster(cluster: str) -> str:
    """Strip FE0F/FE0E variation selectors that FreeType without HarfBuzz measures as extra blank glyphs."""
    cleaned = cluster.replace("\ufe0f", "").replace("\ufe0e", "")
    return cleaned or cluster


def _measure_cluster(
    draw: ImageDraw.ImageDraw,
    cluster: str,
    style: str,
    fonts: dict[str, Any],
) -> float:
    if not cluster:
        return 0.0
    fk = _cluster_font_kind(cluster, style, fonts.get("emoji") is not None)
    fnt = fonts.get(fk) or fonts["regular"]
    target = _normalize_emoji_cluster(cluster) if fk == "emoji" else cluster
    try:
        return float(draw.textlength(target, font=fnt))
    except Exception:
        bbox = draw.textbbox((0, 0), target, font=fnt)
        return float(max(0, bbox[2] - bbox[0]))


def _measure_runs(
    draw: ImageDraw.ImageDraw,
    text: str,
    style: str,
    fonts: dict[str, Any],
) -> float:
    if not text:
        return 0.0
    has_emj = fonts.get("emoji") is not None
    total = 0.0
    cur_fk: str | None = None
    cur_buf: list[str] = []
    for cl in _split_grapheme_clusters(text):
        fk = _cluster_font_kind(cl, style, has_emj)
        if fk == cur_fk and fk != "emoji":
            cur_buf.append(cl)
        else:
            if cur_buf and cur_fk is not None:
                fnt = fonts.get(cur_fk) or fonts["regular"]
                seg = "".join(cur_buf)
                total += _text_width(draw, seg, fnt)
            cur_fk = fk
            cur_buf = [cl]
            if fk == "emoji":
                total += _measure_cluster(draw, cl, style, fonts)
                cur_buf = []
                cur_fk = None
    if cur_buf and cur_fk is not None:
        fnt = fonts.get(cur_fk) or fonts["regular"]
        total += _text_width(draw, "".join(cur_buf), fnt)
    return total


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    style: str,
    fonts: dict[str, Any],
    color: tuple[int, int, int],
    *,
    canvas: Image.Image | None = None,
) -> float:
    """Draw mixed Latin/CJK/Emoji text with automatic per-character font fallback; returns drawn width."""
    if not text:
        return 0.0
    has_emj = fonts.get("emoji") is not None
    xx = float(x)
    cur_fk: str | None = None
    cur_buf: list[str] = []

    def _flush() -> None:
        nonlocal xx
        if not cur_buf or cur_fk is None:
            return
        seg = "".join(cur_buf)
        fnt = fonts.get(cur_fk) or fonts["regular"]
        seg_w = _text_width(draw, seg, fnt)
        y_off = 2 if cur_fk in ("code", "code_block") else (1 if cur_fk in ("code_cjk", "code_block_cjk") else 0)
        if style == "italic" and cur_fk == "regular" and canvas is not None:
            # Synthesize crisp oblique slant for CJK italic (Windows YaHei has no italic face)
            shear = 0.20
            pad = 8
            tmp_w = max(1, int(seg_w) + pad * 2 + 6)
            tmp_h = 38
            tmp = Image.new("RGBA", (tmp_w, tmp_h), (0, 0, 0, 0))
            ImageDraw.Draw(tmp).text((pad, 2), seg, font=fnt, fill=(*color, 255))
            # Transform maps dst (xd, yd) -> src (xd + shear * (yd - baseline_mid))
            mid_y = 22.0
            sheared = tmp.transform(
                (tmp_w, tmp_h),
                Image.Transform.AFFINE,
                (1.0, shear, -shear * mid_y, 0.0, 1.0, 0.0),
                resample=Image.Resampling.BICUBIC,
            )
            dest_x = int(round(xx)) - pad
            dest_y = int(round(y + y_off)) - 2
            # Clip cleanly if near left/top canvas edge
            src_x0 = max(0, -dest_x)
            src_y0 = max(0, -dest_y)
            if src_x0 < tmp_w and src_y0 < tmp_h:
                canvas.alpha_composite(sheared, dest=(max(0, dest_x), max(0, dest_y)), source=(src_x0, src_y0))
        else:
            draw.text((xx, y + y_off), seg, font=fnt, fill=color)
        xx += seg_w

    for cl in _split_grapheme_clusters(text):
        fk = _cluster_font_kind(cl, style, has_emj)
        if fk == "emoji":
            _flush()
            cur_buf = []
            cur_fk = None
            efnt = fonts["emoji"]
            emj_glyph = _normalize_emoji_cluster(cl)
            try:
                draw.text((xx, y + 2), emj_glyph, font=efnt, embedded_color=True)
            except Exception:
                draw.text((xx, y + 2), emj_glyph, font=efnt, fill=color)
            xx += _measure_cluster(draw, cl, style, fonts)
        elif fk == cur_fk:
            cur_buf.append(cl)
        else:
            _flush()
            cur_fk = fk
            cur_buf = [cl]
    _flush()
    return xx - float(x)


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: Any) -> float:
    if not text:
        return 0.0
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])


def _tokenize_inline(text: str) -> list[tuple[str, str]]:
    """Split text into [(style, content)] where style is 'normal' | 'bold' | 'italic' | 'code'."""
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
            tokens.append(("italic", raw[1:-1]))
        else:
            tokens.append(("normal", raw))
        pos = m.end()
    if pos < len(text):
        tokens.append(("normal", text[pos:]))
    return tokens or [("normal", "")]


def _split_wrappable_units(text: str, *, preserve_words: bool = True) -> list[str]:
    """Split text into typography-aware wrappable units (keeps Latin/numbers intact & binds kinsoku punct)."""
    clusters = _split_grapheme_clusters(text)
    if not preserve_words:
        return clusters

    units: list[str] = []
    i = 0
    n = len(clusters)
    while i < n:
        cl = clusters[i]
        # Keep ASCII alphanumeric words, decimals (21.0), hyphenated codes (DS-8), and slashes split cleanly
        if len(cl) == 1 and (cl.isascii() and (cl.isalnum() or cl in ("_", "-", "."))):
            buf = [cl]
            i += 1
            while i < n and len(clusters[i]) == 1 and clusters[i].isascii() and (
                clusters[i].isalnum() or clusters[i] in ("_", "-", ".", ":")
            ):
                buf.append(clusters[i])
                i += 1
            word = "".join(buf)
            # Attach trailing no-line-start punctuation right onto the word
            while i < n and clusters[i] in _NO_LINE_START_PUNCT:
                word += clusters[i]
                i += 1
            units.append(word)
        elif cl in _NO_LINE_START_PUNCT and units:
            units[-1] += cl
            i += 1
        else:
            unit = cl
            i += 1
            while i < n and clusters[i] in _NO_LINE_START_PUNCT:
                unit += clusters[i]
                i += 1
            units.append(unit)
    return units


_CODE_PILL_PAD_X = 6.0
_CODE_PILL_GAP_X = 2.0


def _wrap_styled_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    fonts: dict[str, Any],
) -> list[list[tuple[str, str]]]:
    """Wrap multi-line inline-styled text with word awareness, CJK kinsoku, and exact code-pill width."""
    result: list[list[tuple[str, str]]] = []
    for raw_line in text.split("\n"):
        tokens = _tokenize_inline(raw_line)
        cur_line: list[tuple[str, str]] = []
        cur_w = 0.0
        for style, seg in tokens:
            pill_extra = (2.0 * _CODE_PILL_PAD_X + _CODE_PILL_GAP_X) if style == "code" else 0.0
            units = _split_wrappable_units(seg, preserve_words=(style != "code"))
            # For inline code, allow breaking on path separators/commas/spaces cleanly before falling back to chars
            if style == "code":
                code_units: list[str] = []
                buf_c = ""
                for cl in _split_grapheme_clusters(seg):
                    buf_c += cl
                    if cl in ("/", "\\", ",", " ", "(", ")", "=", ":"):
                        code_units.append(buf_c)
                        buf_c = ""
                if buf_c:
                    code_units.append(buf_c)
                units = code_units

            buf = ""
            buf_w = 0.0
            for unit in units:
                uw = _measure_runs(draw, unit, style, fonts)
                needed_pill = pill_extra if not buf else 0.0
                if cur_w + buf_w + uw + needed_pill <= max_width:
                    buf += unit
                    buf_w += uw
                    continue

                # Flush current buffer / line before placing this unit
                if cur_line or buf:
                    if buf:
                        cur_line.append((style, buf))
                        buf = ""
                        buf_w = 0.0
                    result.append(cur_line)
                    cur_line = []
                    cur_w = 0.0

                # If the single unit still fits on a fresh line, place it intact
                if uw + pill_extra <= max_width:
                    buf = unit
                    buf_w = uw
                else:
                    # Single indivisible token wider than max_width: break cleanly by grapheme cluster
                    for cl in _split_grapheme_clusters(unit):
                        cw = _measure_runs(draw, cl, style, fonts)
                        if cur_w + buf_w + cw + pill_extra > max_width and (cur_line or buf):
                            if buf:
                                cur_line.append((style, buf))
                                buf = ""
                                buf_w = 0.0
                            result.append(cur_line)
                            cur_line = []
                            cur_w = 0.0
                        buf += cl
                        buf_w += cw
            if buf:
                cur_line.append((style, buf))
                cur_w += buf_w + pill_extra
        result.append(cur_line)
    return result


def _wrap_plain(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    fonts: dict[str, Any],
    *,
    style: str = "regular",
    preserve_words: bool = True,
) -> list[str]:
    lines_out: list[str] = []
    for raw_line in text.split("\n"):
        if not raw_line:
            lines_out.append("")
            continue
        units = _split_wrappable_units(raw_line, preserve_words=preserve_words)
        buf = ""
        cur_w = 0.0
        for unit in units:
            uw = _measure_runs(draw, unit, style, fonts)
            if cur_w + uw <= max_width:
                buf += unit
                cur_w += uw
                continue
            if buf:
                lines_out.append(buf)
                buf = ""
                cur_w = 0.0
            if uw <= max_width:
                buf = unit
                cur_w = uw
            else:
                for cl in _split_grapheme_clusters(unit):
                    cw = _measure_runs(draw, cl, style, fonts)
                    if cur_w + cw > max_width and buf:
                        lines_out.append(buf)
                        buf = cl
                        cur_w = cw
                    else:
                        buf += cl
                        cur_w += cw
        if buf:
            lines_out.append(buf)
    return lines_out or [""]


def _compute_table_col_widths(
    draw: ImageDraw.ImageDraw,
    headers: list[str],
    rows: list[list[str]],
    content_w: float,
    fonts: dict[str, Any],
    cell_pad_x: float,
) -> list[float]:
    """Allocate table column widths proportionally while keeping compact single-line columns intact."""
    ncols = max(1, len(headers))
    if ncols == 1:
        return [float(content_w)]

    min_w = max(62.0, content_w * min(0.095, 0.72 / ncols))
    max_w = content_w * max(0.46, 1.35 / ncols)
    natural: list[float] = []
    for ci in range(ncols):
        hdr_txt = _strip_inline_md(headers[ci]) if ci < len(headers) else ""
        w_hdr = _measure_runs(draw, hdr_txt, "table_hdr", fonts) + 2.0 * cell_pad_x + 4.0
        cell_ws = [
            _measure_runs(draw, _strip_inline_md(r[ci] if ci < len(r) else ""), "table_cell", fonts)
            + 2.0 * cell_pad_x
            + 4.0
            for r in rows
        ]
        max_cell = max(cell_ws) if cell_ws else w_hdr
        natural.append(max(min_w, max(w_hdr, max_cell)))

    total_nat = sum(natural)
    if total_nat <= 0:
        return [content_w / ncols] * ncols

    if total_nat <= content_w:
        # Everything fits on one line: gently expand proportionally to fill content_w
        widths = [w * (content_w / total_nat) for w in natural]
    else:
        # Protect compact short columns (names, stages, counts, durations) so wide text columns absorb wrapping
        compact_cap = max(112.0, content_w * 0.165)
        compact_idxs = [i for i, w in enumerate(natural) if w <= compact_cap]
        wide_idxs = [i for i in range(ncols) if i not in compact_idxs]
        compact_sum = sum(natural[i] for i in compact_idxs)
        min_wide_reserve = max(content_w * 0.30, len(wide_idxs) * min_w)

        if compact_idxs and wide_idxs and (content_w - compact_sum) >= min_wide_reserve:
            widths = [0.0] * ncols
            for i in compact_idxs:
                widths[i] = natural[i]
            rem_w = content_w - compact_sum
            wide_desired = [min(max_w, natural[i]) for i in wide_idxs]
            wide_total = sum(wide_desired) or 1.0
            for idx_pos, i in enumerate(wide_idxs):
                widths[i] = rem_w * (wide_desired[idx_pos] / wide_total)
        else:
            desired = [min(max_w, w) for w in natural]
            total_desired = sum(desired) or 1.0
            widths = [w * (content_w / total_desired) for w in desired]

    # Enforce min_w floor cleanly
    for _ in range(3):
        deficit = 0.0
        flexible: list[int] = []
        for idx, w in enumerate(widths):
            if w < min_w:
                deficit += min_w - w
                widths[idx] = min_w
            else:
                flexible.append(idx)
        if deficit <= 0.1 or not flexible:
            break
        flex_excess = sum(max(0.0, widths[i] - min_w) for i in flexible)
        if flex_excess <= 0.1:
            break
        for i in flexible:
            take = deficit * (max(0.0, widths[i] - min_w) / flex_excess)
            widths[i] = max(min_w, widths[i] - take)

    diff = content_w - sum(widths)
    if abs(diff) > 0.01:
        widest = max(range(ncols), key=lambda i: widths[i])
        widths[widest] += diff
    return widths


def _is_numeric_column(rows: list[list[str]], col_idx: int) -> bool:
    vals = [_strip_inline_md(r[col_idx]).strip() for r in rows if col_idx < len(r) and _strip_inline_md(r[col_idx]).strip()]
    if not vals:
        return False
    return all(bool(_NUMERIC_CELL_RE.match(v)) for v in vals)


def render_markdown_card_png(
    text: str,
    *,
    width: int = 860,
    max_height: int = 4200,
) -> bytes:
    """Render Markdown text into a refined dark-mode PNG card with CJK/Emoji fallback & adaptive tables."""
    blocks = _parse_markdown_blocks(text)
    if not blocks:
        blocks = [_MdBlock(kind="paragraph", text=text or "")]

    regular_cands = ["msyh.ttc", "Microsoft YaHei.ttf", "simhei.ttf", "NotoSansCJK-Regular.ttc", "DejaVuSans.ttf"]
    bold_cands = ["msyhbd.ttc", "msyh.ttc", "simhei.ttf", "DejaVuSans-Bold.ttf"]
    italic_latin_cands = ["ariali.ttf", "calibrii.ttf", "DejaVuSans-Oblique.ttf", "msyh.ttc"]
    mono_cands = ["CascadiaMono.ttf", "consola.ttf", "DejaVuSansMono.ttf", "msyh.ttc"]
    emoji_cands = ["seguiemj.ttf", "NotoColorEmoji.ttf"]

    fonts: dict[str, Any] = {
        "regular": _load_font(regular_cands, 23),
        "bold": _load_font(bold_cands, 23),
        "italic_latin": _load_font(italic_latin_cands, 23),
        "code": _load_font(mono_cands, 20),
        "code_cjk": _load_font(regular_cands, 20),
        "code_block": _load_font(mono_cands, 20),
        "code_block_cjk": _load_font(regular_cands, 20),
        "code_lang": _load_font(mono_cands, 16),
        "h1": _load_font(bold_cands, 31),
        "h2": _load_font(bold_cands, 26),
        "h3": _load_font(bold_cands, 23),
        "table_hdr": _load_font(bold_cands, 20),
        "table_cell": _load_font(regular_cands, 20),
        "footer": _load_font(regular_cands, 18),
        "emoji": _load_optional_font(emoji_cands, 22),
    }

    # Palette: restrained Linear/Raycast slate dark theme
    bg_outer = (18, 20, 28)
    bg_card = (26, 29, 40)
    border_card = (46, 52, 72)
    accent_subtle = (124, 155, 255)
    c_text = (218, 224, 236)
    c_bold = (245, 247, 252)
    c_italic = (186, 197, 222)
    c_h1 = (244, 246, 252)
    c_h2 = (212, 226, 250)
    c_h3 = (192, 210, 240)
    c_muted = (146, 158, 182)
    c_code_bg = (38, 43, 60)
    c_code_border = (56, 63, 88)
    c_code_fg = (158, 216, 255)
    c_block_bg = (19, 22, 31)
    c_block_border = (45, 51, 70)
    c_tbl_hdr = (36, 41, 58)
    c_tbl_alt = (30, 34, 48)
    c_hr = (48, 54, 74)

    outer_pad = 20
    card_pad_x = 34
    card_pad_y = 30
    content_w = width - 2 * (outer_pad + card_pad_x)
    line_h = 35
    code_line_h = 29

    # Measure pass on dummy canvas
    dummy = Image.new("RGBA", (width, 100), (*bg_outer, 255))
    mdraw = ImageDraw.Draw(dummy)

    layout_items: list[tuple[str, Any, int, int]] = []  # (kind, payload, y, height)
    cur_y = outer_pad + card_pad_y

    for blk in blocks:
        if blk.kind == "heading":
            fk = "h1" if blk.level == 1 else ("h2" if blk.level == 2 else "h3")
            wrapped = _wrap_plain(mdraw, _strip_inline_md(blk.text), content_w, fonts, style=fk)
            lh = 42 if blk.level == 1 else (36 if blk.level == 2 else 32)
            cur_y += 10 if layout_items else 0
            item_h = len(wrapped) * lh + (12 if blk.level <= 2 else 6)
            layout_items.append(("heading", (blk.level, wrapped, lh, fk), cur_y, item_h))
            cur_y += item_h + 6
        elif blk.kind == "hr":
            cur_y += 6
            layout_items.append(("hr", None, cur_y, 14))
            cur_y += 18
        elif blk.kind == "paragraph":
            wrapped = _wrap_styled_lines(mdraw, blk.text, content_w, fonts)
            item_h = len(wrapped) * line_h
            layout_items.append(("styled", (wrapped, 0), cur_y, item_h))
            cur_y += item_h + 12
        elif blk.kind == "list_item":
            bullet_str = str(blk.meta or "•")
            bullet_w = _measure_runs(mdraw, bullet_str, "bold", fonts)
            is_ordered = bullet_str != "•"
            gutter = max(28, int(bullet_w) + 12)
            indent_px = blk.level * 24 + gutter
            wrapped = _wrap_styled_lines(mdraw, blk.text, max(160.0, content_w - indent_px), fonts)
            item_h = len(wrapped) * line_h
            layout_items.append(("list_item", (bullet_str, is_ordered, bullet_w, indent_px, wrapped), cur_y, item_h))
            cur_y += item_h + 8
        elif blk.kind == "quote":
            wrapped = _wrap_styled_lines(mdraw, blk.text, max(160.0, content_w - 24), fonts)
            item_h = len(wrapped) * line_h
            layout_items.append(("quote", wrapped, cur_y, item_h))
            cur_y += item_h + 14
        elif blk.kind == "code":
            lang = str(blk.meta or "")
            wrapped_code = _wrap_plain(
                mdraw,
                blk.text,
                content_w - 32,
                fonts,
                style="code_block",
                preserve_words=False,
            )
            hdr_h = 26 if lang else 0
            box_h = 24 + hdr_h + len(wrapped_code) * code_line_h
            layout_items.append(("code", (lang, wrapped_code, box_h, hdr_h), cur_y, box_h))
            cur_y += box_h + 14
        elif blk.kind == "table":
            headers, rows = blk.meta
            ncols = max(1, len(headers))
            cell_pad_x = 12
            cell_pad_y = 9
            tbl_line_h = 28
            col_widths = _compute_table_col_widths(mdraw, headers, rows, float(content_w), fonts, float(cell_pad_x))
            col_right_align = [_is_numeric_column(rows, ci) for ci in range(ncols)]
            hdr_wrapped = [
                _wrap_plain(
                    mdraw,
                    _strip_inline_md(headers[ci] if ci < len(headers) else ""),
                    max(40.0, col_widths[ci] - 2 * cell_pad_x),
                    fonts,
                    style="table_hdr",
                )
                for ci in range(ncols)
            ]
            hdr_h = max(1, max(len(w) for w in hdr_wrapped)) * tbl_line_h + 2 * cell_pad_y
            rows_wrapped: list[tuple[list[list[str]], int]] = []
            total_h = hdr_h
            for r in rows:
                rw = [
                    _wrap_plain(
                        mdraw,
                        _strip_inline_md(r[ci] if ci < len(r) else ""),
                        max(40.0, col_widths[ci] - 2 * cell_pad_x),
                        fonts,
                        style="table_cell",
                    )
                    for ci in range(ncols)
                ]
                rh = max(1, max(len(w) for w in rw)) * tbl_line_h + 2 * cell_pad_y
                rows_wrapped.append((rw, rh))
                total_h += rh
            layout_items.append(
                (
                    "table",
                    (ncols, col_widths, col_right_align, hdr_wrapped, hdr_h, rows_wrapped, total_h, cell_pad_x, cell_pad_y, tbl_line_h),
                    cur_y,
                    total_h,
                )
            )
            cur_y += total_h + 16

    natural_height = max(160, cur_y + card_pad_y + outer_pad)
    truncated = natural_height > max_height
    total_height = min(max_height, natural_height)
    footer_reserve = 44 if truncated else 0
    content_bottom_limit = total_height - outer_pad - card_pad_y - footer_reserve

    img = Image.new("RGBA", (width, total_height), (*bg_outer, 255))
    draw = ImageDraw.Draw(img)

    # Refined single-border card surface
    card_rect = (outer_pad, outer_pad, width - outer_pad, total_height - outer_pad)
    draw.rounded_rectangle(card_rect, radius=16, fill=(*bg_card, 255), outline=(*border_card, 255), width=1)

    base_x = outer_pad + card_pad_x

    def _draw_styled_lines(
        lines_tokens: list[list[tuple[str, str]]],
        x0: int,
        y0: int,
        *,
        default_color: tuple[int, int, int] = c_text,
    ) -> None:
        yy = y0
        for line_toks in lines_tokens:
            if yy + line_h > content_bottom_limit + 12:
                return
            xx = float(x0)
            for style, seg in line_toks:
                if style == "code":
                    w = _measure_runs(draw, seg, "code", fonts)
                    draw.rounded_rectangle(
                        (xx, yy + 1, xx + w + 2 * _CODE_PILL_PAD_X, yy + 29),
                        radius=6,
                        fill=(*c_code_bg, 255),
                        outline=(*c_code_border, 255),
                        width=1,
                    )
                    _draw_runs(draw, xx + _CODE_PILL_PAD_X, yy + 1, seg, "code", fonts, c_code_fg)
                    xx += w + 2 * _CODE_PILL_PAD_X + _CODE_PILL_GAP_X
                elif style == "bold":
                    xx += _draw_runs(draw, xx, yy, seg, "bold", fonts, c_bold)
                elif style == "italic":
                    xx += _draw_runs(draw, xx, yy, seg, "italic", fonts, c_italic, canvas=img)
                else:
                    xx += _draw_runs(draw, xx, yy, seg, "regular", fonts, default_color)
            yy += line_h

    for kind, payload, y, _item_h in layout_items:
        if y > content_bottom_limit:
            break
        if kind == "heading":
            lvl, wrapped, lh, fk = payload
            color = c_h1 if lvl == 1 else (c_h2 if lvl == 2 else c_h3)
            yy = y
            for ln in wrapped:
                if yy + lh > content_bottom_limit + 12:
                    break
                _draw_runs(draw, base_x, yy, ln, fk, fonts, color)
                yy += lh
            if lvl <= 2 and yy + 4 <= content_bottom_limit + 12:
                draw.line((base_x, yy + 4, base_x + content_w, yy + 4), fill=(*c_hr, 255), width=1)
        elif kind == "hr":
            draw.line((base_x, y + 6, base_x + content_w, y + 6), fill=(*c_hr, 255), width=1)
        elif kind == "styled":
            wrapped, offset_x = payload
            _draw_styled_lines(wrapped, base_x + offset_x, y)
        elif kind == "list_item":
            bullet_str, is_ordered, bullet_w, indent_px, wrapped = payload
            text_x = base_x + indent_px
            bullet_x = (text_x - bullet_w - 10) if is_ordered else (text_x - bullet_w - 11)
            _draw_runs(draw, max(float(base_x), bullet_x), y, bullet_str, "bold", fonts, accent_subtle)
            _draw_styled_lines(wrapped, text_x, y)
        elif kind == "quote":
            wrapped = payload
            qh = min(len(wrapped) * line_h, max(line_h, content_bottom_limit - y))
            draw.rounded_rectangle((base_x, y + 3, base_x + 4, y + qh - 5), radius=2, fill=(*accent_subtle, 255))
            _draw_styled_lines(wrapped, base_x + 18, y, default_color=c_muted)
        elif kind == "code":
            lang, wrapped_code, box_h, hdr_h = payload
            y2 = min(content_bottom_limit + 8, y + box_h)
            if y2 <= y + 20:
                break
            draw.rounded_rectangle(
                (base_x, y, base_x + content_w, y2),
                radius=10,
                fill=(*c_block_bg, 255),
                outline=(*c_block_border, 255),
                width=1,
            )
            yy = y + 10
            if lang:
                draw.text((base_x + 16, yy), lang, font=fonts["code_lang"], fill=(*c_muted, 255))
                yy += hdr_h
            for cln in wrapped_code:
                if yy + code_line_h > y2 - 4:
                    break
                _draw_runs(draw, base_x + 16, yy, cln, "code_block", fonts, c_code_fg)
                yy += code_line_h
        elif kind == "table":
            ncols, col_widths, col_right_align, hdr_wrapped, hdr_h, rows_wrapped, total_h, cpx, cpy, tlh = payload
            visible_h = min(total_h, max(0, content_bottom_limit + 8 - y))
            if visible_h <= hdr_h:
                break
            # Render table onto an RGBA layer and clip cleanly with rounded corners (zero header corner bleed)
            tbl_w = int(content_w)
            tbl_h = int(visible_h)
            tbl_layer = Image.new("RGBA", (tbl_w, tbl_h), (*c_block_bg, 255))
            tdraw = ImageDraw.Draw(tbl_layer)
            tdraw.rectangle((0, 0, tbl_w, min(tbl_h, hdr_h)), fill=(*c_tbl_hdr, 255))

            col_xs = [0.0]
            for cw in col_widths[:-1]:
                col_xs.append(col_xs[-1] + cw)

            for ci, hlines in enumerate(hdr_wrapped):
                cy = cpy
                for hl in hlines:
                    lw = _measure_runs(tdraw, hl, "table_hdr", fonts)
                    cx = (col_xs[ci] + col_widths[ci] - cpx - lw) if col_right_align[ci] else (col_xs[ci] + cpx)
                    _draw_runs(tdraw, cx, cy, hl, "table_hdr", fonts, c_bold)
                    cy += tlh

            ry = hdr_h
            for ridx, (rw, rh) in enumerate(rows_wrapped):
                if ry >= tbl_h:
                    break
                if ridx % 2 == 1:
                    tdraw.rectangle((0, ry, tbl_w, min(tbl_h, ry + rh)), fill=(*c_tbl_alt, 255))
                tdraw.line((0, ry, tbl_w, ry), fill=(*c_block_border, 255), width=1)
                for ci, clines in enumerate(rw):
                    cy = ry + cpy
                    for cl in clines:
                        if cy + tlh > tbl_h + 4:
                            break
                        lw = _measure_runs(tdraw, cl, "table_cell", fonts)
                        cx = (col_xs[ci] + col_widths[ci] - cpx - lw) if col_right_align[ci] else (col_xs[ci] + cpx)
                        _draw_runs(tdraw, cx, cy, cl, "table_cell", fonts, c_text)
                        cy += tlh
                ry += rh

            for ci in range(1, ncols):
                vx = int(round(col_xs[ci]))
                tdraw.line((vx, 0, vx, tbl_h), fill=(*c_block_border, 255), width=1)

            mask = Image.new("L", (tbl_w, tbl_h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, tbl_w - 1, tbl_h - 1), radius=10, fill=255)
            tbl_layer.putalpha(mask)
            img.alpha_composite(tbl_layer, dest=(base_x, y))
            draw.rounded_rectangle(
                (base_x, y, base_x + tbl_w - 1, y + tbl_h - 1),
                radius=10,
                outline=(*c_block_border, 255),
                width=1,
            )

    if truncated:
        fy = total_height - outer_pad - card_pad_y - 16
        draw.line((base_x, fy - 10, base_x + content_w, fy - 10), fill=(*c_hr, 255), width=1)
        _draw_runs(
            draw,
            base_x,
            fy,
            "… 内容较长，余下部分已省略（发送 /md text 可查看完整纯文本）",
            "footer",
            fonts,
            c_muted,
        )

    out_rgb = img.convert("RGB")
    buf = io.BytesIO()
    out_rgb.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
