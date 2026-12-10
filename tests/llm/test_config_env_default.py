"""api_base · model 의 ${VAR:-기본값} (2026-11-24) — 망마다 주소가 다른 게이트웨이를 .env 한 곳에서."""

import pytest

from llm.configs import config_loader
from llm.configs.config_loader import _expand_env, load_llm_config


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("ROBO_AI_BASE_URL", raising=False)
    assert _expand_env("${ROBO_AI_BASE_URL:-http://a/v1}") == "http://a/v1"


def test_default_when_blank(monkeypatch):
    monkeypatch.setenv("ROBO_AI_BASE_URL", "  ")
    assert _expand_env("${ROBO_AI_BASE_URL:-http://a/v1}") == "http://a/v1"


def test_env_wins(monkeypatch):
    monkeypatch.setenv("ROBO_AI_BASE_URL", "http://gw.dx/v1")
    assert _expand_env("${ROBO_AI_BASE_URL:-http://a/v1}") == "http://gw.dx/v1"


def test_plain_var_still_works(monkeypatch):
    monkeypatch.setenv("BRIDGE_PORT", "4567")
    assert _expand_env("http://127.0.0.1:${BRIDGE_PORT}/v1") == "http://127.0.0.1:4567/v1"


@pytest.fixture
def gateway_config(tmp_path, monkeypatch):
    """고객 게이트웨이 설정은 이 저장소에 두지 않는다 — 배포가 마운트하는 파일과 같은 모양을 시험용으로 만든다."""
    (tmp_path / "gw_test.yaml").write_text(
        "\n".join([
            "provider: openai",
            "model: ${ROBO_ANALYZER_MODEL:-gpt-4.1}",
            "api_base: ${ROBO_AI_BASE_URL:-http://gateway.example/v1}",
            "",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_loader, "_CONFIGS_DIR", tmp_path)
    return "gw_test"


def test_config_api_base_follows_env(monkeypatch, gateway_config):
    monkeypatch.setenv("ROBO_AI_BASE_URL", "http://gw.site/v1")
    assert load_llm_config(gateway_config).api_base == "http://gw.site/v1"
    monkeypatch.delenv("ROBO_AI_BASE_URL")
    assert load_llm_config(gateway_config).api_base == "http://gateway.example/v1"


def test_config_model_follows_env(monkeypatch, gateway_config):
    """레거시 분석 모델도 .env 로(2026-11-26) — 비면 gpt-4.1."""
    monkeypatch.setenv("ROBO_ANALYZER_MODEL", "gpt-4o")
    assert load_llm_config(gateway_config).model == "gpt-4o"
    monkeypatch.setenv("ROBO_ANALYZER_MODEL", " ")
    assert load_llm_config(gateway_config).model == "gpt-4.1"
    monkeypatch.delenv("ROBO_ANALYZER_MODEL")
    assert load_llm_config(gateway_config).model == "gpt-4.1"
