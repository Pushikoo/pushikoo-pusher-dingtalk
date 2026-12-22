import json
import socket
import threading
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import EndpointConnectionError
from jsonschema import Draft202012Validator
from pushikoo_sdk import Message
from pushikoo_sdk.markdown import (
    Image,
    Text,
    escape,
    format_message,
    split_images,
    to_text,
)
from pushikoo_sdk.testing import plugin_client

import pushikoo_pusher_dingtalk.main as dingtalk
from pushikoo_pusher_dingtalk import DingTalkPusher
from pushikoo_pusher_dingtalk.config import AdapterConfig, InstanceConfig

WARNING_GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "warning_golden.json").read_text(
        encoding="utf-8"
    )
)
TEMPLATE_GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "legacy_template_golden.json").read_text(
        encoding="utf-8"
    )
)


class Response:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def message(body="**hello**"):
    return Message(
        source_id="alarm-1",
        ts="2026-12-21T12:34:00Z",
        title="Alert title",
        author={"name": "Pushikoo"},
        urls=["https://example.org/alert?id=7"],
        body=body,
    )


async def test_manifest_schema_is_compatible_and_credentials_write_only():
    manifest = DingTalkPusher().manifest().model_dump(mode="json")
    Draft202012Validator.check_schema(manifest["config_schema"])
    Draft202012Validator.check_schema(manifest["instance_config_schema"])
    Draft202012Validator(manifest["config_schema"]).validate(
        {
            "oss": {
                "endpoint": "https://oss.example",
                "bucket": "alerts",
                "access_key": "legacy-ak",
                "secret_key": "legacy-sk",
            }
        }
    )
    Draft202012Validator(manifest["instance_config_schema"]).validate(
        {
            "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=legacy-token",
            "secret": "SEC-legacy-signing-key",
        }
    )
    oss = manifest["config_schema"]["$defs"]["OSSConfig"]["properties"]
    instance = manifest["instance_config_schema"]["properties"]
    for field in (
        oss["access_key"],
        oss["secret_key"],
        instance["webhook_url"],
        instance["secret"],
    ):
        assert field["writeOnly"] is True
        assert "default" not in field
    assert manifest["name"] == "pushikoo-pusher-dingtalk"


async def test_markdown_template_and_webhook_timeout(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response({"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(dingtalk.requests, "post", post)
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {
                    "webhook_url": "https://dingtalk.invalid/robot/send?access_token=test-token"
                },
                "timezone": "Asia/Shanghai",
            },
            message=message("Hello **world** [source](https://example.org/detail)"),
        )
        assert response.status_code == 200
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert "test-token" in url
    assert kwargs["timeout"] == dingtalk.REQUEST_TIMEOUT
    payload = kwargs["json"]
    assert payload["msgtype"] == "markdown"
    assert payload["at"] == {}
    assert payload["markdown"]["title"] == "Alert titl"
    assert kwargs["headers"] == dingtalk.WEBHOOK_HEADERS
    text = payload["markdown"]["text"]
    assert "Pushikoo" in text and "Hello **world**" in text
    assert "20:34" in text
    assert "dingtalk://dingtalkclient/page/link?url=" in text


async def test_image_upload_legacy_key_and_short_link(monkeypatch):
    key_data = b"fake png pixels"
    s3 = Mock()
    s3.generate_presigned_url.return_value = "https://oss.example/presigned?token=test"
    monkeypatch.setattr(dingtalk.boto3, "client", lambda *args, **kwargs: s3)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/shorten"):
            return Response({"short_url": "mocks/abc"})
        return Response({"errcode": 0})

    monkeypatch.setattr(dingtalk.requests, "post", post)
    async with plugin_client(DingTalkPusher()) as test:
        file_id = test.host.add_file(key_data, "image/png")
        uri = f"pushikoo://files/{file_id}"
        response = await test.call(
            "/pusher/push",
            context={
                "config": {
                    "oss": {
                        "endpoint": "http://oss.invalid",
                        "bucket": "alerts",
                        "access_key": "test-ak",
                        "secret_key": "test-sk",
                    },
                },
                "instance_config": {"webhook_url": "http://dingtalk.invalid/send"},
                "files": {
                    file_id: test.host.info(file_id) | {"width": 10, "height": 10}
                },
                "proxy": {"http": "http://proxy.invalid:3128"},
            },
            message=message(f"Alert image ![screenshot]({uri})"),
        )
        assert response.status_code == 200
    s3.put_object.assert_called_once()
    args = s3.put_object.call_args.kwargs
    assert args["Bucket"] == "alerts"
    assert args["Key"] == sha256(key_data).hexdigest() + ".png"
    assert args["Body"] == key_data and args["ContentType"] == "image/png"
    assert s3.generate_presigned_url.call_args.kwargs["ExpiresIn"] > 2_000_000_000
    assert calls[0][0] == dingtalk.SHORTURL_BASE + "/shorten"
    assert calls[0][1]["json"]["url"].startswith("https://oss.example/")
    assert calls[0][1]["timeout"] == dingtalk.REQUEST_TIMEOUT
    assert calls[0][1]["proxies"] == {"http": "http://proxy.invalid:3128"}
    body = calls[1][1]["json"]["markdown"]["text"]
    assert f"![screenshot]({dingtalk.SHORTURL_BASE}/mocks/abc)" in body
    assert calls[1][1]["timeout"] == dingtalk.REQUEST_TIMEOUT
    assert calls[1][1]["proxies"] == {"http": "http://proxy.invalid:3128"}


@pytest.mark.parametrize(
    ("errcode", "retryable"),
    [
        (410100, True),
        (130101, True),
        (-1, True),
        (400102, False),
        (400101, False),
        (430101, False),
    ],
)
async def test_dingtalk_error_code_retryability(monkeypatch, errcode, retryable):
    monkeypatch.setattr(
        dingtalk.requests,
        "post",
        lambda *args, **kwargs: Response({"errcode": errcode}),
    )
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://dingtalk.invalid/send"}
            },
            message=message(),
        )
    assert response.json()["code"] == "dingtalk_error"
    assert response.json()["retryable"] is retryable


