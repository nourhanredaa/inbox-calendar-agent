"""Configurable model provider with structured output.

The model has no tools bound to it. It returns structured proposals only; the
graph decides whether anything happens. One repair attempt maximum on schema
violation, then safe abstention.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from .config import ModelConfig

T = TypeVar("T", bound=BaseModel)


class ModelUnavailable(RuntimeError):
    pass


class SchemaViolation(RuntimeError):
    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass
class ModelCallResult:
    parsed: Any
    input_tokens: int
    output_tokens: int
    attempts: int
    raw_text: str = ""


def build_chat_model(cfg: ModelConfig):
    provider = cfg.provider.lower()
    if provider == "openai":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as exc:  # pragma: no cover
            raise ModelUnavailable("langchain-openai is not installed") from exc
        kwargs: dict[str, Any] = {
            "model": cfg.name,
            "temperature": cfg.temperature,
            "timeout": cfg.timeout_s,
            "max_retries": cfg.max_retries,
        }
        if cfg.base_url:
            kwargs["base_url"] = cfg.base_url
        return ChatOpenAI(**kwargs)
    if provider == "anthropic":  # pragma: no cover - optional
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=cfg.name, temperature=cfg.temperature, timeout=cfg.timeout_s
        )
    if provider == "ollama":  # pragma: no cover - optional
        from langchain_ollama import ChatOllama

        return ChatOllama(model=cfg.name, temperature=cfg.temperature)
    raise ModelUnavailable(f"unsupported provider: {cfg.provider}")


class StructuredModel:
    """Thin wrapper that enforces the schema and counts tokens."""

    def __init__(self, cfg: ModelConfig) -> None:
        self.cfg = cfg
        self._chat = build_chat_model(cfg)

    def call(
        self,
        schema: type[T],
        system: str,
        user: str,
        max_repairs: int = 1,
    ) -> ModelCallResult:
        structured = self._chat.with_structured_output(schema, include_raw=True)
        messages = [("system", system), ("user", user)]
        attempts = 0
        last_error: str = ""

        while attempts <= max_repairs:
            attempts += 1
            response = structured.invoke(messages)
            raw = response.get("raw")
            parsed = response.get("parsed")
            err = response.get("parsing_error")
            usage = getattr(raw, "usage_metadata", None) or {}
            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))

            if parsed is not None and err is None:
                try:
                    validated = schema.model_validate(parsed.model_dump())
                except ValidationError as ve:  # pragma: no cover - defensive
                    last_error = str(ve)
                else:
                    return ModelCallResult(
                        parsed=validated,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        attempts=attempts,
                        raw_text=getattr(raw, "content", "") or "",
                    )
            else:
                last_error = str(err)

            if attempts > max_repairs:
                break
            messages = [
                ("system", system),
                ("user", user),
                (
                    "user",
                    "Your previous output did not satisfy the required schema: "
                    f"{last_error[:500]}. Return a single valid object. Do not add commentary.",
                ),
            ]

        raise SchemaViolation(last_error or "schema violation", attempts)
