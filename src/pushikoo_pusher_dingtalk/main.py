from datetime import UTC, datetime
from hashlib import sha256
from mimetypes import guess_extension
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import boto3
import requests
from botocore.config import Config as S3ClientConfig
from botocore.exceptions import BotoCoreError, ClientError
from markdown_it.token import Token
from pushikoo_sdk import PluginError, Pusher, create_app
from pushikoo_sdk.context import CallContext
from pushikoo_sdk.markdown import format_message, parser, serialize, to_text, walk

from .config import AdapterConfig, InstanceConfig

EXPIRATION_TIMESTAMP = int(datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp())
REQUEST_TIMEOUT = (5, 10)
RETRYABLE_DINGTALK_CODES = {-1, 410100, 130101}


def _signed_webhook(webhook: str, secret: str) -> str:
    if not secret.startswith("SEC"):
        return webhook
    import base64
    import hashlib
    import hmac

    parts = urlsplit(webhook)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in ("timestamp", "sign")
    ]
    timestamp = str(int(datetime.now(UTC).timestamp() * 1000))
    digest = hmac.new(
        secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256
    ).digest()
    query.extend(
        (("timestamp", timestamp), ("sign", base64.b64encode(digest).decode()))
    )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def _extension(mime: str) -> str:
    if mime == "image/jpeg":
        return ".jpg"
    if mime == "application/octet-stream":
        return ""
    return guess_extension(mime, strict=False) or ""


def _table_as_paragraphs(tokens: list[Token]) -> list[Token]:
    """Turn GFM tables into ordinary Markdown paragraphs supported by DingTalk."""
    result: list[Token] = []
    index = 0
    while index < len(tokens):
        if tokens[index].type != "table_open":
            result.append(tokens[index])
            index += 1
            continue
        end = index + 1
        depth = 1
        while end < len(tokens) and depth:
            if tokens[end].type in ("table_open", "table_close"):
                depth += tokens[end].nesting
            end += 1
        rows: list[list[list[Token]]] = []
        row: list[list[Token]] | None = None
        cell: list[Token] | None = None
        for token in tokens[index + 1 : end - 1]:
            if token.type == "tr_open":
                row = []
                rows.append(row)
            elif token.type in ("th_open", "td_open"):
                cell = []
                if row is not None:
                    row.append(cell)
            elif token.type == "inline" and cell is not None:
                cell.extend(token.children or [])
            elif token.type in ("th_close", "td_close"):
                cell = None
        headers = (
            [
                to_text(serialize([Token("inline", "", 0, children=cell)]))
                for cell in rows[0]
            ]
            if rows
            else []
        )
        body_rows = rows[1:] if len(rows) > 1 else rows
        for row_cells in body_rows:
            children: list[Token] = []
            for column, contents in enumerate(row_cells):
                if column:
                    children.append(Token("text", "", 0, content="；"))
                header = (
                    headers[column] if len(rows) > 1 and column < len(headers) else ""
                )
                if header:
                    children.append(Token("text", "", 0, content=header + "："))
                children.extend(contents)
            result.extend(
                (
                    Token("paragraph_open", "p", 1, block=True),
                    Token("inline", "", 0, children=children),
                    Token("paragraph_close", "p", -1, block=True),
                )
            )
        index = end
    return result


def _dingtalk_markdown(source: str) -> str:
    env: dict = {}
    tokens = parser().parse(source, env)
    tokens = _table_as_paragraphs(tokens)
    nodes = list(walk(tokens))
    for token in nodes:
        if token.type in ("s_open", "s_close"):
            token.type, token.tag, token.nesting = "text", "", 0
            token.content = ""
        elif token.type in ("heading_open", "heading_close") and token.tag in (
            "h4",
            "h5",
            "h6",
        ):
            token.tag = "h3"
            token.markup = "###"
        elif (
            token.type == "list_item_open"
            and token.attrs.get("class") == "task-list-item"
        ):
            token.attrs.pop("class", None)
    for token in nodes:
        if token.type == "html_inline" and "task-list-item-checkbox" in token.content:
            token.type, token.tag, token.nesting = "text", "", 0
            token.content = "[x] " if "checked" in token.content else "[ ] "
    from pushikoo_sdk.markdown import rewrite

    return serialize(rewrite(tokens, None, False), env).strip()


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
        base = ctx.config.shorturl_base.rstrip("/")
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
        if urlsplit(short_code).scheme in ("http", "https"):
            return short_code
        return f"{base}/{short_code.lstrip('/')}"

    def _convert_files(self, ctx, source: str) -> str:
        env: dict = {}
        tokens = parser().parse(source, env)
        for token in walk(tokens):
            if token.type not in ("image", "link_open"):
                continue
            attr = "src" if token.type == "image" else "href"
            uri = token.attrs[attr]
            if not uri.startswith("pushikoo://files/"):
                if token.type == "image":
                    raise PluginError(
                        "invalid_image", "钉钉图片必须来自 Pushikoo 文件库"
                    )
                continue
            token.attrs[attr] = self._upload(ctx, uri)
        for token in walk(tokens):
            if token.type == "link_open" and (url := token.attrs["href"]).startswith(
                ("http://", "https://")
            ):
                token.attrs["href"] = (
                    "dingtalk://dingtalkclient/page/link?url="
                    + quote(url, safe="")
                    + "&pc_slide=false"
                )
        return serialize(tokens, env).strip()

    def push(self, ctx: CallContext[AdapterConfig, InstanceConfig], message) -> None:
        body = _dingtalk_markdown(format_message(message))
        body = self._convert_files(ctx, body)
        title_source = message.title or to_text(message.body).strip().splitlines()[0:1]
        title = (
            title_source
            if isinstance(title_source, str)
            else (title_source[0] if title_source else "Pushikoo")
        )
        title = title.strip()[:20] or "Pushikoo"
        payload = {"msgtype": "markdown", "markdown": {"title": title, "text": body}}
        webhook = _signed_webhook(
            ctx.instance_config.webhook_url, ctx.instance_config.secret
        )
        try:
            response = requests.post(
                webhook, json=payload, timeout=REQUEST_TIMEOUT, proxies=ctx.proxy
            )
            response.raise_for_status()
        except requests.Timeout:
            raise PluginError(
                "push_uncertain",
                "钉钉请求超时，消息可能已送达；请人工核实",
                retryable=False,
            ) from None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            raise PluginError(
                "dingtalk_http_error",
                f"钉钉 HTTP 请求失败（{status}）",
                retryable=status == 429 or status >= 500,
            ) from None
        except requests.RequestException:
            raise PluginError(
                "dingtalk_unavailable", "钉钉服务暂时不可用", retryable=True
            ) from None
        try:
            result = response.json()
            if not isinstance(result, dict) or "errcode" not in result:
                raise ValueError
            errcode = int(result["errcode"])
        except (ValueError, TypeError, AttributeError):
            raise PluginError(
                "dingtalk_invalid_response", "钉钉返回了无法识别的响应", retryable=True
            ) from None
        if errcode:
            raise PluginError(
                "dingtalk_error",
                f"钉钉拒绝消息（errcode={errcode}）",
                retryable=errcode in RETRYABLE_DINGTALK_CODES,
            )


app = create_app(DingTalkPusher())
