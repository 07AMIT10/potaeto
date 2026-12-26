#!/usr/bin/env python3
"""Measure TTS latency by calling the engine directly, without the HTTP server.

This is the host-side measurement tool for the Kokoro latency workstream: it
needs no auth token and no running orchestrator. It reports:

- engine identity and model load time;
- cold (empty cache) and warm (cache hit) latency for 3/8/15/30/60 words;
- uncached synthesis latency (the TTFA proxy for a single capped clause);
- latency at concurrency 1/2/3/5.

Usage:
    python3 scripts/benchmark_tts.py --words 3,8,15,30,60 --repeats 5
    python3 scripts/benchmark_tts.py --concurrency 1,2,3,5 --out modules/voice/docs/benchmarks/tts.json

Output is JSON on stdout. Absolute cache paths are deliberately omitted so the
result can be saved in the repository without leaking a home directory.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR_ROOT = REPO_ROOT / "apps" / "orchestrator"
if str(ORCHESTRATOR_ROOT) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_ROOT))


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile for a small latency sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[rank]


def summarize(values: list[float]) -> dict[str, float]:
    """p50/p95/mean/min/max in milliseconds."""
    return {
        "p50": round(percentile(values, 50), 2),
        "p95": round(percentile(values, 95), 2),
        "mean": round(statistics.fmean(values), 2) if values else 0.0,
        "min": round(min(values), 2) if values else 0.0,
        "max": round(max(values), 2) if values else 0.0,
    }


def measure_ms(fn: Callable[[], Any]) -> float:
    started = time.perf_counter()
    fn()
    return (time.perf_counter() - started) * 1000.0


def make_text(word_count: int, suffix: str = "") -> str:
    """Build a sentence with exactly ``word_count`` whitespace-separated tokens."""
    if word_count <= 1:
        base = "Hello."
    else:
        base = " ".join(["word"] * (word_count - 1)) + " final."
    return f"{base} {suffix}".strip()


def parse_int_list(raw: str) -> list[int]:
    return [int(part.strip()) for part in raw.split(",") if part.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark TTS engine latency directly.")
    parser.add_argument("--words", default="3,8,15,30,60", help="Comma-separated word counts")
    parser.add_argument("--repeats", type=int, default=5, help="Warm repetitions per word count")
    parser.add_argument(
        "--concurrency",
        default="1,2,3,5",
        help="Comma-separated in-flight request counts",
    )
    parser.add_argument("--voice", default=None, help="Voice or blend spec (default: engine default)")
    parser.add_argument("--speed", type=float, default=1.0, help="Speech rate")
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Cache directory (default: a disposable temp directory)",
    )
    parser.add_argument("--out", default=None, help="Also write the JSON report to this path")
    args = parser.parse_args()

    from app.modules.voice.kokoro_tts import KokoroTts

    cache_dir = Path(args.cache_dir) if args.cache_dir else Path(tempfile.mkdtemp(prefix="tts-bench-"))
    cache_dir.mkdir(parents=True, exist_ok=True)

    load_started = time.perf_counter()
    engine = KokoroTts(cache_dir=str(cache_dir))
    engine_load_ms = (time.perf_counter() - load_started) * 1000.0

    report: dict[str, Any] = {
        "engine": engine.engine_name,
        "kokoro_available": engine.kokoro_available,
        "model": engine.model_path.name,
        "voices": engine.voices_path.name,
        "engine_load_ms": round(engine_load_ms, 2),
        "engine_reported_load_ms": round(engine.load_ms, 2),
        "sample_rate": engine.sample_rate,
        "voice": args.voice,
        "speed": args.speed,
        "words": {},
        "concurrency": {},
        "ttfa_note": (
            "Direct-engine benchmark: synthesize_pcm latency is a TTFA proxy for one "
            "capped clause. Streaming TTFA on the phone also depends on network and "
            "client buffering."
        ),
    }

    for word_count in parse_int_list(args.words):
        text = make_text(word_count)
        cold_ms = measure_ms(lambda t=text: engine.synthesize(t, voice=args.voice, speed=args.speed))
        warm_ms = [
            measure_ms(
                lambda t=text: engine.synthesize_pcm(t, voice=args.voice, speed=args.speed)
            )
            for _ in range(max(1, args.repeats))
        ]
        uncached_ms = [
            measure_ms(
                lambda t=text: engine.synthesize_pcm(
                    t, voice=args.voice, speed=args.speed, use_cache=False
                )
            )
            for _ in range(max(1, args.repeats))
        ]
        report["words"][str(word_count)] = {
            "cold_cache_miss_ms": round(cold_ms, 2),
            "warm_cache_hit_ms": summarize(warm_ms),
            "uncached_synthesis_ms": summarize(uncached_ms),
        }

    for concurrency in parse_int_list(args.concurrency):
        latencies: list[float] = []

        def run_one(index: int, limit: int = concurrency) -> float:
            # Unique text per request so the benchmark exercises synthesis, not cache.
            text = make_text(18, suffix=f"concurrency {concurrency} request {index}")
            return measure_ms(
                lambda: engine.synthesize_pcm(
                    text, voice=args.voice, speed=args.speed, use_cache=False
                )
            )

        batch_started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [
                pool.submit(run_one, i)
                for i in range(max(concurrency, args.repeats))
            ]
            for future in futures:
                latencies.append(future.result())
        wall_ms = (time.perf_counter() - batch_started) * 1000.0

        report["concurrency"][str(concurrency)] = {
            "requests": len(latencies),
            "wall_ms": round(wall_ms, 2),
            "latency_ms": summarize(latencies),
        }

    payload = json.dumps(report, indent=2)
    print(payload)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