async def test_webhook_timeout_is_not_automatically_retryable(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise dingtalk.requests.Timeout

    monkeypatch.setattr(dingtalk.requests, "post", timeout)
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://dingtalk.invalid/send"}
            },
            message=message(),
        )
    assert response.json()["code"] == "push_uncertain"
    assert response.json()["retryable"] is False


async def test_invalid_dingtalk_response_is_not_automatically_retryable(monkeypatch):
    class InvalidJsonResponse(Response):
        def json(self):
            raise ValueError("response is not JSON")

    monkeypatch.setattr(
        dingtalk.requests,
        "post",
        lambda *args, **kwargs: InvalidJsonResponse(None),
    )
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://dingtalk.invalid/send"}
            },
            message=message(),
        )
    assert response.json()["code"] == "push_uncertain"
    assert response.json()["retryable"] is False


async def test_connect_timeout_is_retryable(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise dingtalk.requests.ConnectTimeout("connect timeout")

    monkeypatch.setattr(dingtalk.requests, "post", timeout)
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://dingtalk.invalid/send"}
            },
            message=message(),
        )
    assert response.json()["code"] == "dingtalk_unavailable"
    assert response.json()["retryable"] is True


async def test_oss_failure_is_retryable(monkeypatch):
    monkeypatch.setattr(
        dingtalk.boto3,
        "client",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            EndpointConnectionError(endpoint_url="http://oss.invalid")
        ),
    )
    async with plugin_client(DingTalkPusher()) as test:
        file_id = test.host.add_file(b"contents", "image/png")
        response = await test.call(
            "/pusher/push",
            context={
                "config": {
                    "oss": {"endpoint": "http://oss.invalid", "bucket": "alerts"}
                },
                "instance_config": {"webhook_url": "https://dingtalk.invalid/send"},
                "files": {
                    file_id: test.host.info(file_id) | {"width": 10, "height": 10}
                },
            },
            message=message(f"![image](pushikoo://files/{file_id})"),
        )
    assert response.json()["code"] == "oss_unavailable"
    assert response.json()["retryable"] is True


@pytest.mark.parametrize("sample", WARNING_GOLDEN, ids=lambda item: item["id"])
async def test_warning_golden_samples_match_old_struct_text(monkeypatch, sample):
    old_text = sample["old_struct"]["content"][0]["text"]
    body = escape(old_text)
    alert = Message(
        source_id=sample["id"],
        ts="2026-12-21T12:34:00Z",
        title="Pushikoo alert",
        body=body,
    )

    # The Template.v1 title and footer are the only permitted difference from
    # the legacy Struct. The body sent to DingTalk must otherwise be byte-for-byte
    # identical to StructText.asmarkdown() plus the legacy element hardbreak,
    # followed by the hardbreak of the newline Template.v1 adds to text content.
    body_only = format_message(alert, header=lambda _: "", footer=lambda _: "")
    assert split_images(body_only) == [Text(old_text)]
    legacy_markdown = old_text.replace("\n", "  \n") + "  \n"
    new_markdown = dingtalk._dingtalk_markdown(body_only)
    assert new_markdown == legacy_markdown + "  \n"

    calls = []
    monkeypatch.setattr(
        dingtalk.requests,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or Response({"errcode": 0}),
    )
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://example.invalid/send"},
                "timezone": "Asia/Shanghai",
            },
            message=alert,
        )
    assert response.status_code == 200
    sent = calls[0][1]["json"]["markdown"]["text"]
    parts = split_images(sent)
    assert not [part for part in parts if isinstance(part, Image)]
    assert sent == (
        "Pushikoo alert  \n  \n  \n" + legacy_markdown + "  \n  \n20:34  \n"
    )
    assert "&#32;" not in sent
    assert "\\" not in sent


