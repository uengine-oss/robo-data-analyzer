"""검색 크로스인코더 재순위화와 결정론적 점수 캐시.

(질의, passage) 쌍을 bge-reranker 가 직접 채점(sigmoid 확률 0..1). 결정론이라 프로세스 내
메모리 캐시(같은 질의 재요청 시 재사용). CE 모델은 DB 무관 → 프로세스 1회 로드.
판정 재료는 canonical ``summary`` 단일 필드다.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from shared.events.runtime_logger import log_warning


_LOG = "search.ranking.result_rerank"

_ce_cache: dict = {}
# 실을 수 없던 모델 → 원인. 폐쇄망에서 HF Hub 에 닿지 못하면 요청마다 다시 시도해 봐야 같은 실패다
# (프록시에 따라 수십 초씩 멈춘다). 프로세스 동안 기억하고, 모델을 넣은 뒤에는 재기동으로 다시 시도한다.
_ce_unavailable: dict[str, str] = {}


class RerankerUnavailable(RuntimeError):
    """재채점(CE) 모델을 실을 수 없다 — 호출자는 다른 점수로 대신한다."""
# CE 점수 = 결정론(같은 model·질의·passage → 항상 같은 점수) → 디스크 캐시로 재측정·반복질의 0초.
# 첫 채점만 CPU 비용 지불, 이후 재사용. output/ 밖 전용 디렉토리(plan §C).
_CACHE_PATH = Path(__file__).resolve().parent.parent / ".search_cache" / "ce_scores.json"
_score_cache: dict | None = None


def _load_scores() -> dict:
    global _score_cache
    if _score_cache is None:
        try:
            _score_cache = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _score_cache = {}
        except (OSError, json.JSONDecodeError) as error:
            log_warning(
                _LOG, "load_score_cache", "CE 점수 캐시를 읽지 못해 빈 캐시로 시작",
                path=str(_CACHE_PATH), error=f"{type(error).__name__}: {error}",
            )
            _score_cache = {}
    return _score_cache


def _save_scores(cache: dict) -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(cache), encoding="utf-8")
    except OSError as error:
        log_warning(
            _LOG, "save_score_cache", "CE 점수 캐시 적재 실패 — 현재 검색 결과는 유지",
            path=str(_CACHE_PATH), error=f"{type(error).__name__}: {error}",
        )


def get_ce(model_name: str):
    """CE 모델 1회 로드(프로세스 전역 — 모델이지 DB 상태 아님)."""
    if model_name not in _ce_cache:
        # GPU 없는 장비에서 torch 스레드를 전 코어로 — CE 채점 4~5배 가속(놀이터 실측, 무료).
        try:
            import os

            import torch
            torch.set_num_threads(os.cpu_count() or 4)
        except (ImportError, OSError, RuntimeError) as error:
            log_warning(
                _LOG, "configure_torch_threads", "Torch 스레드 최적화 실패 — 기본 설정으로 계속",
                error=f"{type(error).__name__}: {error}",
            )
        if model_name in _ce_unavailable:
            raise RerankerUnavailable(_ce_unavailable[model_name])
        from sentence_transformers import CrossEncoder

        try:
            _ce_cache[model_name] = CrossEncoder(model_name)
        except (OSError, ValueError, RuntimeError) as error:
            # 폐쇄망: "We couldn't connect to 'https://huggingface.co' … couldn't find them in the cached files"
            reason = f"{type(error).__name__}: {error}"
            _ce_unavailable[model_name] = reason
            log_warning(
                _LOG, "load_reranker", "재채점 모델을 실을 수 없다 — 키워드(BM25) 점수로 대신한다",
                model=model_name, error=reason[:300],
            )
            raise RerankerUnavailable(reason) from error
    return _ce_cache[model_name]


def predict_cached(model_name: str, pairs: list[tuple[str, str]]) -> list[float]:
    """ce.predict 의 결과중립 디스크 캐시 래퍼. (모델·질의·passage)→점수. 순서 보존."""
    if not pairs:
        return []
    cache = _load_scores()
    out: list[float | None] = [None] * len(pairs)
    miss_idx, miss_pairs, miss_keys = [], [], []
    for i, (q, psg) in enumerate(pairs):
        # model 포함 — ce_model 교체 시 옛 점수 재사용 방지.
        key = hashlib.md5(f"{model_name}\x00{q}\x00{psg}".encode("utf-8"), usedforsecurity=False).hexdigest()  # nosemgrep: insecure-hash-algorithm-md5 — 재채점 캐시 키(보안 용도 아님)
        if key in cache:
            out[i] = cache[key]
        else:
            miss_idx.append(i); miss_pairs.append((q, psg)); miss_keys.append(key)
    if miss_pairs:
        ce = get_ce(model_name)
        scores = ce.predict(miss_pairs)
        for i, key, s in zip(miss_idx, miss_keys, scores):
            out[i] = float(s); cache[key] = float(s)
        _save_scores(cache)
    return [float(x) for x in out]


def passage(n: dict) -> str:
    """CE input is the canonical summary; display metadata is not appended."""
    return (n.get("summary") or "").replace("\n", " ").strip()
