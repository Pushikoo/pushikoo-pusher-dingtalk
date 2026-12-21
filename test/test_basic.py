from hashlib import sha256
from unittest.mock import Mock

import pytest
from botocore.exceptions import EndpointConnectionError
from jsonschema import Draft202012Validator
from pushikoo_sdk import Message
from pushikoo_sdk.testing import plugin_client

import pushikoo_pusher_dingtalk.main as dingtalk
from pushikoo_pusher_dingtalk import DingTalkPusher
from pushikoo_pusher_dingtalk.config import AdapterConfig, InstanceConfig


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
                }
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
    assert payload["markdown"]["title"] == "Alert title"
    text = payload["markdown"]["text"]
    assert "Pushikoo" in text and "Hello **world**" in text
    assert "12-21 12:34 +0000" in text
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
                    "shorturl_base": "http://short.invalid",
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
    assert calls[0][0] == "http://short.invalid/shorten"
    assert calls[0][1]["json"]["url"].startswith("https://oss.example/")
    assert calls[0][1]["timeout"] == dingtalk.REQUEST_TIMEOUT
    assert calls[0][1]["proxies"] == {"http": "http://proxy.invalid:3128"}
    body = calls[1][1]["json"]["markdown"]["text"]
    assert "![screenshot](http://short.invalid/mocks/abc)" in body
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


def test_markdown_downlevels_unsupported_dingtalk_syntax():
    rendered = dingtalk._dingtalk_markdown(
        """#### Heading

~~strike~~

- [x] done

| A | B |
| --- | --- |
| one | two |"""
    )
    assert "####" not in rendered
    assert "~~" not in rendered
    assert "[x]" in rendered
    assert "A：one" in rendered and "B：two" in rendered


def test_signature_is_refreshed_and_existing_params_replaced():
    signed = dingtalk._signed_webhook(
        "https://dingtalk.invalid/send?foo=bar&sign=old&timestamp=1", "SEC-test"
    )
    assert "foo=bar" in signed
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(signed).query)
    assert query["sign"] != ["old"] and query["timestamp"] != ["1"]
    assert "sign=" in signed and "timestamp=" in signed


def test_model_defaults_keep_old_shape():
    assert AdapterConfig().model_dump()["oss"] == {
        "endpoint": "",
        "bucket": "",
        "access_key": "",
        "secret_key": "",
    }
    assert InstanceConfig().model_dump() == {"webhook_url": "", "secret": ""}
