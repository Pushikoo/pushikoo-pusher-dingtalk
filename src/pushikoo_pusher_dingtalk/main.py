from datetime import UTC, datetime
from hashlib import sha256
from mimetypes import guess_extension
from urllib.parse import quote_plus, unquote_plus, urlsplit, urlunsplit

import boto3
import requests
from botocore.config import Config as S3ClientConfig
from botocore.exceptions import BotoCoreError, ClientError
from markdown_it.token import Token
from pushikoo_sdk import PluginError, Pusher, create_app
from pushikoo_sdk.context import CallContext
from pushikoo_sdk.markdown import parser, to_text, walk
from urllib3.exceptions import (
    ConnectTimeoutError,
    NameResolutionError,
    NewConnectionError,
)

from .config import AdapterConfig, InstanceConfig
from .render import compose, render

EXPIRATION_TIMESTAMP = int(datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp())
REQUEST_TIMEOUT = (5, 10)
SHORTURL_BASE = "https://shorturl.evative7.host"
WEBHOOK_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Connection": "close",
}
RETRYABLE_DINGTALK_CODES = {-1, 410100, 130101}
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


def _label(image: Token) -> str:
    return "".join(
        t.content
        for t in walk(image.children or [])
        if t.type in ("text", "code_inline")
    )


def _image_fallback(token: Token, linked: bool) -> list[Token]:
    description = _label(token)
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

    def _convert_files(self, ctx, tokens: list[Token]) -> None:
        """Replace file and image destinations in place; DingTalk cannot fetch pushikoo://."""

        # File links were not produced by the old Struct warning path, but the new
        # protocol cannot expose pushikoo:// destinations to DingTalk. Give them the
        # same OSS/short-link treatment as protocol file images.
        for token in walk(tokens):
            if token.type == "link_open" and token.attrs["href"].startswith(
                "pushikoo://files/"
            ):
                token.attrs["href"] = self._upload(ctx, token.attrs["href"])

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
                elif _is_http_url(uri):
                    # Already public HTTP(S) images pass through.
                    converted.append(token)
                else:
                    converted.extend(_image_fallback(token, bool(link_depth)))
            block.children = converted

    def push(self, ctx: CallContext[AdapterConfig, InstanceConfig], message) -> None:
        document = compose(message, ctx.timezone)
        tokens = parser(inspect=True).parse(document)
        self._convert_files(ctx, tokens)
        body = render(tokens)
        title = to_text(document)[:10]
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
