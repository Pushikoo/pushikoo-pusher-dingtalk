"""pushikoo-md-1 to the Markdown subset of DingTalk robot messages."""

import re
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from markdown_it.tree import SyntaxTreeNode
from pushikoo_sdk import Message
from pushikoo_sdk.markdown import escape

# DingTalk needs two trailing spaces for a line break inside a paragraph.
HARD_BREAK = "  \n"
# Characters DingTalk would read as markup in literal text.
_MARKUP = re.compile(r"[\\`*_\[\]<>#~|]")
_LINE_START = re.compile(r"(?m)^(\s*\d*)([-+=.)])(?=\s|$)")


def literal(text: str) -> str:
    """Text that DingTalk shows as is."""
    text = _MARKUP.sub(r"\\\g<0>", text)
    return _LINE_START.sub(lambda m: m[1] + "\\" + m[2], text)


def _longest_run(text: str, char: str) -> int:
    return max((len(run) for run in re.findall(f"{re.escape(char)}+", text)), default=0)


def desktop_link(href: str) -> str:
    """Open http(s) links inside the DingTalk desktop client."""
    if not href.startswith(("http://", "https://")):
        return href
    return (
        "dingtalk://dingtalkclient/page/link?url="
        + quote_plus(href)
        + "&pc_slide=false"
    )


def compose(message: Message, timezone: str) -> str:
    """Title, body and footer as one pushikoo-md-1 document."""
    author = message.author.name if message.author else None
    time = message.ts.astimezone(ZoneInfo(timezone)).strftime("%H:%M")
    meta = " · ".join(value for value in (author, time, *message.details) if value)
    links = [
        f"<{url}>" if re.fullmatch(r"https?://[^\s<>]+", str(url)) else escape(str(url))
        for url in message.urls
        if url
    ]
    footer = "\\\n".join([escape(meta), *links])
    blocks = [escape(message.title or ""), message.body.strip(), footer]
    return "\n\n".join(block for block in blocks if block)


def _inline(node: SyntaxTreeNode) -> str:
    parts = []
    for child in node.children:
        match child.type:
            case "text":
                parts.append(literal(child.content))
            case "code_inline":
                fence = "`" * (_longest_run(child.content, "`") + 1)
                pad = (
                    " "
                    if child.content.startswith("`") or child.content.endswith("`")
                    else ""
                )
                parts.append(f"{fence}{pad}{child.content}{pad}{fence}")
            case "softbreak":
                parts.append(" ")
            case "hardbreak":
                parts.append(HARD_BREAK)
            case "strong":
                parts.append(f"**{_inline(child)}**")
            case "em":
                parts.append(f"*{_inline(child)}*")
            case "s":
                parts.append(f"~~{_inline(child)}~~")
            case "link":
                href = desktop_link(child.attrs["href"])
                parts.append(f"[{_inline(child)}]({href})")
            case "image":
                parts.append(f"![{_inline(child)}]({child.attrs['src']})")
            case "html_inline":
                content = child.content
                if "task-list-item-checkbox" in content:
                    parts.append("[x]" if "checked=" in content else "[ ]")
                else:
                    parts.append(literal(content))
    return "".join(parts)


def _prefix(text: str, first: str, rest: str) -> str:
    lines = text.split("\n")
    return "\n".join(
        (first if index == 0 else rest) + line if line else line
        for index, line in enumerate(lines)
    )


def _block(node: SyntaxTreeNode) -> str:
    match node.type:
        case "paragraph":
            return _inline(node.children[0])
        case "heading":
            return "#" * int(node.tag[1]) + " " + _inline(node.children[0])
        case "bullet_list" | "ordered_list":
            start = int(node.attrs.get("start", 1))
            items = []
            for index, item in enumerate(node.children):
                marker = "- " if node.type == "bullet_list" else f"{start + index}. "
                content = _blocks(item.children, "\n")
                items.append(_prefix(content, marker, " " * len(marker)))
            return "\n".join(items)
        case "blockquote":
            return _prefix(_blocks(node.children), "> ", "> ")
        case "fence" | "code_block":
            fence = "`" * max(3, _longest_run(node.content, "`") + 1)
            language = node.info.split(maxsplit=1)[0] if node.info else ""
            return f"{fence}{language}\n{node.content.rstrip(chr(10))}\n{fence}"
        case "hr":
            return "---"
        case "table":
            rows = []
            for section in node.children:
                for row in section.children:
                    cells = [_inline(cell.children[0]) for cell in row.children]
                    rows.append("| " + " | ".join(cells) + " |")
                    if section.type == "thead":
                        rows.append("| " + " | ".join("---" for _ in cells) + " |")
            return "\n".join(rows)
        case "html_block":
            return HARD_BREAK.join(
                literal(line) for line in node.content.rstrip("\n").split("\n")
            )
    return ""


def _blocks(nodes, separator: str = "\n\n") -> str:
    return separator.join(text for node in nodes if (text := _block(node)))


def render(tokens) -> str:
    """Render tokens from the SDK parser as DingTalk Markdown."""
    return _blocks(SyntaxTreeNode(tokens).children)
