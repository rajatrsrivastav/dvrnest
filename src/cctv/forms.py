"""Validate dashboard input before saving it or opening any DVR connection."""
from __future__ import annotations

from ipaddress import IPv4Address
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cctv.recording import RecordingSettings

RowID = Annotated[int, Field(gt=0, le=2**63 - 1)]
Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
Unit = Annotated[float, Field(ge=0, le=1)]
Seconds = Annotated[float, Field(ge=0, le=86400)]
Label = Annotated[str, Field(min_length=1, max_length=100)]


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DVRBody(Form):
    dvr_host: str
    dvr_username: str = Field(default="", max_length=100)
    dvr_password: str = Field(default="", max_length=512)
    dvr_rtsp_port: int = Field(default=554, ge=1, le=65535)

    @field_validator("dvr_host")
    @classmethod
    def lan_address(cls, value: str) -> str:
        ip = IPv4Address(value.strip())
        if not (ip.is_private or ip.is_loopback) or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise ValueError("Enter the local DVR IPv4 address")
        return str(ip)


Region = Literal["cn", "de", "i2", "in", "ru", "sg", "tw", "us"]
Identifier = Annotated[str, Field(pattern=r"^[0-9]{1,24}$")]


class XiaomiAccount(Form):
    account_id: Identifier


class XiaomiRegion(XiaomiAccount):
    region: Region


class XiaomiDevice(XiaomiRegion):
    did: Identifier
    model: str = Field(pattern=r"^[a-z0-9_-]+\.(camera|cateye|feeder)\.[a-z0-9_-]+$", max_length=96)
    name: Label


class XiaomiCamera(XiaomiDevice):
    lan_ip: str
    subtype: Literal["auto", "hd", "sd"] = "auto"
    transport: Literal["tcp", "udp"] = "tcp"

    @field_validator("lan_ip")
    @classmethod
    def private_ip(cls, value):
        address = DVRBody.lan_address(value)
        if not address.startswith(("10.", "192.168.")) and not (
            address.startswith("172.") and 16 <= int(address.split(".")[1]) <= 31
        ):
            raise ValueError("Enter a private camera IPv4 address")
        return address


class XiaomiLogin(Form):
    username: Label
    password: str = Field(min_length=1, max_length=512, repr=False)
    region: Region


class XiaomiChallenge(Form):
    challenge: str = Field(pattern=r"^[0-9a-f]{32}$")
    code: str = Field(pattern=r"^[a-zA-Z0-9]{1,24}$", repr=False)


class XiaomiRemove(Form):
    camera_id: RowID


class SetupSession(Form):
    dashboard_password: str = Field(min_length=8, max_length=512, repr=False)


class SetupBody(DVRBody, SetupSession):
    dvr_host: str = ""
    xiaomi: list[XiaomiCamera] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def check_sources(self):
        if self.dvr_host:
            if not self.dvr_username.strip() or not self.dvr_password:
                raise ValueError("Enter the device login")
        elif not self.xiaomi or self.dvr_username or self.dvr_password:
            raise ValueError("Select a video source")
        if len({c.did for c in self.xiaomi}) != len(self.xiaomi):
            raise ValueError("Duplicate device")
        return self


Username = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}$")]


class AccountBody(Form):
    username: Username
    password: str = Field(min_length=8, max_length=512)
    role: Literal["admin", "viewer"] = "viewer"


class LoginBody(Form):
    username: Username = "admin"
    password: str = Field(min_length=1, max_length=512)


class RuleBody(Form):
    id: RowID | None = None
    camera_id: RowID
    name: Label
    object_types: list[Label] = Field(max_length=100)
    start_hour: Clock | None = None
    end_hour: Clock | None = None
    cooldown: Seconds = 30
    enabled: bool = True

    @model_validator(mode="after")
    def hour_pair(self):
        if bool(self.start_hour) != bool(self.end_hour):
            raise ValueError("Set both hours or neither")
        return self


class ZoneBody(RuleBody):
    polygon: list[tuple[Unit, Unit]] = Field(min_length=3, max_length=256)
    min_dwell: Seconds = 0
    loiter_seconds: Seconds | None = None
    crowd_threshold: int | None = Field(default=None, ge=1, le=10000)


class LineBody(RuleBody):
    x1: Unit
    y1: Unit
    x2: Unit
    y2: Unit


class Window(Form):
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(min_length=1, max_length=7)
    start: Clock
    end: Clock


class ArmBody(Form):
    arm_mode: Literal["armed", "disarmed", "schedule"] = "armed"
    arm_schedule: list[Window] = Field(default_factory=list, max_length=64)


CameraKey = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,8}$")]
ObjectType = Literal["person", "car", "motorcycle", "bus", "truck", "bicycle",
                     "dog", "cat", "bird", "horse", "sheep", "cow"]


class SettingsBody(ArmBody):
    recording: RecordingSettings = Field(default_factory=RecordingSettings)
    excluded_types: dict[CameraKey, Annotated[list[ObjectType], Field(max_length=12)]] = Field(
        default_factory=dict, max_length=64
    )
    performance: Literal["balanced", "maximum"] = "balanced"
    retention_days: int = Field(default=7, ge=1, le=365)
    retention_gb: float = Field(default=10, ge=0.1, le=1000)
    webhook_enabled: bool = False
    webhook_url: str = Field(default="", max_length=2048)
    telegram_enabled: bool = False
    telegram_token: str = Field(default="", max_length=512)
    telegram_chat_id: str = Field(default="", max_length=128)

    @field_validator("webhook_url")
    @classmethod
    def https_only(cls, value: str) -> str:
        if value:
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or url.username is not None:
                raise ValueError("Use an HTTPS webhook URL")
        return value
