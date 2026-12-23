import re
from pathlib import Path
from pydantic import BaseModel, field_validator, ConfigDict, Field
from enum import Enum


# ---------------------------
# Pydantic models (strict)
# ---------------------------


# --- Platform ---


class Platform(str, Enum):
    """Enumeration of supported platforms."""

    META = "meta"
    FANVUE = "fanvue"


class PlatformInfo(BaseModel):
    name: Platform
    inputs_path: Path
    outputs_path: Path
    lang: str  # language for this platform/profile input (e.g., "en", "es", "en-US")

    @field_validator("inputs_path", "outputs_path")
    @classmethod
    def must_be_directory(cls, v: Path) -> Path:
        if not v.exists():
            raise FileNotFoundError(f"Expected path to exist: {v}")
        if not v.is_dir():
            raise ValueError(f"Expected a directory at: {v}")
        return v

    @field_validator("lang")
    @classmethod
    def validate_lang(cls, v: str) -> str:
        # Accept "en", "es", or BCP47-ish like "en-US", "pt-BR"
        if not isinstance(v, str) or not v.strip():
            raise ValueError("lang must be a non-empty string")
        if not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", v):
            raise ValueError(
                "lang must be a 2-letter code optionally followed by a region, "
                "e.g., 'en', 'es', 'en-US'"
            )
        return v


class PromptItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str
    cache_key: str
    system_prompt: str
    output_as_json: bool
    is_sensitive_content: bool
    # A local image sent along with the prompt (the AI image reviewer); only
    # models that take images as input are offered such a prompt.
    image: Path | None = None

    @field_validator("prompt", "cache_key", "system_prompt")
    @classmethod
    def must_be_non_empty(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v

    @field_validator("system_prompt")
    @classmethod
    def must_contain_day_placeholder(cls, v: str) -> str:
        if "{day}" not in v:
            raise ValueError("system_prompt must include '{day}'")
        return v

    def replace_prompt_placeholders(
        self, cache: dict[str, str], accept_unfilled: bool = False
    ) -> None:
        """
        Replace `{cache_key}` placeholders in the prompt and the system
        prompt, in place, with earlier replies from the same prompt chain.
        :param cache: earlier replies, keyed by their prompt's `cache_key`
        :param accept_unfilled: leave unknown placeholders as they are
            instead of failing
        """
        self.prompt = self._fill(self.prompt, cache, accept_unfilled)
        self.system_prompt = self._fill(self.system_prompt, cache, accept_unfilled)

    @staticmethod
    def _fill(text: str, cache: dict[str, str], accept_unfilled: bool) -> str:
        for placeholder in re.findall(r"{(\w+)}", text):
            if placeholder in cache:
                text = text.replace(f"{{{placeholder}}}", str(cache[placeholder]))
            elif not accept_unfilled:
                raise AssertionError(
                    f"Placeholder '{placeholder}' not found in the cache"
                )
        return text


class FanvueOAuthCredentials(BaseModel):
    client_id: str = Field(..., min_length=1)
    client_secret: str = Field(..., min_length=1)


class MetaCredentials(BaseModel):
    instagram_account_id: str = Field(..., min_length=1)
    facebook_page_id: str = Field(..., min_length=1)
    facebook_page_access_token: str = Field(..., min_length=1)

    @field_validator(
        "instagram_account_id",
        "facebook_page_id",
        "facebook_page_access_token",
    )
    @classmethod
    def must_be_non_empty_string(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Meta credentials must be non-empty strings")
        return value.strip()

    @field_validator("instagram_account_id", "facebook_page_id")
    @classmethod
    def meta_ids_must_be_numeric(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Meta account and Page IDs must contain only digits")
        return value


class FacebookMediaStagingCredentials(BaseModel):
    page_id: str = Field(..., min_length=1)
    page_access_token: str = Field(..., min_length=1)

    @field_validator("page_id", "page_access_token")
    @classmethod
    def must_be_non_empty_string(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Facebook staging credentials must be non-empty strings")
        return value.strip()


# --- Profile ---


class Profile(BaseModel):
    """Describes a persona, with per-platform I/O paths."""

    name: str
    platform_info: dict[Platform, PlatformInfo]
    meta_credentials: MetaCredentials

    def __str__(self) -> str:
        return self.name


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lang: str
    prompts: list[PromptItem]

    @field_validator("lang")
    @classmethod
    def validate_lang(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("lang must be a non-empty string")
        if not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", v):
            raise ValueError(
                "lang must be a 2-letter code optionally followed by a region, "
                "e.g., 'en', 'es', 'en-US'"
            )
        return v

    @field_validator("prompts")
    @classmethod
    def prompts_non_empty_and_unique_cache_keys(
        cls, prompts: list[PromptItem]
    ) -> list[PromptItem]:
        if not prompts:
            raise ValueError("'prompts' must be a non-empty list")
        seen: set[str] = set()
        for i, p in enumerate(prompts):
            if p.cache_key in seen:
                raise ValueError(
                    f"duplicate cache_key '{p.cache_key}' at prompt index {i}"
                )
            seen.add(p.cache_key)
        return prompts


class PlatformProfile(BaseModel):
    """What one platform of a profile feeds into planning."""

    platform: Platform
    lang: str
    prompts: list[PromptItem]
    initial_conditions: str
