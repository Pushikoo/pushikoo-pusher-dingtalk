"""Configuration form translations."""

DATA = {
    "plugin.oss": {
        "zh": {
            "title": "OSS 存储",
            "description": "未配置时，带图片或附件的消息会推送失败；只发文字可以不填。",
        },
        "en": {
            "title": "OSS storage",
            "description": "When not configured, messages with images or attachments "
            "fail to send; leave empty if you only send text.",
        },
        "ja": {
            "title": "OSS ストレージ",
            "description": "未設定の場合、画像や添付ファイルを含むメッセージは送信に失敗します。テキストのみ送る場合は空欄にできます。",
        },
    },
    "plugin.$defs.OSSConfig": {
        "zh": {"title": "OSS 配置", "description": "用于上传图片和附件的 OSS 配置。"},
        "en": {
            "title": "OSS configuration",
            "description": "OSS settings for uploading images and attachments.",
        },
        "ja": {
            "title": "OSS 設定",
            "description": "画像と添付ファイルをアップロードするための OSS 設定です。",
        },
    },
    "plugin.oss.endpoint": {
        "zh": {
            "title": "服务端点",
            "description": "S3 兼容服务端点，需带 `http://` 或 `https://`；一般不用改，仅使用非默认 "
            "S3 服务时填写。",
        },
        "en": {
            "title": "Endpoint",
            "description": "S3-compatible service endpoint including `http://` "
            "or `https://`; usually no change is needed. Fill "
            "it only for a non-default S3 service.",
        },
        "ja": {
            "title": "エンドポイント",
            "description": "`http://` または `https://` を含む S3 "
            "互換サービスエンドポイントです。通常は変更不要で、既定以外の S3 "
            "サービスを使う場合のみ入力します。",
        },
    },
    "plugin.oss.bucket": {
        "zh": {
            "title": "存储桶",
            "description": "存放图片和附件的 OSS 存储桶名称；使用图片或附件功能时填写。",
        },
        "en": {
            "title": "Bucket",
            "description": "OSS bucket name for storing images and attachments; "
            "required when sending them.",
        },
        "ja": {
            "title": "バケット",
            "description": "画像と添付ファイルを保存する OSS バケット名です。画像や添付ファイルを送る場合に入力します。",
        },
    },
    "plugin.oss.access_key": {
        "zh": {
            "title": "AccessKey",
            "description": "OSS 访问密钥 ID，用于上传图片和附件。",
        },
        "en": {
            "title": "AccessKey",
            "description": "OSS access key ID used to upload images and attachments.",
        },
        "ja": {
            "title": "AccessKey",
            "description": "画像と添付ファイルのアップロードに使う OSS のアクセスキー ID です。",
        },
    },
    "plugin.oss.secret_key": {
        "zh": {
            "title": "Secret Key",
            "description": "与 AccessKey 配对的 OSS 访问密钥。",
        },
        "en": {
            "title": "Secret Key",
            "description": "OSS secret key paired with the AccessKey.",
        },
        "ja": {
            "title": "Secret Key",
            "description": "AccessKey と対になる OSS のシークレットキーです。",
        },
    },
    "instance.webhook_url": {
        "zh": {
            "title": "Webhook 地址",
            "description": "钉钉机器人完整的 Webhook 地址（含 "
            "`access_token`），可在群机器人设置中复制；必填，留空无法推送。",
        },
        "en": {
            "title": "Webhook URL",
            "description": "Full DingTalk robot webhook URL including "
            "`access_token`, copied from the group robot "
            "settings. Required; empty values cannot push.",
        },
        "ja": {
            "title": "Webhook URL",
            "description": "`access_token` を含む DingTalk ロボットの完全な Webhook URL "
            "です。グループロボットの設定からコピーできます。必須で、空欄では送信できません。",
        },
    },
    "instance.secret": {
        "zh": {
            "title": "加签密钥",
            "description": "开启加签时填写钉钉机器人密钥（以 `SEC` 开头）；未开启时留空，非 `SEC` 开头的值不会加签。",
        },
        "en": {
            "title": "Signing secret",
            "description": "DingTalk robot secret when signing is enabled (starts "
            "with `SEC`); leave empty when disabled. Values not "
            "starting with `SEC` are sent without a signature.",
        },
        "ja": {
            "title": "署名シークレット",
            "description": "署名が有効な場合は DingTalk ロボットのシークレット（`SEC` "
            "で始まる）を入力します。無効な場合は空欄にします。`SEC` で始まらない値には署名を付けません。",
        },
    },
}


def extra(path: str) -> dict:
    return {"x-i18n": DATA[path]}
