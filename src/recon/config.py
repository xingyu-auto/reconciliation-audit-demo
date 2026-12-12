"""recon.toml loading and validation (tomllib + pydantic)."""

from __future__ import annotations

import tomllib
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from recon.normalize import sha256_hex

ROUNDING_MODES = (
    "ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_HALF_DOWN", "ROUND_UP",
    "ROUND_DOWN", "ROUND_CEILING", "ROUND_FLOOR", "ROUND_05UP",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PeriodConfig(_Strict):
    start: date
    end: date
    timezone: str

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _order(self) -> "PeriodConfig":
        if self.start > self.end:
            raise ValueError("period start must not be after period end")
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class InputsConfig(_Strict):
    processor: str
    bank: str
    ledger: str

    @field_validator("ledger")
    @classmethod
    def _ledger_ext(cls, value: str) -> str:
        if Path(value).suffix.lower() not in (".csv", ".xlsx"):
            raise ValueError("ledger must be a .csv or .xlsx file")
        return value


class CoverageConfig(_Strict):
    bank_covers_through: date | None = None
    ledger_covers_through: date | None = None


class WindowsConfig(_Strict):
    bank_arrival_days: tuple[int, int] = (0, 3)
    ledger_days: tuple[int, int] = (-1, 3)

    @field_validator("bank_arrival_days", "ledger_days")
    @classmethod
    def _ordered(cls, value: tuple[int, int]) -> tuple[int, int]:
        if value[0] > value[1]:
            raise ValueError("window start must not be after window end")
        return value


class MatchingConfig(_Strict):
    amount_tolerance: Decimal = Decimal("0.00")
    bank_keyword: str = Field(default="STRIPE", min_length=1)
    fuzzy_threshold: int = Field(default=85, ge=0, le=100)
    rounding: Literal[ROUNDING_MODES] = "ROUND_HALF_UP"  # type: ignore[valid-type]

    @field_validator("amount_tolerance", mode="before")
    @classmethod
    def _tolerance(cls, value: object) -> Decimal:
        if not isinstance(value, str):
            raise ValueError("amount_tolerance must be a decimal string such as \"0.00\"")
        try:
            parsed = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"amount_tolerance is not a decimal: {value!r}") from exc
        if not parsed.is_finite() or parsed < 0:
            raise ValueError("amount_tolerance must be a finite, non-negative decimal")
        return parsed


class AccountsConfig(_Strict):
    clearing: str = "Stripe Clearing"
    fees: str = "Stripe Fees"
    refunds: str = "Sales Refunds"
    chargebacks: str = "Chargeback Losses"


class AdvisorConfig(_Strict):
    provider: Literal["mock", "gemini", "anthropic", "openai_compat"] = "mock"
    include_text: bool = Field(default=False, strict=True)
    timeout_seconds: int = Field(default=20, ge=1, le=120, strict=True)
    model: str | None = None
    base_url: str | None = None
    compat_profile: Literal["generic", "openai", "deepseek", "openrouter"] | None = None


class ReconConfig(_Strict):
    period: PeriodConfig
    settlement_currency: str
    lookback_days: int = Field(default=7, ge=0)
    inputs: InputsConfig
    coverage: CoverageConfig = CoverageConfig()
    windows: WindowsConfig
    matching: MatchingConfig
    accounts: AccountsConfig
    advisor: AdvisorConfig = AdvisorConfig()

    @field_validator("settlement_currency")
    @classmethod
    def _currency(cls, value: str) -> str:
        if len(value) != 3 or not value.isascii() or not value.isalpha():
            raise ValueError("settlement_currency must be a 3-letter ISO 4217 code")
        return value.lower()


class LoadedConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    config: ReconConfig
    path: Path
    sha256: str

    def input_path(self, name: str) -> Path:
        return (self.path.parent / getattr(self.config.inputs, name)).resolve()


class ConfigError(Exception):
    """All configuration problems at once: list of (file, message)."""

    def __init__(self, errors: list[tuple[str, str]]):
        super().__init__("; ".join(msg for _, msg in errors))
        self.errors = errors


def load_config(path: str | Path) -> LoadedConfig:
    cfg_path = Path(path)
    label = str(cfg_path)
    try:
        raw = cfg_path.read_bytes()
    except OSError as exc:
        raise ConfigError([(label, f"cannot read config: {exc.strerror or exc}")]) from exc
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ConfigError([(label, "config is not valid UTF-8")]) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError([(label, f"invalid TOML: {exc}")]) from exc
    try:
        config = ReconConfig.model_validate(data)
    except ValidationError as exc:
        errors = []
        for err in exc.errors():
            where = ".".join(str(p) for p in err["loc"]) or "<root>"
            if err["type"] == "extra_forbidden":
                msg = f"unknown key {where}"
            elif err["type"] == "missing":
                msg = f"missing required key {where}"
            else:
                msg = f"{where}: {err['msg']}"
            errors.append((label, msg))
        raise ConfigError(errors) from exc
    return LoadedConfig(config=config, path=cfg_path.resolve(), sha256=sha256_hex(raw))
