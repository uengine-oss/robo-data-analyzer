"""LLM config YAML 로더 — 모델 / 배포 환경별 설정 파일 1개를 dataclass 로 파싱.

설계 원칙
─────────
- 운영자가 ``.env`` 에 ``ROBO_LLM_CONFIG=<name>`` 박으면 ``llm/configs/<name>.yaml`` 로딩.
- 누락 필드 / 잘못된 형식 = 명시 ``RuntimeError`` (silent 처리 X).
- API key 는 yaml 에 박지 X — ``.env`` 의 ``ROBO_LLM_API_KEY`` 로 별도.

새 config 추가 = ``llm/configs/<name>.yaml`` 1개. 코드 무변경.
"""
from __future__ import annotations

import os

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any

import yaml

from shared.files.run_cache_context import read_run_text


# llm/configs/ 위치 — loader와 configuration assets가 같은 책임 루트에 있다.
_CONFIGS_DIR = Path(__file__).resolve().parent
_CONFIG_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_REASONING_EFFORTS = frozenset({"", "none", "low", "medium", "high"})
_STRUCTURED_OUTPUT_METHODS = frozenset({
    "provider_default", "json_schema", "function_calling",
})


def _require_string(raw: dict, field_name: str, source: str, *, default: str | None = None) -> str:
    if field_name not in raw:
        if default is not None:
            return default
        raise RuntimeError(f"LLM config 필수 필드 누락: {field_name!r} in {source}")
    value = raw[field_name]
    if not isinstance(value, str):
        raise RuntimeError(f"{field_name} must be a string in {source}")
    return value.strip()


