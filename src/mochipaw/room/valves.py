from __future__ import annotations

import re
from typing import Any, Sequence

from mochipaw.room.models import RoomMember

SKIP_MARKER = "[[SKIP]]"
DELEGATE_MARKER = "[[DELEGATE]]"
DISCUSS_MARKER = "[[DISCUSS]]"
NEED_DECISION_MARKER = "[[NEED_USER_DECISION]]"
NEED_DECISION_NOTICE = "⏸️ 等待你的决定"

_QQ_MENTION_TAG_RE = re.compile(r"<@!?[^>]+>")
_QQ_EVERYONE_TAG_RE = re.compile(r"<@!?(?:all|everyone)>", re.IGNORECASE)
_EVERYONE_PROSE_RE = re.compile(
    r"(?<![A-Za-z0-9_])@(?:(?:「|【|\"|')(?:全体成员|所有人)(?:」|】|\"|')|全体成员|所有人|(?:all|everyone)(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"(^|\n)([ \t]{0,3})(`{3,}|~{3,})[^\n]*\n.*?(?:\n[ \t]{0,3}\3[ \t]*(?=\n|$)|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\([^)\n]+\)")
_AUTO_OR_BARE_URL_RE = re.compile(r"<https?://[^>\s]+>|https?://[^\s<>()]+")
_ASCII_IDENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ASCII_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")


def _blank_match(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


def strip_qq_mention_tags(
    text: str,
    mentions: Sequence[dict[str, Any]] | None = None,
    *,
    replace_bot_names: bool = False,
) -> str:
    """Remove QQ `<@openid>` / `<@!openid>` tags anywhere in `text`.

    When `replace_bot_names=True`, tags matching an explicitly bot-flagged entry (`bot=True`)
    in `mentions` are rendered as `@name` for AI readability; explicit humans and unknown IDs
    are stripped cleanly so per-app hashed openids never leak into history or dedup keys.
    """
    raw = text or ""
    if not raw or "<@" not in raw:
        return raw.strip()

    bot_names: dict[str, str] = {}
    if replace_bot_names and mentions:
        for item in mentions:
            if not isinstance(item, dict):
                continue
            bf = item.get("bot")
            is_bot = (
                bf is True
                or (isinstance(bf, (int, float)) and not isinstance(bf, bool) and bf != 0)
                or (isinstance(bf, str) and bf.strip().lower() in ("1", "true", "yes", "on"))
            )
            if not is_bot:
                continue
            name = ""
            for nk in ("username", "member_nickname", "nick"):
                cand = str(item.get(nk) or "").strip()
                if cand:
                    name = cand
                    break
            if not name:
                continue
            for tk in ("id", "member_openid", "user_openid"):
                tok = str(item.get(tk) or "").strip()
                if tok:
                    bot_names[tok] = name

    def _sub(match: re.Match[str]) -> str:
        if replace_bot_names:
            inner = match.group(0)[2:-1]
            if inner.startswith("!"):
                inner = inner[1:]
            token = inner.strip()
            if token.lower() in ("all", "everyone"):
                return " @全体成员 "
            name = bot_names.get(token)
            if name:
                return f" @{name} "
        return " "

    cleaned = _QQ_MENTION_TAG_RE.sub(_sub, raw)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def mask_markdown_non_prose(text: str) -> str:
    """Replace fenced code blocks, inline code spans, Markdown links, and URLs with spaces.

    String length and newline offsets are preserved so marker offsets map 1:1 back to `text`.
    """
    if not text:
        return ""
    masked = _FENCE_RE.sub(_blank_match, text)
    masked = _INLINE_CODE_RE.sub(_blank_match, masked)
    masked = _MD_LINK_RE.sub(_blank_match, masked)
    masked = _AUTO_OR_BARE_URL_RE.sub(_blank_match, masked)
    return masked


def is_skip_reply(text: str) -> bool:
    """Return True only when the trimmed reply is strictly `[[SKIP]]`."""
    return (text or "").strip() == SKIP_MARKER


def _strip_prose_marker(text: str, marker: str) -> str:
    if not text or marker not in text:
        return (text or "").strip()
    masked = mask_markdown_non_prose(text)
    mlen = len(marker)
    out_parts: list[str] = []
    cursor = 0
    while True:
        idx = masked.find(marker, cursor)
        if idx < 0:
            out_parts.append(text[cursor:])
            break
        out_parts.append(text[cursor:idx])
        cursor = idx + mlen
    cleaned = "".join(out_parts)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def has_delegate_marker(text: str) -> bool:
    """Return True if `[[DELEGATE]]` appears in Markdown prose (outside code/links)."""
    if DELEGATE_MARKER not in (text or ""):
        return False
    return DELEGATE_MARKER in mask_markdown_non_prose(text)


def strip_delegate_marker(text: str) -> str:
    """Remove `[[DELEGATE]]` from prose only (preserving occurrences inside code/links)."""
    return _strip_prose_marker(text, DELEGATE_MARKER)


def has_discuss_marker(text: str) -> bool:
    """Return True if `[[DISCUSS]]` appears in Markdown prose (outside code/links)."""
    if DISCUSS_MARKER not in (text or ""):
        return False
    return DISCUSS_MARKER in mask_markdown_non_prose(text)


def strip_discuss_marker(text: str) -> str:
    """Remove `[[DISCUSS]]` from prose only (preserving occurrences inside code/links)."""
    return _strip_prose_marker(text, DISCUSS_MARKER)


def has_need_decision_marker(text: str) -> bool:
    """Return True if `[[NEED_USER_DECISION]]` appears in Markdown prose (outside code/links)."""
    if NEED_DECISION_MARKER not in (text or ""):
        return False
    return NEED_DECISION_MARKER in mask_markdown_non_prose(text)


def strip_need_decision_marker(text: str) -> str:
    """Remove `[[NEED_USER_DECISION]]` from prose only (preserving occurrences inside code/links)."""
    return _strip_prose_marker(text, NEED_DECISION_MARKER)


def extract_mentioned_member_ids(
    text: str,
    members: Sequence[RoomMember],
    *,
    exclude_member_id: str = "",
) -> list[str]:
    """Extract referenced `member_id`s from `@name` or `@「name」` in Markdown prose."""
    if not text or not members or "@" not in text:
        return []
    prose = mask_markdown_non_prose(text)
    if "@" not in prose:
        return []

    # Build (folded_name, original_len, is_ascii, member_id) sorted longest-first to avoid prefix collisions.
    candidates: list[tuple[str, int, bool, str]] = []
    for member in members:
        if exclude_member_id and member.member_id == exclude_member_id:
            continue
        for name in member.all_names():
            clean = name.strip()
            if not clean:
                continue
            candidates.append((clean.casefold(), len(clean), bool(_ASCII_IDENT_RE.fullmatch(clean)), member.member_id))
    candidates.sort(key=lambda item: (-item[1], item[0]))
    if not candidates:
        return []

    found: list[tuple[int, str]] = []
    seen_ids: set[str] = set()
    bracket_pairs = (("「", "」"), ("【", "】"), ('"', '"'), ("'", "'"))
    n = len(prose)
    folded_prose = prose.casefold()

    i = 0
    while i < n:
        at = prose.find("@", i)
        if at < 0:
            break
        # Ignore emails / identifiers like user@example.com
        if at > 0 and _ASCII_WORD_CHAR_RE.fullmatch(prose[at - 1]):
            i = at + 1
            continue
        matched_end = -1
        matched_mid = ""
        after = at + 1
        # Check optional paired brackets: @「Name」
        if after < n:
            for open_b, close_b in bracket_pairs:
                if prose[after] == open_b:
                    inner_start = after + 1
                    close_pos = prose.find(close_b, inner_start)
                    if close_pos > inner_start:
                        inner_folded = prose[inner_start:close_pos].strip().casefold()
                        for cname, _clen, _is_ascii, mid in candidates:
                            if inner_folded == cname:
                                matched_mid = mid
                                matched_end = close_pos + 1
                                break
                    break
        # Plain @Name (longest-first; ASCII names require a non-identifier boundary right after)
        if not matched_mid and after < n:
            for cname, clen, is_ascii, mid in candidates:
                if folded_prose.startswith(cname, after):
                    end_pos = after + clen
                    if is_ascii and end_pos < n and _ASCII_WORD_CHAR_RE.fullmatch(prose[end_pos]):
                        continue
                    matched_mid = mid
                    matched_end = end_pos
                    break
        if matched_mid:
            if matched_mid not in seen_ids:
                seen_ids.add(matched_mid)
                found.append((at, matched_mid))
            i = matched_end
        else:
            i = at + 1

    found.sort(key=lambda item: item[0])
    return [mid for _, mid in found]


def has_everyone_mention(
    raw_text: str = "",
    text: str = "",
    raw_mentions: Sequence[dict[str, Any]] | None = None,
) -> bool:
    """Return True when a user group message explicitly invokes `@全体成员` / `@all` / `<@all>`."""
    if raw_text and _QQ_EVERYONE_TAG_RE.search(raw_text):
        return True
    for item in raw_mentions or ():
        if not isinstance(item, dict):
            continue
        if item.get("mention_everyone") is True:
            return True
        if str(item.get("scope") or "").strip().lower() == "all":
            return True
        if str(item.get("id") or "").strip().lower() in ("all", "everyone"):
            return True
    for candidate in (raw_text, text):
        if not candidate or "@" not in candidate:
            continue
        tagless = _QQ_MENTION_TAG_RE.sub(" ", candidate)
        prose = mask_markdown_non_prose(tagless)
        if _EVERYONE_PROSE_RE.search(prose):
            return True
    return False


def resolve_user_explicit_mentions(
    raw_text: str,
    text: str,
    raw_mentions: Sequence[dict[str, Any]],
    reporter_mention_ids: set[str],
    members: Sequence[RoomMember],
) -> list[str]:
    """Resolve explicit user targets from QQ mention metadata, reporter flags, and `@name` text."""
    online_ids = [m.member_id for m in members]
    if online_ids and has_everyone_mention(raw_text, text, raw_mentions):
        return list(online_ids)
    online_set = set(online_ids)
    resolved: list[str] = []

    def _add(mid: str) -> None:
        if mid in online_set and mid not in resolved:
            resolved.append(mid)

    # 1. Bots whose QQ gateway event marked is_mention_me=True
    for mid in online_ids:
        if mid in reporter_mention_ids:
            _add(mid)

    # 2. Structured QQ `mentions` array or raw `<@!bot_user_id>` tags
    mention_tokens: set[str] = set()
    mention_names: set[str] = set()
    for item in raw_mentions or ():
        if not isinstance(item, dict):
            continue
        for key in ("id", "member_openid", "user_openid"):
            val = str(item.get(key) or "").strip()
            if val:
                mention_tokens.add(val)
        # QQ `GROUP_MESSAGE_CREATE` sends a per-app hashed `member_openid` as `id` (not READY's numeric bot id),
        # so also match `username` / `member_nickname` for bot mentions without hijacking explicit human mentions.
        bot_flag = item.get("bot")
        is_explicit_human = (
            bot_flag is False
            or (isinstance(bot_flag, (int, float)) and not isinstance(bot_flag, bool) and bot_flag == 0)
            or (isinstance(bot_flag, str) and bot_flag.strip().lower() in ("0", "false", "no"))
        )
        if not is_explicit_human:
            for key in ("username", "member_nickname", "nick"):
                name_val = str(item.get(key) or "").strip()
                if name_val:
                    mention_names.add(name_val.casefold())
    for member in members:
        buid = (member.bot_user_id or "").strip()
        if buid and (buid in mention_tokens or f"<@!{buid}>" in (raw_text or "") or f"<@{buid}>" in (raw_text or "")):
            _add(member.member_id)
            continue
        if mention_names and any(n.strip().casefold() in mention_names for n in member.all_names() if n.strip()):
            _add(member.member_id)

    # 3. Text `@name` / `@「name」` (strip QQ `<@!...>` tags first so raw IDs don't interfere)
    tagless_raw = _QQ_MENTION_TAG_RE.sub(" ", raw_text or "")
    for mid in extract_mentioned_member_ids(tagless_raw, members):
        _add(mid)
    if text and text != tagless_raw:
        for mid in extract_mentioned_member_ids(text, members):
            _add(mid)

    return resolved