@pytest.mark.parametrize("style", ["lines", "appended"])
@pytest.mark.parametrize("case", TEMPLATE_GOLDEN["cases"], ids=lambda item: item["id"])
async def test_message_layout_matches_legacy_template(monkeypatch, case, style):
    source = case["message"]
    calls = []
    monkeypatch.setattr(
        dingtalk.requests,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or Response({"errcode": 0}),
    )
    async with plugin_client(DingTalkPusher()) as test:
        ids = [
            test.host.add_file(url.encode(), "image/jpeg") for url in source["images"]
        ]
        public = {
            f"pushikoo://files/{key}": url
            for key, url in zip(ids, source["images"], strict=True)
        }
        # OSS upload and short link are mocked: the 0.x output used the public URL.
        monkeypatch.setattr(
            DingTalkPusher, "_upload", lambda self, ctx, uri: public[uri]
        )
        images = [f"![]({uri})" for uri in public]
        text = source["text"]
        if style == "lines":
            # Bilibili and others join text and images with newlines.
            body = "\n".join(([escape(text)] if text else []) + images)
        else:
            # Weibo ends the text with an escaped newline and appends the images.
            body = (escape(text + "\n") if text else "") + "".join(images)
        files = {key: test.host.info(key) | {"width": 1, "height": 1} for key in ids}
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://example.invalid/send"},
                "timezone": TEMPLATE_GOLDEN["timezone"],
                "files": files,
            },
            message=Message(
                source_id=case["id"],
                ts=TEMPLATE_GOLDEN["ts"],
                title=source["title"],
                author={"name": source["author"]},
                details=source["details"],
                urls=source["urls"],
                body=body,
            ),
        )
    assert response.status_code == 200
    sent = calls[0][1]["json"]["markdown"]
    assert sent["text"] == case["legacy"]["text"]
    assert sent["title"] == case["legacy"]["title"]


def test_multiline_json_and_footer_use_dingtalk_markdown():
    alert = Message(
        source_id="multiline-json",
        ts="2026-12-21T12:34:00Z",
        title="JSON alert",
        author={"name": "Pushikoo"},
        urls=["https://example.test/one", "https://example.test/two"],
        body=escape('EventRet:\n{\n    "result": -1,\n    "errMsg": "failed"\n}'),
    )
    assert any(
        token.type == "text" and "\n" in token.content
        for token in dingtalk.walk(dingtalk.parser().parse(alert.body))
    )

    rendered = dingtalk._template_v1(alert, "Asia/Shanghai", alert.body)

    assert rendered == (
        "JSON alert  \n  \n  \n"
        "EventRet:  \n"
        "{  \n"
        '    "result": -1,  \n'
        '    "errMsg": "failed"  \n'
        "}  \n  \n"
        "  \nPushikoo · 20:34  \n"
        "https://example.test/one  \n"
        "https://example.test/two  \n"
    )
    assert "&#32;" not in rendered
    assert "\\" not in rendered


def test_file_image_conversion_preserves_text_whitespace_and_markdown(monkeypatch):
    literal = 'EventRet:\n{\n    "result": -1,\n\t"tab": true,\nkey  value\n\nend'
    source = (
        escape(literal)
        + "\n\n**bold** [link](https://example.test/a) and `code:value`"
        + '\n\n```json\n  "code": true\n```'
    )
    uri = "pushikoo://files/00000000-0000-4000-8000-000000000001"
    public = "https://oss.example/image.png"
    monkeypatch.setattr(DingTalkPusher, "_upload", lambda self, ctx, value: public)
    pusher = DingTalkPusher()

    without_image = dingtalk._dingtalk_markdown(pusher._convert_files(None, source))
    with_image = dingtalk._dingtalk_markdown(
        pusher._convert_files(None, source + f"\n\n![shot]({uri})")
    )

    image = f"![shot]({public})"
    text_with_image, separator, suffix = with_image.partition("  \n  \n" + image)
    assert separator and suffix == "  \n"
    assert text_with_image + "  \n  \n" == without_image
    assert '    "result": -1,' in text_with_image
    assert '\t"tab": true,' in text_with_image
    assert "key  value" in text_with_image
    assert "key  value  \n  \nend" in text_with_image
    assert "**bold**" in text_with_image
    assert "[link](https://example.test/a)" in text_with_image
    assert "code:value" in text_with_image
    assert '```json\n  "code": true\n```' in text_with_image


