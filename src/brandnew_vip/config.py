"""Configuration management for BrandNew-LearningX VIP Copier."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .schemas import ExecutionMode, GroupCode

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def default_mt5_common_dir() -> Path:
    """Resolve isolated MT5 Common\\Files\\BrandNew-LearningX path on Windows."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "BrandNew-LearningX"
    return Path.home() / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / "Common" / "Files" / "BrandNew-LearningX"


def _parse_int_list(value: object, default: list[int] | None = None) -> list[int]:
    if value is None or value == "":
        return list(default or [])
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value]
    raw = str(value).strip()
    if not raw:
        return list(default or [])
    return [int(item.strip()) for item in raw.split(",") if item.strip()]


def _parse_float_list(value: object, default: list[float] | None = None) -> list[float]:
    if value is None or value == "":
        return list(default or [])
    if isinstance(value, (list, tuple)):
        return [float(v) for v in value]
    raw = str(value).strip()
    if not raw:
        return list(default or [])
    return [float(item.strip()) for item in raw.split(",") if item.strip()]


def _parse_optional_int(value: object) -> int | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    return int(raw)


class Settings(BaseSettings):
    """Application settings loaded from .env and environment variables."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telethon read-only listener
    telegram_api_id: int | None = None
    telegram_api_hash: str = ""
    telegram_phone: str = ""
    telethon_session_name: str = "data/telethon_vip"

    # VIP Channels
    vip_g1_chat_id: int | None = None
    vip_g2_chat_id: int | None = None
    vip_g3_chat_id: int | None = None
    vip_g1_name: str = "VIP SCALPING XAUUSD"
    vip_g2_name: str = "VIP Day Trading"
    vip_g3_name: str = "VIP Max Leverage"
    vip_g1_enabled: bool = True
    vip_g2_enabled: bool = True
    vip_g3_enabled: bool = True

    # Private Control Bot
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # MT5 Bridge & Symbol (isolated from EA-LearningX)
    mt5_symbol: str = "XAUUSDm"
    mt5_common_files_dir: Path | None = None

    # Execution & Equal/Pyramid Layering
    default_execution_mode: ExecutionMode = "auto"
    pyramid_weights: Annotated[list[int], NoDecode] = Field(
        default_factory=lambda: [1, 1, 1]
    )
    fixed_layer_lot: float = Field(default=0.01, ge=0.0, le=10.0)
    max_concurrent_signals: int = Field(default=1, ge=1, le=10)
    limit_spread_buffer_usd: float = Field(default=0.10, ge=0.0, le=1.0)
    max_risk_per_signal_pct: float = Field(default=35.0, gt=0.0, le=100.0)
    hard_max_risk_per_signal_pct: float = Field(default=45.0, gt=0.0, le=100.0)
    max_total_open_risk_pct: float = Field(default=50.0, gt=0.0, le=100.0)
    overlap_zone_usd: float = Field(default=2.50, ge=0.0, le=20.0)
    cicil_enabled: bool = False
    cicil_lot: float = Field(default=0.01, gt=0.0, le=1.0)
    signal_ttl_hours: float = Field(default=6.0, ge=0.5, le=24.0)
    max_price_deviation_usd: float = Field(default=60.0, ge=5.0, le=500.0)
    confirm_expiry_minutes: int = Field(default=5, ge=1, le=60)

    # Safety Guards
    hmr_pre_news_minutes: int = Field(default=15, ge=0, le=120)
    hmr_post_news_minutes: int = Field(default=10, ge=0, le=120)
    block_rollover_and_weekend: bool = True
    block_friday_late: bool = True

    # Alerts & Runtime Paths
    daily_drawdown_warn_pcts: Annotated[list[float], NoDecode] = Field(
        default_factory=lambda: [5.0, 10.0]
    )
    journal_db_path: Path = Field(default=PROJECT_ROOT / "data" / "vip_journal.db")
    runtime_state_path: Path = Field(default=PROJECT_ROOT / "data" / "runtime_state.json")
    calendar_cache_path: Path = Field(default=PROJECT_ROOT / "data" / "calendar_cache.json")

    @field_validator(
        "telegram_api_id",
        "vip_g1_chat_id",
        "vip_g2_chat_id",
        "vip_g3_chat_id",
        mode="before",
    )
    @classmethod
    def _validate_optional_int(cls, value: object) -> int | None:
        return _parse_optional_int(value)

    @field_validator("telegram_allowed_user_ids", mode="before")
    @classmethod
    def _validate_user_ids(cls, value: object) -> list[int]:
        return _parse_int_list(value, default=[])

    @field_validator("pyramid_weights", mode="before")
    @classmethod
    def _validate_pyramid_weights(cls, value: object) -> list[int]:
        weights = _parse_int_list(value, default=[1, 1, 1])
        if not (2 <= len(weights) <= 5) or any(w <= 0 for w in weights):
            raise ValueError(
                "PYRAMID_WEIGHTS must contain 2 to 5 positive integers (e.g. 1,1,1 or 1,2,3,4,5)."
            )
        return weights

    @field_validator("daily_drawdown_warn_pcts", mode="before")
    @classmethod
    def _validate_warn_pcts(cls, value: object) -> list[float]:
        vals = _parse_float_list(value, default=[5.0, 10.0])
        return sorted(v for v in vals if v > 0.0)

    @field_validator("mt5_common_files_dir", mode="before")
    @classmethod
    def _validate_bridge_dir(cls, value: object) -> Path | None:
        if value is None or str(value).strip() == "":
            return None
        return Path(str(value).strip())

    def resolved_bridge_dir(self) -> Path:
        """Return configured MT5 Common\\Files bridge directory or isolated default."""
        return self.mt5_common_files_dir or default_mt5_common_dir()

    def resolved_session_path(self) -> Path:
        """Return absolute path for the Telethon session file."""
        p = Path(self.telethon_session_name)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def group_configs(self) -> dict[GroupCode, tuple[int | None, str, bool]]:
        """Return mapping of group code to (chat_id, group_name, default_enabled)."""
        return {
            "G1": (self.vip_g1_chat_id, self.vip_g1_name, self.vip_g1_enabled),
            "G2": (self.vip_g2_chat_id, self.vip_g2_name, self.vip_g2_enabled),
            "G3": (self.vip_g3_chat_id, self.vip_g3_name, self.vip_g3_enabled),
        }
