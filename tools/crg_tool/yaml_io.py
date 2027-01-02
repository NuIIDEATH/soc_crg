"""Pure-Python stdlib YAML 1.2 serializer and parser (zero external dependencies).

Designed for human-readable, Git-diff-friendly CRG SSOT specifications and
post-analysis Intermediate Representation (IR) files on air-gapped EDA servers.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

_YAML_BOOL_NULL = {
    "true", "false", "yes", "no", "on", "off", "y", "n", "null", "~",
    ".inf", "+.inf", "-.inf", ".nan", "---", "...",
}
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_LEAD_ZERO_INT_RE = re.compile(r"^[+-]?0[0-9]+$")
_HEX_RE = re.compile(r"^[+-]?0[xX][0-9a-fA-F_]+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+\.[0-9]*(?:[eE][+-]?[0-9]+)?|\.[0-9]+(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)$")
_SAFE_UNQUOTED_RE = re.compile(r"^[A-Za-z0-9_./+~][A-Za-z0-9_./+~ -]*[A-Za-z0-9_./+~]$|^[A-Za-z0-9_.+]$")
_SPECIAL_CHARS_RE = re.compile(r"[:#{}\[\],&*?|<>!=%@`\"'\n\r\t\\]")


def _needs_quotes(s: str) -> bool:
    if not s:
        return True
    if s[0].isspace() or s[-1].isspace():
        return True
    low = s.lower()
    if low in _YAML_BOOL_NULL:
        return True
    if _INT_RE.match(s) or _LEAD_ZERO_INT_RE.match(s) or _HEX_RE.match(s) or _FLOAT_RE.match(s):
        return True
    if _SPECIAL_CHARS_RE.search(s):
        return True
    if s[0] in ("-", "~"):
        return True
    return not bool(_SAFE_UNQUOTED_RE.match(s))


def _fmt_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if math.isnan(val):
            return ".nan"
        if math.isinf(val):
            return ".inf" if val > 0 else "-.inf"
        if val == 0.0:
            return "0.0"
        return repr(val)
    s = str(val)
    if _needs_quotes(s):
        esc = (
            s.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{esc}"'
    return s


def _is_simple_scalar(v: Any) -> bool:
    return v is None or isinstance(v, (bool, int, float, str))


def _can_inline_list(lst: list[Any]) -> bool:
    if not lst:
        return True
    if len(lst) > 6 or not all(_is_simple_scalar(x) for x in lst):
        return False
    rendered = ", ".join(_fmt_scalar(x) for x in lst)
    return len(rendered) <= 72


def _dump_lines(obj: Any, indent: int) -> list[str]:
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return [f"{pad}{{}}"]
        lines: list[str] = []
        for k, v in obj.items():
            ks = _fmt_scalar(str(k))
            if _is_simple_scalar(v):
                lines.append(f"{pad}{ks}: {_fmt_scalar(v)}")
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{ks}: []")
                elif _can_inline_list(v):
                    items = ", ".join(_fmt_scalar(x) for x in v)
                    lines.append(f"{pad}{ks}: [{items}]")
                else:
                    lines.append(f"{pad}{ks}:")
                    lines.extend(_dump_lines(v, indent + 2))
            elif isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{ks}: {{}}")
                else:
                    lines.append(f"{pad}{ks}:")
                    lines.extend(_dump_lines(v, indent + 2))
            else:
                lines.append(f"{pad}{ks}: {_fmt_scalar(str(v))}")
        return lines

    if isinstance(obj, list):
        if not obj:
            return [f"{pad}[]"]
        lines = []
        for item in obj:
            if _is_simple_scalar(item):
                lines.append(f"{pad}- {_fmt_scalar(item)}")
            elif isinstance(item, list):
                if _can_inline_list(item):
                    items = ", ".join(_fmt_scalar(x) for x in item)
                    lines.append(f"{pad}- [{items}]")
                else:
                    lines.append(f"{pad}-")
                    lines.extend(_dump_lines(item, indent + 2))
            elif isinstance(item, dict):
                if not item:
                    lines.append(f"{pad}- {{}}")
                else:
                    sub = _dump_lines(item, indent + 2)
                    # Compact YAML list-of-dicts style: "- first_key: val"
                    first = sub[0][indent + 2 :]
                    lines.append(f"{pad}- {first}")
                    lines.extend(sub[1:])
            else:
                lines.append(f"{pad}- {_fmt_scalar(str(item))}")
        return lines

    return [f"{pad}{_fmt_scalar(obj)}"]


def dump_yaml(data: Any, header_comment: str = "") -> str:
    """Serialize Python dict/list/scalars to clean, human-readable YAML 1.2."""
    lines: list[str] = []
    if header_comment:
        for h in header_comment.splitlines():
            lines.append(f"# {h}" if h else "#")
    lines.extend(_dump_lines(data, 0))
    return "\n".join(lines) + "\n"


# -----------------------------------------------------------------------------
# Pure-Python YAML 1.2 Parser (Block & Flow Mappings/Sequences + Quoted Strings)
# -----------------------------------------------------------------------------

def _is_quote_start(s: str, i: int) -> bool:
    """YAML quoted scalars only open at start of token (never mid-word like Don't or 1'b0)."""
    return i == 0 or s[i - 1] in " \t:,[{"


def _strip_comment(line: str, quote: str = "") -> str:
    in_sq = quote == "'"
    in_dq = quote == '"'
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and in_dq:
            i += 2
            continue
        if ch == "'" and not in_dq:
            if in_sq:
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            elif _is_quote_start(line, i):
                in_sq = True
        elif ch == '"' and not in_sq:
            if in_dq:
                in_dq = False
            elif _is_quote_start(line, i):
                in_dq = True
        elif ch == "#" and not in_sq and not in_dq:
            if i == 0 or line[i - 1].isspace():
                return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _find_mapping_colon(text: str) -> int:
    """Find first top-level ': ' or trailing ':' outside quotes/brackets."""
    in_sq = False
    in_dq = False
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and in_dq:
            i += 2
            continue
        if ch == "'" and not in_dq:
            if in_sq:
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            elif _is_quote_start(text, i):
                in_sq = True
        elif ch == '"' and not in_sq:
            if in_dq:
                in_dq = False
            elif _is_quote_start(text, i):
                in_dq = True
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if i + 1 == n or text[i + 1].isspace():
                    return i
        i += 1
    return -1


def _split_flow_items(inner: str, lineno: int) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and in_dq and i + 1 < n:
            cur.append(ch)
            cur.append(inner[i + 1])
            i += 2
            continue
        if ch == "'" and not in_dq:
            if in_sq:
                if i + 1 < n and inner[i + 1] == "'":
                    cur.append("''")
                    i += 2
                    continue
                in_sq = False
            elif _is_quote_start(inner, i):
                in_sq = True
            cur.append(ch)
        elif ch == '"' and not in_sq:
            if in_dq:
                in_dq = False
            elif _is_quote_start(inner, i):
                in_dq = True
            cur.append(ch)
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
                cur.append(ch)
            elif ch in "]}":
                depth -= 1
                if depth < 0:
                    raise ValueError(f"YAML parse error at line {lineno}: unbalanced '{ch}'")
                cur.append(ch)
            elif ch == "," and depth == 0:
                items.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
        i += 1
    if depth:
        raise ValueError(f"YAML parse error at line {lineno}: unclosed flow collection")
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _is_fully_double_quoted(s: str) -> bool:
    if len(s) < 2 or s[0] != '"' or s[-1] != '"':
        return False
    i = 1
    end = len(s) - 1
    while i < end:
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == '"':
            return False
        i += 1
    return i == end


def _is_fully_single_quoted(s: str) -> bool:
    if len(s) < 2 or s[0] != "'" or s[-1] != "'":
        return False
    i = 1
    end = len(s) - 1
    while i < end:
        if s[i] == "'":
            if i + 1 < end and s[i + 1] == "'":
                i += 2
                continue
            return False
        i += 1
    return i == end


def _parse_scalar_or_flow(raw: str, lineno: int) -> Any:
    s = raw.strip()
    if not s:
        return None
    if _is_fully_double_quoted(s):
        try:
            # Convert YAML-only escapes to JSON equivalents, leaving escaped backslashes intact.
            def yaml_escape(match):
                code = match[1]
                if code.startswith("x"):
                    return "\\u00" + code[1:]
                if code.startswith("U"):
                    return json.dumps(chr(int(code[1:], 16)))[1:-1]
                extra = {"0": "\0", "a": "\a", "v": "\v", "e": "\x1b", "'": "'", " ": " ",
                         "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}
                return json.dumps(extra[code])[1:-1] if code in extra else match[0]
            return json.loads(re.sub(r"\\(x[0-9a-fA-F]{2}|U[0-9a-fA-F]{8}|.)", yaml_escape, s))
        except json.JSONDecodeError as exc:
            raise ValueError(f"YAML parse error at line {lineno}: {exc.msg}") from exc
    if _is_fully_single_quoted(s):
        return s[1:-1].replace("''", "'")
    if s[0] == "[" and s[-1] == "]":
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar_or_flow(tok, lineno) for tok in _split_flow_items(inner, lineno)]
    if s[0] == "{" and s[-1] == "}":
        inner = s[1:-1].strip()
        if not inner:
            return {}
        res: dict[str, Any] = {}
        for tok in _split_flow_items(inner, lineno):
            cpos = _find_mapping_colon(tok)
            if cpos < 0:
                raise ValueError(f"YAML parse error at line {lineno}: invalid flow mapping entry '{tok}'")
            k = _parse_scalar_or_flow(tok[:cpos], lineno)
            v = _parse_scalar_or_flow(tok[cpos + 1 :], lineno)
            ks = str(k)
            if ks in res:
                raise ValueError(f"YAML parse error at line {lineno}: duplicate mapping key '{ks}'")
            res[ks] = v
        return res

    low = s.lower()
    if low in {".nan", ".inf", "+.inf", "-.inf"}:
        return float(low.replace(".", ""))
    if low in {"null", "~"}:
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.match(s):
        return int(s)
    if _FLOAT_RE.match(s):
        return float(s)
    return s


def _preprocess_lines(text: str) -> list[tuple[int, int, str]]:
    """Return list of (lineno, indent, stripped_content) skipping blank/comment lines."""
    out: list[tuple[int, int, str]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        lineno = i
        if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
            raise ValueError(f"YAML parse error at line {lineno}: tabs are not allowed for indentation")
        cleaned = _strip_comment(raw).rstrip()
        stripped = cleaned.lstrip(" ")
        if not stripped or stripped in {"---", "..."}:
            continue
        indent = len(cleaned) - len(stripped)
        while nested := re.match(r"- +(?=-(?: |$))", stripped):
            out.append((lineno, indent, "-"))
            indent += nested.end()
            stripped = stripped[nested.end():]
        value = stripped[1:].lstrip() if stripped.startswith("- ") else stripped
        key_indent = indent + len(stripped) - len(value)
        colon = _find_mapping_colon(value)
        if colon >= 0:
            value = value[colon + 1:].strip()
        if re.fullmatch(r"[|>](?:[-+]?[1-9]?|[1-9][-+])", value):
            block = []
            digit = re.search(r"[1-9]", value)
            parent_indent = key_indent if colon >= 0 else indent
            base = parent_indent + int(digit[0]) if digit else None
            while i < len(lines):
                row = lines[i]
                spaces = len(row) - len(row.lstrip(" "))
                if row.strip():
                    if spaces <= parent_indent or (base is not None and spaces < base):
                        break
                    if base is None:
                        base = spaces
                block.append(row[base:] if row.strip() else "")
                i += 1
            body = "".join(line + "\n" for line in block)
            if value.startswith(">"):
                body = re.sub(r"(?<=\S)\n(?=\S)", " ", body)
                body = re.sub(r"(?<=\S)\n(?=\n+\S)", "", body)
            if "+" not in value:
                body = body.rstrip("\n") + ("\n" if body.strip() and "-" not in value else "")
            stripped = stripped[:-len(value)] + json.dumps(body, ensure_ascii=False)
        elif value.startswith(("[", "{", '"', "'")):
            stack = []
            quote = ""
            while True:
                escaped = False
                for j, ch in enumerate(value):
                    if escaped:
                        escaped = False
                    elif quote:
                        if ch == "\\" and quote == '"':
                            escaped = True
                        elif ch == quote:
                            if ch == "'" and value[j + 1:j + 2] == "'":
                                escaped = True
                            else:
                                quote = ""
                    elif ch in "'\"" and _is_quote_start(value, j):
                        quote = ch
                    elif ch in "[{":
                        stack.append("]" if ch == "[" else "}")
                    elif ch in "]}":
                        if not stack or stack.pop() != ch:
                            raise ValueError(f"YAML parse error at line {lineno}: mismatched flow brackets")
                if not stack and not quote:
                    break
                if i == len(lines):
                    raise ValueError(f"YAML parse error at line {lineno}: unclosed flow collection")
                value = _strip_comment(lines[i], quote).strip()
                if escaped and quote == '"':
                    stripped = stripped[:-1] + value
                else:
                    stripped += " " + value
                i += 1
        out.append((lineno, indent, stripped))
    return out


def _parse_block(
    tokens: list[tuple[int, int, str]],
    idx: int,
    base_indent: int,
) -> tuple[Any, int]:
    if idx >= len(tokens):
        return None, idx
    lineno, indent, content = tokens[idx]
    if content == "-" or content.startswith("- "):
        return _parse_sequence(tokens, idx, indent)
    if _find_mapping_colon(content) >= 0:
        return _parse_mapping(tokens, idx, indent)
    return _parse_scalar_or_flow(content, lineno), idx + 1


def _parse_sequence(
    tokens: list[tuple[int, int, str]],
    idx: int,
    seq_indent: int,
) -> tuple[list[Any], int]:
    items: list[Any] = []
    n = len(tokens)
    while idx < n:
        lineno, indent, content = tokens[idx]
        if indent < seq_indent:
            break
        if indent > seq_indent:
            raise ValueError(f"YAML parse error at line {lineno}: unexpected indentation {indent} in sequence")
        if not (content == "-" or content.startswith("- ")):
            break

        rest = content[1:].lstrip(" ") if len(content) > 1 else ""
        if not rest:
            idx += 1
            if idx < n and tokens[idx][1] > seq_indent:
                val, idx = _parse_block(tokens, idx, tokens[idx][1])
                items.append(val)
            else:
                items.append(None)
            continue

        # Check if "- key: val" starts an inline block mapping inside the sequence
        cpos = _find_mapping_colon(rest)
        if cpos >= 0 and not rest.startswith("{") and not rest.startswith("["):
            item_indent = seq_indent + (len(content) - len(rest))
            # Synthesize a virtual token at item_indent for the first key: val
            sub_tokens = [(lineno, item_indent, rest)]
            j = idx + 1
            while j < n and tokens[j][1] >= item_indent:
                sub_tokens.append(tokens[j])
                j += 1
            mapping, consumed = _parse_mapping(sub_tokens, 0, item_indent)
            items.append(mapping)
            idx = idx + consumed
        else:
            items.append(_parse_scalar_or_flow(rest, lineno))
            idx += 1
    return items, idx


def _parse_mapping(
    tokens: list[tuple[int, int, str]],
    idx: int,
    map_indent: int,
) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    n = len(tokens)
    while idx < n:
        lineno, indent, content = tokens[idx]
        if indent < map_indent:
            break
        if indent > map_indent:
            raise ValueError(f"YAML parse error at line {lineno}: unexpected indentation {indent} in mapping")
        if content == "-" or content.startswith("- "):
            break
        cpos = _find_mapping_colon(content)
        if cpos < 0:
            raise ValueError(f"YAML parse error at line {lineno}: expected 'key: value', got '{content}'")
        key_raw = content[:cpos].strip()
        val_raw = content[cpos + 1 :].strip()
        key = str(_parse_scalar_or_flow(key_raw, lineno))
        if key in mapping:
            raise ValueError(f"YAML parse error at line {lineno}: duplicate key '{key}'")
        idx += 1
        if val_raw:
            mapping[key] = _parse_scalar_or_flow(val_raw, lineno)
        else:
            if idx < n and (
                tokens[idx][1] > map_indent
                or (
                    tokens[idx][1] == map_indent
                    and (tokens[idx][2] == "-" or tokens[idx][2].startswith("- "))
                )
            ):
                val, idx = _parse_block(tokens, idx, tokens[idx][1])
                mapping[key] = val
            else:
                mapping[key] = None
    return mapping, idx


def load_yaml(text: str) -> Any:
    """Parse YAML 1.2 text into Python dict/list/primitives."""
    tokens = _preprocess_lines(text)
    if not tokens:
        return {}
    val, next_idx = _parse_block(tokens, 0, tokens[0][1])
    if next_idx < len(tokens):
        lineno = tokens[next_idx][0]
        raise ValueError(f"YAML parse error at line {lineno}: unexpected trailing content")
    return val
