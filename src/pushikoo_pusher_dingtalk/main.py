import re
from datetime import UTC, datetime
from hashlib import sha256
from mimetypes import guess_extension
from urllib.parse import quote_plus, unquote_plus, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import boto3
import requests
from botocore.config import Config as S3ClientConfig
from botocore.exceptions import BotoCoreError, ClientError
from markdown_it.token import Token
from pushikoo_sdk import Message, PluginError, Pusher, create_app
from pushikoo_sdk.context import CallContext
from pushikoo_sdk.markdown import label, parser, serialize, walk
from urllib3.exceptions import (
    ConnectTimeoutError,
    NameResolutionError,
    NewConnectionError,
)

from .config import AdapterConfig, InstanceConfig

EXPIRATION_TIMESTAMP = int(datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp())
REQUEST_TIMEOUT = (5, 10)
SHORTURL_BASE = "https://shorturl.evative7.host"
WEBHOOK_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Connection": "close",
}
RETRYABLE_DINGTALK_CODES = {-1, 410100, 130101}
TRAILING_BREAKS = re.compile(r"(?: *\r?\n)+\Z")
DOWNLOAD_ERROR_CODES = {
    "unknown_file",
    "invalid_file_url",
    "file_transfer",
    "file_integrity",
}


def _signed_webhook(webhook: str, secret: str) -> str:
    if not secret.startswith("SEC"):
        return webhook
    import base64
    import hashlib
    import hmac

    parts = urlsplit(webhook)
    query = [
        item
        for item in parts.query.split("&")
        if item and unquote_plus(item.partition("=")[0]) not in ("timestamp", "sign")
    ]
    timestamp = str(round(datetime.now(UTC).timestamp() * 1000))
    digest = hmac.new(
        secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256
    ).digest()
    query.extend(
        ("timestamp=" + timestamp, "sign=" + quote_plus(base64.b64encode(digest)))
    )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, "&".join(query), parts.fragment)
    )


def _extension(mime: str) -> str:
    if mime == "image/jpeg":
        return ".jpg"
    if mime == "application/octet-stream":
        return ""
    return guess_extension(mime, strict=False) or ""


def _connection_not_established(exc: BaseException) -> bool:
    seen = set()
    stack = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(
            current,
            (
                requests.ConnectTimeout,
                ConnectTimeoutError,
                NameResolutionError,
                NewConnectionError,
                ConnectionRefusedError,
            ),
        ):
            return True
        if isinstance(current, BaseException):
            for attr in ("__cause__", "__context__", "reason"):
                value = getattr(current, attr, None)
                if isinstance(value, BaseException):
                    stack.append(value)
            for arg in getattr(current, "args", ()):
                if isinstance(arg, BaseException):
                    stack.append(arg)
    return False


def _is_http_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _open_links(source: str) -> str:
    """Keep the vendored client's legacy DingTalk desktop-link conversion."""
    return re.sub(
        r"(?<!!)\[.*?\]\((.*?)\)",
        lambda match: match.group(0).replace(
            match.group(1),
            "dingtalk://dingtalkclient/page/link?url="
            + quote_plus(match.group(1))
            + "&pc_slide=false",
        ),
        source,
    )


def _render_dingtalk_inline(tokens: list[Token]) -> str:
    result: list[str] = []
    links: list[str] = []
    for token in tokens:
        match token.type:
            case "text" | "code_inline":
                result.append(token.content.replace("\n", "  \n"))
            case "softbreak" | "hardbreak":
                result.append("  \n")
            case "image":
                alt = _render_dingtalk_inline(token.children or [])
                result.append(f"![{alt}]({token.attrs['src']})")
            case "link_open":
                links.append(token.attrs["href"])
                result.append("[")
            case "link_close":
                result.append(f"]({links.pop()})")
            case "strong_open" | "strong_close":
                result.append("**")
            case "em_open" | "em_close":
                result.append("*")
            case "s_open" | "s_close":
                result.append("~~")
            case "html_inline":
                if 'type="checkbox"' in token.content:
                    result.append("[x]" if "checked=" in token.content else "[ ]")
                else:
                    result.append(token.content)
    return "".join(result)


