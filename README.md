# pushikoo-pusher-dingtalk

[Pushikoo](https://github.com/Pushikoo/Pushikoo) pusher for DingTalk custom robots. Messages are sent as Markdown.

## Configuration

| Scope | Field | Meaning |
|---|---|---|
| Plugin | `oss.endpoint` | S3-compatible endpoint including the scheme |
| Plugin | `oss.bucket` | Bucket for images and attachments |
| Plugin | `oss.access_key`, `oss.secret_key` | Credentials of the bucket |
| Instance | `webhook_url` | Complete webhook URL of the robot, including `access_token` |
| Instance | `secret` | Signing secret. Leave empty if the robot does not use signatures |

## Files

DingTalk needs public addresses. The plugin uploads images and attachments to the bucket, using the SHA-256 and file extension as object name, creates a signed link valid until the end of 2099 and shortens it with `https://shorturl.evative7.host`. Anyone with the link can open the file. If the file cannot be downloaded from the host, the image becomes text.

## Errors

| Situation | Result |
|---|---|
| No connection, HTTP 429, DingTalk rate limit | Retryable |
| Read timeout, lost connection, HTTP 5xx, unrecognized response | `push_uncertain`. Check the chat before resending |
| Rejected credentials, robot or content | Not retried |

## Deployment

Add the service to the Compose project of the [Pushikoo](https://github.com/Pushikoo/Pushikoo) host:

```yaml
services:
  dingtalk:
    image: ghcr.io/pushikoo/pushikoo-pusher-dingtalk:<version>
    restart: unless-stopped
    environment:
      PUSHIKOO_URL: http://pushikoo:8000
      PUSHIKOO_PLUGIN_URL: http://dingtalk:8000
      PUSHIKOO_JOIN_SECRET: ${PUSHIKOO_JOIN_SECRET}
```

`PUSHIKOO_JOIN_SECRET` is the registration secret of the host. The plugin registers itself; do not publish its port. The plugin keeps no state and needs no volume.

## Development

```sh
uv sync --locked
uv run ruff check && uv run ruff format --check
uv run pytest -q
docker build -t pushikoo-pusher-dingtalk:local .
```

Tests use the SDK's fake host and mocked HTTP responses. The mock services in `test/mock/` replace DingTalk, the object storage and the URL shortener. CI also runs the [conformance checker](https://github.com/Pushikoo/Pushikoo/blob/main/protocol/README.md#conformance-checker) against the image. A `vX.Y.Z` tag publishes the image and creates a GitHub release.