async def test_image_order_public_passthrough_and_short_links(monkeypatch):
    s3 = Mock()
    s3.generate_presigned_url.side_effect = [
        "https://oss.example/first",
        "https://oss.example/second",
    ]
    monkeypatch.setattr(dingtalk.boto3, "client", lambda *args, **kwargs: s3)
    short_codes = iter(("first", "second"))
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/shorten"):
            return Response({"short_url": next(short_codes)})
        return Response({"errcode": 0})

    monkeypatch.setattr(dingtalk.requests, "post", post)
    async with plugin_client(DingTalkPusher()) as test:
        first = test.host.add_file(b"first", "image/png")
        second = test.host.add_file(b"second", "image/jpeg")
        context = {
            "config": {"oss": {"endpoint": "http://oss.invalid", "bucket": "alerts"}},
            "instance_config": {"webhook_url": "https://example.invalid/send"},
            "files": {
                first: test.host.info(first) | {"width": 1, "height": 1},
                second: test.host.info(second) | {"width": 1, "height": 1},
            },
        }
        body = (
            f"![first](pushikoo://files/{first})\n\n"
            "![public](https://cdn.example.test/public.png)\n\n"
            f"![second](pushikoo://files/{second})"
        )
        response = await test.call(
            "/pusher/push", context=context, message=message(body)
        )
    assert response.status_code == 200
    sent = calls[-1][1]["json"]["markdown"]["text"]
    assert [part.src for part in split_images(sent) if isinstance(part, Image)] == [
        dingtalk.SHORTURL_BASE + "/first",
        "https://cdn.example.test/public.png",
        dingtalk.SHORTURL_BASE + "/second",
    ]
    assert [
        call.kwargs["Key"].rsplit(".", 1)[-1] for call in s3.put_object.call_args_list
    ] == [
        "png",
        "jpg",
    ]


async def test_invalid_and_unavailable_images_degrade_without_dropping_message(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(
        dingtalk.requests,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or Response({"errcode": 0}),
    )
    missing = "00000000-0000-4000-8000-000000000000"
    body = (
        "before\n\n"
        "![public](https://cdn.example.test/good.png)\n\n"
        "![invalid](file:///tmp/private.png)\n\n"
        "![broken](http://example.test:bad/image.png)\n\n"
        f"![missing](pushikoo://files/{missing})\n\n"
        "after"
    )
    async with plugin_client(DingTalkPusher()) as test:
        response = await test.call(
            "/pusher/push",
            context={
                "instance_config": {"webhook_url": "https://example.invalid/send"}
            },
            message=message(body),
        )
    assert response.status_code == 200
    sent = calls[0][1]["json"]["markdown"]["text"]
    images = [part for part in split_images(sent) if isinstance(part, Image)]
    assert [(part.alt, part.src) for part in images] == [
        ("public", "https://cdn.example.test/good.png")
    ]
    plain = to_text(sent)
    assert "[图片：invalid]" in plain
    assert "[图片：broken]" in plain
    assert "[图片：missing]" in plain
    assert "before" in plain and "after" in plain
    assert "file:///tmp/private.png" not in sent
    assert "pushikoo://" not in sent


def test_dingtalk_renderer_preserves_supported_markdown_without_escapes():
    source = """#### Heading

~~strike~~ and `code:value`

- [x] done

| A | B |
| --- | --- |
| one | two |

[space](https://example.test/a b)"""
    rendered = dingtalk._open_links(source)
    assert rendered.startswith(source[: source.index("[space]")])
    assert "#### Heading" in rendered
    assert "~~strike~~" in rendered
    assert "| A | B |" in rendered
    assert "url=https%3A%2F%2Fexample.test%2Fa+b&pc_slide=false" in rendered
    dingtalk_markdown = dingtalk._dingtalk_markdown(
        source + "\n\n![image](https://example.test/image.png)"
    )
    assert "#### Heading" in dingtalk_markdown
    assert "~~strike~~" in dingtalk_markdown
    assert "code:value" in dingtalk_markdown
    assert "`" not in dingtalk_markdown
    assert "| A | B |" in dingtalk_markdown
    assert "[space](https://example.test/a b)" in dingtalk_markdown
    assert "![image](https://example.test/image.png)" in dingtalk_markdown
    assert "\\" not in dingtalk_markdown
    assert "&#" not in dingtalk_markdown


def test_signature_is_refreshed_and_existing_params_replaced():
    secret = "SEC-test"
    signed = dingtalk._signed_webhook(
        "https://dingtalk.invalid/send?encoded=value%2Fwith%2Bescapes&foo=bar&sign=old&timestamp=1",
        secret,
    )
    assert "encoded=value%2Fwith%2Bescapes" in signed
    assert "foo=bar" in signed
    import hmac
    from base64 import b64encode
    from hashlib import sha256
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(signed).query)
    assert query["sign"] != ["old"] and query["timestamp"] != ["1"]
    expected = b64encode(
        hmac.new(
            secret.encode(),
            f"{query['timestamp'][0]}\n{secret}".encode(),
            sha256,
        ).digest()
    ).decode()
    assert query["sign"] == [expected]