def _legacy_text(value: str) -> str:
    """StructText.asmarkdown() plus the hardbreak the 0.x pusher added per element."""
    return value.replace("\n", "  \n") + "  \n"


def _close_text(result: list[str]) -> None:
    """End a 0.x text element: Template.v1 gave it one newline before the hardbreak."""
    text = TRAILING_BREAKS.sub("", "".join(result))
    result[:] = [text + "  \n  \n"]


def _legacy_inline(tokens: list[Token], result: list[str], after_image: bool) -> bool:
    """Render a top-level paragraph as 0.x text and image elements."""
    run: list[Token] = []
    depth = 0

    def flush() -> None:
        nonlocal after_image
        if run:
            result.append(_render_dingtalk_inline(run))
            run.clear()
            after_image = False

    for token in tokens:
        if token.type == "image" and not depth:
            flush()
            if not after_image:
                _close_text(result)
            alt = _render_dingtalk_inline(token.children or [])
            result.append(f"![{alt}]({token.attrs['src']})  \n")
            after_image = True
            continue
        if after_image and not run and token.type in ("softbreak", "hardbreak"):
            continue  # The image element already ends its line.
        if token.type == "link_open":
            depth += 1
        elif token.type == "link_close":
            depth -= 1
        run.append(token)
    flush()
    return after_image


def _dingtalk_markdown(source: str) -> str:
    """Render a message body like 0.x Template.v1 content and images.

    Text ends with a blank line and every image with a hardbreak, as the 0.x
    pusher rendered StructText and StructImage. No escapes unsupported by
    DingTalk are emitted.
    """
    result: list[str] = []
    lists: list[dict[str, int | str]] = []
    table_columns = 0
    after_image = False

    tokens = parser(inspect=True).parse(source)
    for index, token in enumerate(tokens):
        # Lists, quotes and tables keep their layout; only plain paragraphs split.
        paragraph = token.level == 1 and tokens[index - 1].type == "paragraph_open"
        match token.type:
            case "inline" if paragraph:
                after_image = _legacy_inline(token.children or [], result, after_image)
            case "inline":
                result.append(_render_dingtalk_inline(token.children or []))
                after_image = False
            case "heading_open":
                result.append(token.markup + " ")
            case "heading_close":
                result.append("\n\n")
            case "paragraph_close" if not token.hidden and not after_image:
                result.append("\n\n")
            case "bullet_list_open":
                lists.append({"marker": "-", "next": 1})
            case "ordered_list_open":
                lists.append({"marker": ".", "next": int(token.attrs.get("start", 1))})
            case "list_item_open":
                current = lists[-1]
                indent = "  " * (len(lists) - 1)
                if current["marker"] == "-":
                    result.append(indent + "- ")
                else:
                    result.append(indent + f"{current['next']}. ")
                    current["next"] = int(current["next"]) + 1
            case "list_item_close":
                result.append("\n")
            case "bullet_list_close" | "ordered_list_close":
                lists.pop()
                if not lists:
                    result.append("\n")
            case "blockquote_open":
                result.append("> ")
            case "blockquote_close":
                result.append("\n")
            case "fence":
                language = token.info.strip().split(maxsplit=1)[0] if token.info else ""
                result.append(f"```{language}\n{token.content}```\n\n")
            case "code_block":
                result.append(token.content + "\n")
            case "hr":
                result.append("---\n\n")
            case "tr_open":
                result.append("| ")
                table_columns = 0
            case "th_open" | "td_open" if table_columns:
                result.append(" ")
            case "th_close" | "td_close":
                result.append(" |")
                table_columns += 1
            case "tr_close":
                result.append("\n")
            case "thead_close":
                result.append(
                    "| " + " | ".join("---" for _ in range(table_columns)) + " |\n"
                )
            case "table_close":
                result.append("\n")

    if after_image:
        return TRAILING_BREAKS.sub("", "".join(result)) + "  \n"
    _close_text(result)
    return result[0]


