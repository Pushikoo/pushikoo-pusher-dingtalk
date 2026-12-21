from typing import Annotated

from pydantic import BaseModel, Field

Credential = Annotated[str, Field(repr=False, json_schema_extra={"writeOnly": True})]


class OSSConfig(BaseModel):
    endpoint: str = Field("", description="S3 兼容服务端点，含协议")
    bucket: str = Field("", description="存放图片和附件的桶")
    access_key: Credential = ""
    secret_key: Credential = ""


class AdapterConfig(BaseModel):
    oss: OSSConfig = Field(default_factory=OSSConfig)
    shorturl_base: str = Field(
        "https://shorturl.evative7.host", description="短链服务根地址（不含 /shorten）"
    )


class InstanceConfig(BaseModel):
    webhook_url: Credential = Field(
        "", description="机器人完整 Webhook，含 access_token"
    )
    secret: Credential = Field("", description="加签密钥；未开启加签时留空")
