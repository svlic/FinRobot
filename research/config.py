"""Application settings, research budgets, and configuration models."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, field_validator

DEFAULT_SEARCH_BUDGETS: dict[str, int] = {
    "plan": 2,
    "business": 3,
    "industry": 3,
    "quality": 4,
    "review": 2,
}

BudgetValue = Annotated[int, Field(ge=1, le=6)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    base: HttpUrl | None = None
    model: str = ""
    concurrency: int = Field(3, ge=1, le=6)
    timeout: int = Field(300, ge=5, le=600)
    retries: int = Field(1, ge=0, le=4)
    background: bool = False
    max_depth: int = Field(1, ge=0, le=2)
    search_budgets: dict[str, BudgetValue] = Field(
        default_factory=lambda: dict(DEFAULT_SEARCH_BUDGETS)
    )
    include_candles: bool = False

    @field_validator("base")
    @classmethod
    def endpoint(cls, v):
        if v and (v.username or v.password or v.query or v.fragment):
            raise ValueError("模型地址不能包含凭据、查询参数或片段")
        return v

    @field_validator("search_budgets")
    @classmethod
    def normalize_budgets(cls, v: dict[str, int]) -> dict[str, int]:
        unknown = set(v) - set(DEFAULT_SEARCH_BUDGETS)
        if unknown:
            raise ValueError(f"未知研究节点预算：{', '.join(sorted(unknown))}")
        return {**DEFAULT_SEARCH_BUDGETS, **v}


class SettingsUpdate(Settings):
    key: SecretStr = SecretStr("")
    clear: bool = False


class PromptUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overrides: dict[str, str]
