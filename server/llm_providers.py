"""LLM Provider abstraction for pluggable model backends."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

DEFAULT_TIMEOUT_SECONDS = 60.0


class Provider(Enum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"


@dataclass
class LLMConfig:
    provider: Provider = Provider.ANTHROPIC
    model: str | None = None  # None = use provider default
    max_tokens: int = 2048
    temperature: float = 1.0

    def get_model(self) -> str:
        if self.model:
            return self.model
        return DEFAULT_MODELS[self.provider]


DEFAULT_MODELS = {
    Provider.ANTHROPIC: "claude-sonnet-4-5-20250929",
    Provider.OPENAI: "gpt-5.2-2025-12-11",
}

AVAILABLE_MODELS = {
    Provider.ANTHROPIC: [
        "claude-sonnet-4-5-20250929",
        "claude-opus-4-5-20251101",
        "claude-haiku-4-5-20251001",
    ],
    Provider.OPENAI: [
        "gpt-5.2-2025-12-11",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4o",
        "o3",
        "o4-mini",
    ],
}


def _is_openai_reasoning_model(model: str) -> bool:
    """Return True for OpenAI reasoning models that reject the temperature parameter."""
    normalized = model.strip().lower()
    return normalized.startswith(("o1", "o3", "o4"))


@dataclass
class LLMResponse:
    content: str
    model: str
    usage: dict | None = None


class LLMProvider(ABC):
    @abstractmethod
    def complete(self, system: str, user: str, config: LLMConfig) -> LLMResponse:
        """Send a completion request and return the response."""


class AnthropicProvider(LLMProvider):
    def __init__(self) -> None:
        from anthropic import Anthropic

        self._client = Anthropic(timeout=DEFAULT_TIMEOUT_SECONDS)

    def complete(self, system: str, user: str, config: LLMConfig) -> LLMResponse:
        model = config.get_model()
        response = self._client.messages.create(
            model=model,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )

        blocks = getattr(response, "content", None) or []
        text_parts = [
            block.text
            for block in blocks
            if getattr(block, "type", None) == "text"
            and isinstance(getattr(block, "text", None), str)
        ]
        if not text_parts:
            text_parts = [
                block.text
                for block in blocks
                if getattr(block, "type", None) is None
                and isinstance(getattr(block, "text", None), str)
            ]

        text = "".join(text_parts)
        if not text.strip():
            raise ValueError("Empty text response from Anthropic")

        usage = None
        if getattr(response, "usage", None) is not None:
            usage = {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
            }

        return LLMResponse(
            content=text,
            model=getattr(response, "model", None) or model,
            usage=usage,
        )


class OpenAIProvider(LLMProvider):
    def __init__(self) -> None:
        from openai import OpenAI

        self._client = OpenAI(timeout=DEFAULT_TIMEOUT_SECONDS)

    def complete(self, system: str, user: str, config: LLMConfig) -> LLMResponse:
        model = config.get_model()
        kwargs: dict[str, object] = {
            "model": model,
            "instructions": system,
            "input": user,
            "max_output_tokens": config.max_tokens,
            "timeout": DEFAULT_TIMEOUT_SECONDS,
        }
        if not _is_openai_reasoning_model(model):
            kwargs["temperature"] = config.temperature

        response = self._client.responses.create(**kwargs)

        text_parts: list[str] = []
        for item in getattr(response, "output", None) or []:
            if getattr(item, "type", None) == "message":
                for content in getattr(item, "content", None) or []:
                    if getattr(content, "type", None) == "output_text" and isinstance(
                        getattr(content, "text", None), str
                    ):
                        text_parts.append(content.text)

        text = "".join(text_parts)
        if not text.strip():
            raise ValueError("Empty text response from OpenAI")

        usage = None
        if getattr(response, "usage", None) is not None:
            usage = {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
            }

        return LLMResponse(
            content=text,
            model=getattr(response, "model", None) or model,
            usage=usage,
        )


_provider_cache: dict[Provider, LLMProvider] = {}


def get_provider(provider: Provider) -> LLMProvider:
    """Get or create a cached provider instance."""
    if provider not in _provider_cache:
        if provider == Provider.ANTHROPIC:
            _provider_cache[provider] = AnthropicProvider()
        elif provider == Provider.OPENAI:
            _provider_cache[provider] = OpenAIProvider()
        else:
            raise ValueError(f"Unknown provider: {provider}")
    return _provider_cache[provider]


# Global config - can be modified at runtime
_config = LLMConfig()


def get_config() -> LLMConfig:
    return _config


def set_config(
    provider: Provider | str | None = None,
    model: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> LLMConfig:
    """Update the global LLM config atomically with provider/model validation."""
    target_provider = _config.provider
    provider_changed = False
    if provider is not None:
        target_provider = Provider(provider) if isinstance(provider, str) else provider
        provider_changed = target_provider != _config.provider

    valid_models = AVAILABLE_MODELS.get(target_provider, [])
    target_model = _config.model
    if provider_changed and model is None:
        target_model = None
    elif model is None and target_model is not None and target_model not in valid_models:
        target_model = None

    if model is not None:
        if model not in valid_models:
            raise ValueError(
                f"Model '{model}' is not available for provider '{target_provider.value}'. "
                f"Available models: {', '.join(valid_models)}"
            )
        target_model = model

    _config.provider = target_provider
    _config.model = target_model
    if max_tokens is not None:
        _config.max_tokens = max_tokens
    if temperature is not None:
        _config.temperature = temperature
    return _config


def complete(system: str, user: str, config: LLMConfig | None = None) -> LLMResponse:
    """Main entry point - send completion using current config."""
    cfg = config or get_config()
    provider = get_provider(cfg.provider)
    return provider.complete(system, user, cfg)