def test_model_defaults_keep_old_shape():
    assert AdapterConfig().model_dump() == {
        "oss": {
            "endpoint": "",
            "bucket": "",
            "access_key": "",
            "secret_key": "",
        }
    }
    assert InstanceConfig().model_dump() == {"webhook_url": "", "secret": ""}


@contextmanager
def _tcp_server(handler):
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    stop = threading.Event()

    def loop():
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                handler(conn)
            finally:
                conn.close()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=2)


def _read_request(conn):
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    length = 0
    for line in data.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    header_end = data.find(b"\r\n\r\n") + 4
    while len(data) - header_end < length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _http_response(status, body=b'{"errcode":0}'):
    def handler(conn):
        _read_request(conn)
        conn.sendall(
            f"HTTP/1.1 {status} X\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n".encode()
            + body
        )

    return handler


async def test_real_connection_failures_and_disconnect(monkeypatch):
    monkeypatch.setattr(dingtalk, "REQUEST_TIMEOUT", (0.2, 0.2))
    unused = socket.socket()
    unused.bind(("127.0.0.1", 0))
    refused_port = unused.getsockname()[1]
    unused.close()

    def accept_close(conn):
        _read_request(conn)

    def stall(conn):
        _read_request(conn)
        time.sleep(1)

    for port, code, retryable in [(refused_port, "dingtalk_unavailable", True)]:
        async with plugin_client(DingTalkPusher()) as test:
            response = await test.call(
                "/pusher/push",
                context={
                    "instance_config": {"webhook_url": f"http://127.0.0.1:{port}/send"}
                },
                message=message(),
            )
        assert response.json()["code"] == code
        assert response.json()["retryable"] is retryable

    with _tcp_server(accept_close) as port:
        async with plugin_client(DingTalkPusher()) as test:
            response = await test.call(
                "/pusher/push",
                context={
                    "instance_config": {"webhook_url": f"http://127.0.0.1:{port}/send"}
                },
                message=message(),
            )
    assert response.json()["code"] == "push_uncertain"
    assert response.json()["retryable"] is False
    assert "可能已送达" in response.json()["message"]

    with _tcp_server(stall) as port:
        async with plugin_client(DingTalkPusher()) as test:
            response = await test.call(
                "/pusher/push",
                context={
                    "instance_config": {"webhook_url": f"http://127.0.0.1:{port}/send"}
                },
                message=message(),
            )
    assert response.json()["code"] == "push_uncertain"
    assert response.json()["retryable"] is False


@pytest.mark.parametrize(
    ("status", "body", "code", "retryable"),
    [
        (429, b"{}", "dingtalk_http_error", True),
        (503, b"", "push_uncertain", False),
        (400, b"{}", "dingtalk_http_error", False),
        (200, b"not-json", "push_uncertain", False),
    ],
)
async def test_real_http_status_classification(
    monkeypatch, status, body, code, retryable
):
    monkeypatch.setattr(dingtalk, "REQUEST_TIMEOUT", (0.5, 0.5))
    with _tcp_server(_http_response(status, body)) as port:
        async with plugin_client(DingTalkPusher()) as test:
            response = await test.call(
                "/pusher/push",
                context={
                    "instance_config": {"webhook_url": f"http://127.0.0.1:{port}/send"}
                },
                message=message(),
            )
    assert response.json()["code"] == code
    assert response.json()["retryable"] is retryable
    if code == "push_uncertain":
        assert (
            "已送达" in response.json()["message"]
            or "无法识别" in response.json()["message"]
        )