def _require_positive_integer(raw: dict, field_name: str, source: str, *, default: int) -> int:
    value = raw.get(field_name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RuntimeError(f"{field_name} must be a positive integer in {source}")
    return value


def _require_finite_number(
    raw: dict,
    field_name: str,
    source: str,
    *,
    default: float,
) -> float:
    value = raw.get(field_name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"{field_name} must be a number in {source}")
    numeric_value = float(value)
    if not math.isfinite(numeric_value):
        raise RuntimeError(f"{field_name} must be finite in {source}")
    return numeric_value


@dataclass(frozen=True)
class SamplingConfig:
    """ChatOpenAI 표준 sampling — 모든 provider 공통."""
    temperature: float = 0.0
    top_p: float = 1.0


@dataclass(frozen=True)
class LLMConfig:
    """LLM 호출 1회의 설정 묶음 — yaml 1 파일이 이 dataclass 1 인스턴스."""
    # 필수
    provider: str                           # openai / anthropic / openrouter / sglang / vllm / 자유 명명
    model: str                              # 기본 모델 이름

    # provider=anthropic 외 필수 (anthropic 은 SDK default endpoint 사용)
    api_base: str = ""

    # 토큰 / 타임아웃 / SSL
    max_tokens: int = 8192
    timeout_seconds: int = 300
    verify_ssl: bool = True
    # 사내 CA 로 서명한 엔드포인트 — 검증을 끄지 말고 CA 묶음(PEM) 경로를 준다.
    ca_bundle: str = ""
    max_concurrency: int | None = None
    max_rule_effects_per_request: int | None = None

    # ChatOpenAI 표준 sampling
    sampling: SamplingConfig = field(default_factory=SamplingConfig)

    # cross-provider reasoning 추상화: none / low / medium / high / 빈 값
    reasoning_effort: str = "none"

    # provider/배포별 simple-call 구조화 채널. 언어·rule 로직과 분리한다.
    structured_output_method: str = "provider_default"

    # provider 비표준 인자 (SGLang / vLLM 등) — ChatOpenAI 의 extra_body 인자로 전달
    extra_body: dict[str, Any] = field(default_factory=dict)

# ─────────────────────────────────────────────────────────────
# 로딩
# ─────────────────────────────────────────────────────────────


def load_llm_config(name: str) -> LLMConfig:
    """``llm/configs/<name>.yaml`` 로딩 → ``LLMConfig`` dataclass.

    Args:
        name: config 이름 (확장자 제외). 예: ``"qwen38_sglang_local"``.

    Returns:
        ``LLMConfig`` 인스턴스.

    Raises:
        RuntimeError: name 빈 값 / 파일 없음 / 필수 필드 누락 / 잘못된 형식.
    """
    if not name:
        raise RuntimeError(
            "ROBO_LLM_CONFIG 가 .env 에 설정되지 않음. "
            "llm/configs/ 안의 yaml 파일 이름 (확장자 제외) 명시. "
            "예: ROBO_LLM_CONFIG=qwen38_sglang_local"
        )
    if not _CONFIG_NAME_PATTERN.fullmatch(name):
        raise RuntimeError(
            "ROBO_LLM_CONFIG must contain only letters, numbers, underscore, or hyphen"
        )

    path = _CONFIGS_DIR / f"{name}.yaml"
    if not path.is_file():
        available = sorted(p.stem for p in _CONFIGS_DIR.glob("*.yaml"))
        raise RuntimeError(
            f"LLM config 파일 없음: {path}. "
            f"사용 가능한 config: {available!r}. "
            f"새로 만들려면 llm/configs/README.md 참조."
        )

    try:
        raw = yaml.safe_load(read_run_text(path, encoding="utf-8"))
    except yaml.YAMLError as e:
        raise RuntimeError(f"LLM config yaml 파싱 실패: {path}: {e}") from e

    if not isinstance(raw, dict):
        raise RuntimeError(f"LLM config yaml 최상위가 dict 아님: {path} (type={type(raw).__name__})")

    return _build_llm_config(raw, source=str(path))


_ENV_DEFAULT = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")


def _expand_env(value: str) -> str:
    """``${VAR:-default}`` → 환경값(비었으면 기본값), 그다음 ``$VAR`` · ``${VAR}`` 는 os.path.expandvars."""
    value = _ENV_DEFAULT.sub(lambda m: (os.environ.get(m.group(1)) or "").strip() or m.group(2), value)
    return os.path.expandvars(value)


def _build_llm_config(raw: dict, source: str) -> LLMConfig:
    """yaml dict → ``LLMConfig`` 변환 + 필수 필드 검증."""
    provider = _require_string(raw, "provider", source).lower()
    # model 도 ${VAR:-기본값} 을 받는다(2026-11-26) — 레거시 분석 모델을 .env(ROBO_ANALYZER_MODEL)로.
    # 가격표(llm_pricing.yaml)에 없는 모델은 첫 호출에서 UnknownModelPriceError 로 멈춘다(fail-closed 그대로).
    model = _expand_env(_require_string(raw, "model", source))
    # ${VAR} 를 환경에서 채운다 — Lite 의 Claude Code 다리처럼 포트가 실행마다 바뀌는 주소용.
    # ${VAR:-기본값} 도 받는다(2026-11-24) — 망마다 주소가 다른 사내 게이트웨이를 .env 한 곳에서 주되,
    # 값이 없으면 지금까지 박혀 있던 주소로 간다.
    api_base = _expand_env(_require_string(raw, "api_base", source, default=""))
    if not provider or not model:
        raise RuntimeError(f"provider and model must be nonempty strings in {source}")

    # anthropic 외는 api_base 필수
    if provider != "anthropic" and not api_base:
        raise RuntimeError(
            f"LLM config 의 provider={provider!r} 일 때 api_base 필수. "
            f"OpenAI 직접이면 'https://api.openai.com/v1', OpenRouter 면 "
            f"'https://openrouter.ai/api/v1', 자체 호스팅이면 해당 endpoint. ({source})"
        )

    sampling_raw = raw.get("sampling", {})
    if not isinstance(sampling_raw, dict):
        raise RuntimeError(f"sampling 이 dict 아님: {source}")

    extra_body = raw.get("extra_body", {})
    if not isinstance(extra_body, dict):
        raise RuntimeError(f"extra_body 가 dict 아님: {source} (type={type(extra_body).__name__})")

    verify_ssl = raw.get("verify_ssl", True)
    if not isinstance(verify_ssl, bool):
        raise RuntimeError(f"verify_ssl must be boolean in {source}")
    ca_bundle = _require_string(raw, "ca_bundle", source, default="")
    max_tokens = _require_positive_integer(raw, "max_tokens", source, default=8192)
    timeout_seconds = _require_positive_integer(raw, "timeout_seconds", source, default=300)
    max_concurrency = raw.get("max_concurrency")
    if max_concurrency is not None and (
        isinstance(max_concurrency, bool)
        or not isinstance(max_concurrency, int)
        or max_concurrency < 1
    ):
        raise RuntimeError(f"max_concurrency must be a positive integer in {source}")
    max_rule_effects_per_request = raw.get("max_rule_effects_per_request")
    if max_rule_effects_per_request is not None and (
        isinstance(max_rule_effects_per_request, bool)
        or not isinstance(max_rule_effects_per_request, int)
        or max_rule_effects_per_request < 1
    ):
        raise RuntimeError(
            f"max_rule_effects_per_request must be a positive integer in {source}"
        )
    temperature = _require_finite_number(
        sampling_raw, "temperature", source, default=0.0
    )
    top_p = _require_finite_number(sampling_raw, "top_p", source, default=1.0)
    if temperature < 0.0:
        raise RuntimeError(f"sampling.temperature must be nonnegative in {source}")
    if not 0.0 <= top_p <= 1.0:
        raise RuntimeError(f"sampling.top_p must be between 0 and 1 in {source}")
    reasoning_effort = _require_string(raw, "reasoning_effort", source, default="none").lower()
    if reasoning_effort not in _REASONING_EFFORTS:
        allowed = ", ".join(sorted(_REASONING_EFFORTS - {""}))
        raise RuntimeError(f"reasoning_effort must be blank or one of {allowed} in {source}")
    structured_output_method = _require_string(
        raw, "structured_output_method", source, default="provider_default",
    ).lower()
    if structured_output_method not in _STRUCTURED_OUTPUT_METHODS:
        allowed = ", ".join(sorted(_STRUCTURED_OUTPUT_METHODS))
        raise RuntimeError(
            f"structured_output_method must be one of {allowed} in {source}"
        )

    return LLMConfig(
        provider=provider,
        model=model,
        api_base=api_base,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        verify_ssl=verify_ssl,
        ca_bundle=ca_bundle,
        max_concurrency=max_concurrency,
        max_rule_effects_per_request=max_rule_effects_per_request,
        sampling=SamplingConfig(
            temperature=temperature,
            top_p=top_p,
        ),
        reasoning_effort=reasoning_effort,
        structured_output_method=structured_output_method,
        extra_body=dict(extra_body),
    )