def _template_v1(message: Message, timezone: str, body: str) -> str:
    """Compose title, body and footer the way the 0.x pusher sent Template.v1."""
    text = _legacy_text(message.title + "\n\n") if message.title else ""
    text += _dingtalk_markdown(body)
    author = message.author.name if message.author else None
    time = message.ts.astimezone(ZoneInfo(timezone)).strftime("%H:%M")
    meta = " · ".join(value for value in (author, time, *message.details) if value)
    urls = [str(url) for url in message.urls if url]
    return text + _legacy_text("\n" + "\n".join([meta, *urls]))


def _image_fallback(token: Token, linked: bool) -> list[Token]:
    description = label(token)
    plain = Token("text", "", 0, content=f"[图片：{description}]")
    source = token.attrs["src"]
    if linked or not _is_http_url(source):
        return [plain]
    return [
        Token("link_open", "a", 1, attrs={"href": source}),
        Token("text", "", 0, content=f"图片：{description}"),
        Token("link_close", "a", -1),
    ]


class DingTalkPusher(Pusher):
    name = "pushikoo-pusher-dingtalk"
    from importlib.metadata import version

    version = version(name)
    config_model = AdapterConfig
    instance_config_model = InstanceConfig
    default_timeout_seconds = 60

    def _s3_client(self, ctx: CallContext[AdapterConfig, InstanceConfig]):
        cfg = ctx.config.oss
        return boto3.client(
            "s3",
            endpoint_url=cfg.endpoint or None,
            aws_access_key_id=cfg.access_key or None,
            aws_secret_access_key=cfg.secret_key or None,
            config=S3ClientConfig(
                signature_version="s3v4",
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                connect_timeout=REQUEST_TIMEOUT[0],
                read_timeout=REQUEST_TIMEOUT[1],
                retries={"max_attempts": 2, "mode": "standard"},
                proxies=ctx.proxy,
            ),
        )

    def _upload(self, ctx: CallContext[AdapterConfig, InstanceConfig], uri: str) -> str:
        data = ctx.download_sync(uri)
        info = ctx.file(uri)
        cfg = ctx.config.oss
        key = sha256(data).hexdigest() + _extension(info.mime)
        try:
            s3 = self._s3_client(ctx)
            s3.put_object(Bucket=cfg.bucket, Key=key, Body=data, ContentType=info.mime)
            expires = max(1, EXPIRATION_TIMESTAMP - int(datetime.now(UTC).timestamp()))
            presigned = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": cfg.bucket, "Key": key},
                ExpiresIn=expires,
            )
        except (BotoCoreError, ClientError, OSError):
            raise PluginError(
                "oss_unavailable", "OSS 文件存储暂时不可用", retryable=True
            ) from None
        base = SHORTURL_BASE
        try:
            response = requests.post(
                f"{base}/shorten",
                json={"url": presigned},
                timeout=REQUEST_TIMEOUT,
                proxies=ctx.proxy,
            )
            response.raise_for_status()
            short_code = response.json()["short_url"]
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise PluginError(
                "shorturl_unavailable", "短链服务暂时不可用", retryable=True
            ) from None
        if not isinstance(short_code, str) or not short_code.strip():
            raise PluginError(
                "shorturl_invalid", "短链服务返回了无效结果", retryable=True
            )
        return f"{base}/{short_code}"

    def _convert_files(self, ctx, source: str) -> str:
        env: dict = {}
        tokens = parser(inspect=True).parse(source, env)
        changed = False

        # File links were not produced by the old Struct warning path, but the new
        # protocol cannot expose pushikoo:// destinations to DingTalk. Give them the
        # same OSS/short-link treatment as protocol file images.
        for token in walk(tokens):
            if token.type == "link_open" and token.attrs["href"].startswith(
                "pushikoo://files/"
            ):
                token.attrs["href"] = self._upload(ctx, token.attrs["href"])
                changed = True

        for block in tokens:
            if block.type != "inline" or not block.children:
                continue
            converted: list[Token] = []
            link_depth = 0
            for token in block.children:
                if token.type == "link_open":
                    link_depth += 1
                    converted.append(token)
                    continue
                if token.type == "link_close":
                    link_depth -= 1
                    converted.append(token)
                    continue
                if token.type != "image":
                    converted.append(token)
                    continue

                uri = token.attrs["src"]
                if uri.startswith("pushikoo://files/"):
                    try:
                        token.attrs["src"] = self._upload(ctx, uri)
                    except PluginError as exc:
                        if exc.error.code not in DOWNLOAD_ERROR_CODES:
                            raise
                        converted.extend(_image_fallback(token, bool(link_depth)))
                    else:
                        converted.append(token)
                    changed = True
                elif _is_http_url(uri):
                    # Legacy behavior: already-public HTTP(S) images pass through.
                    converted.append(token)
                else:
                    converted.extend(_image_fallback(token, bool(link_depth)))
                    changed = True
            block.children = converted

        if changed:
            # serialize() normalizes ordinary text nodes. File conversion must
            # only replace destinations, not collapse literal indentation,
            # tabs, consecutive spaces, or blank lines around them.
            for token in walk(tokens):
                if token.type == "text":
                    token.meta["literal"] = True
            return serialize(tokens, env)
        return source

    def push(self, ctx: CallContext[AdapterConfig, InstanceConfig], message) -> None:
        body = self._convert_files(ctx, message.body)
        body = _template_v1(message, ctx.timezone, body)
        title = body[:10]
        body = _open_links(body)
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": body},
            "at": {},
        }
        webhook = _signed_webhook(
            ctx.instance_config.webhook_url, ctx.instance_config.secret
        )
        try:
            response = requests.post(
                webhook,
                headers=WEBHOOK_HEADERS,
                json=payload,
                timeout=REQUEST_TIMEOUT,
                proxies=ctx.proxy,
            )
            response.raise_for_status()
        except requests.ConnectTimeout:
            raise PluginError(
                "dingtalk_unavailable", "钉钉服务暂时不可用", retryable=True
            ) from None
        except requests.Timeout:
            raise PluginError(
                "push_uncertain",
                "钉钉请求超时，消息可能已送达；请人工核实",
                retryable=False,
            ) from None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status == 429:
                raise PluginError(
                    "dingtalk_http_error",
                    f"钉钉 HTTP 请求失败（{status}）",
                    retryable=True,
                ) from None
            if status >= 500:
                raise PluginError(
                    "push_uncertain",
                    f"钉钉 HTTP 请求失败（{status}）；消息可能已送达，请人工核实",
                    retryable=False,
                ) from None
            raise PluginError(
                "dingtalk_http_error",
                f"钉钉 HTTP 请求失败（{status}）",
                retryable=False,
            ) from None
        except requests.RequestException as exc:
            if _connection_not_established(exc):
                raise PluginError(
                    "dingtalk_unavailable", "钉钉服务暂时不可用", retryable=True
                ) from None
            raise PluginError(
                "push_uncertain",
                "钉钉连接中断，消息可能已送达；请人工核实",
                retryable=False,
            ) from None
        try:
            result = response.json()
            if not isinstance(result, dict) or "errcode" not in result:
                raise ValueError
            errcode = int(result["errcode"])
        except (ValueError, TypeError, AttributeError):
            raise PluginError(
                "push_uncertain",
                "钉钉返回了无法识别的响应；消息可能已送达，请人工核实",
                retryable=False,
            ) from None
        if errcode:
            raise PluginError(
                "dingtalk_error",
                f"钉钉拒绝消息（errcode={errcode}）",
                retryable=errcode in RETRYABLE_DINGTALK_CODES,
            )


app = create_app(DingTalkPusher())
