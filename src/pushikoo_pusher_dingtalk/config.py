from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .i18n import extra

Credential = Annotated[str, Field(repr=False, json_schema_extra={"writeOnly": True})]


class OSSConfig(BaseModel):
    model_config = ConfigDict(json_schema_extra=extra("plugin.$defs.OSSConfig"))
    endpoint: str = Field(
        "",
        description="S3 兼容服务端点，含协议",
        json_schema_extra=extra("plugin.oss.endpoint"),
    )
    bucket: str = Field(
        "",
        description="存放图片和附件的桶",
        json_schema_extra=extra("plugin.oss.bucket"),
    )
    access_key: Credential = Field("", json_schema_extra=extra("plugin.oss.access_key"))
    secret_key: Credential = Field("", json_schema_extra=extra("plugin.oss.secret_key"))


class AdapterConfig(BaseModel):
    oss: OSSConfig = Field(
        default_factory=OSSConfig, json_schema_extra=extra("plugin.oss")
    )


class InstanceConfig(BaseModel):
    webhook_url: Credential = Field(
        "",
        description="机器人完整 Webhook，含 access_token",
        json_schema_extra=extra("instance.webhook_url"),
    )
    secret: Credential = Field(
        "",
        description="加签密钥；未开启加签时留空",
        json_schema_extra=extra("instance.secret"),
    )
