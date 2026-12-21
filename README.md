# pushikoo-pusher-dingtalk

Pushikoo protocol-1 pusher. Runs as a container and sends messages through a DingTalk custom-robot webhook as Markdown. The SDK default template contributes title, author, timestamp and original links. Pushikoo images and file links are downloaded from the host's authenticated internal URL, uploaded to OSS under the legacy SHA-256-plus-extension object key, presigned through 2099-12-31, then shortened using the configurable short-link service.

## Configuration

Plugin configuration keeps the old field structure and names:

| Field | Meaning |
| --- | --- |
| oss.endpoint | S3-compatible OSS endpoint URL |
| oss.bucket | Target bucket |
| oss.access_key | OSS access key (write-only) |
| oss.secret_key | OSS secret key (write-only) |
| shorturl_base | Short-link service root; defaults to https://shorturl.evative7.host |

Instance configuration keeps webhook_url (the complete robot URL including access_token, write-only) and secret (signature secret, write-only). The plugin-level oss object still defaults to an empty OSS configuration. Leave secret empty when signature verification is not enabled; when configured, timestamp and sign query parameters are regenerated for each send.

The service is stateless and needs no plugin or instance data volume. Do not use production credentials in test fixtures.

## Image and verification

Image: ghcr.io/pushikoo/pushikoo-pusher-dingtalk:rewrite

The rewrite workflow runs unit tests and protocol conformance against isolated DingTalk, OSS and short-link mocks before publishing.

    uv sync --locked
    uv run ruff check
    uv run ruff format --check
    uv run pytest -q
    docker build -t pushikoo-pusher-dingtalk:local .

A DingTalk webhook timeout is reported as push_uncertain and is not automatically retried: confirm whether the message arrived before manually resending. Rate limits are retryable; invalid credentials, disabled/missing bots and invalid message content are not.

Licensed under AGPL-3.0-only.
