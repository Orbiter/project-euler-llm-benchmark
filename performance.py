#!/usr/bin/env python3
"""Measure native Ollama prompt/decode throughput on an M1 Mac Studio.

The values reported here use Ollama's own token counts and nanosecond timing
fields.  They therefore match the rates printed by ``ollama run --verbose``
instead of estimating throughput from wall-clock request time.

An OpenAI-compatible chat preflight runs before the native warm-up so failures
on /v1/chat/completions can be compared with those on /api/chat. Measurements
still use /api/chat for its separate prompt and decode timing fields.
"""

import argparse
import json
import platform
import random
import statistics
import subprocess
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_BENCHMARK_PATH = SCRIPT_DIR / "benchmark.json"
M1_MAC_STUDIO_MODEL_IDS = frozenset({"Mac13,1", "Mac13,2"})
MIN_PROMPT_TOKENS = 4_000
REQUEST_TIMEOUT_SECONDS = 1_200
UNLOAD_TIMEOUT_SECONDS = 30
UNLOAD_POLL_INTERVAL_SECONDS = 0.25
MAX_ERROR_RESPONSE_CHARS = 4_000
OLLAMA_SERVER_LOG = Path.home() / ".ollama" / "logs" / "server.log"
METAL_SAFE_NUM_BATCH = 16
_VERBOSE = ContextVar("verbose", default=False)

_ADJECTIVES = (
    "amber", "balanced", "coastal", "distributed", "efficient", "granular",
    "harmonic", "iterative", "measured", "northern", "predictable",
    "resilient", "seasonal", "stable", "technical", "urban",
)
_TEAMS = (
    "analysis", "engineering", "logistics", "operations", "planning",
    "quality", "research", "safety", "support", "validation",
)
_VERBS = (
    "assembled", "catalogued", "compared", "inspected", "measured",
    "processed", "reviewed", "sampled", "tested", "verified",
)
_OBJECTS = (
    "archives", "batteries", "datasets", "instruments", "modules",
    "networks", "prototypes", "reports", "sensors", "workflows",
)
_LOCATIONS = (
    "coastal observatory", "eastern laboratory", "harbor facility",
    "mountain station", "northern workshop", "regional data center",
    "river terminal", "southern warehouse", "urban research campus",
)
_CONDITIONS = (
    "careful calibration", "moderate latency", "predictable demand",
    "reduced variance", "stable temperature", "strict quality controls",
    "sustained throughput", "well documented procedures",
)


class PerformanceBenchmarkError(RuntimeError):
    """Raised when the benchmark cannot produce a valid measurement."""


class MissingMetalKernelError(PerformanceBenchmarkError):
    """The server log confirms the missing nine-expert Metal batch kernel."""


def _detail(message: str) -> None:
    if _VERBOSE.get():
        print(message, flush=True)


def _stage(message: str) -> None:
    """Flush before a blocking call, then append its result on the same line."""
    print(message, end="\n" if _VERBOSE.get() else " ", flush=True)


def _error_text(exc: Exception) -> str:
    if _VERBOSE.get():
        return str(exc)
    # A chained benchmark error can include multiple requests and response bodies.
    while isinstance(exc.__cause__, PerformanceBenchmarkError):
        exc = exc.__cause__
    if isinstance(exc.__cause__, requests.HTTPError):
        response = exc.__cause__.response
        if response is not None:
            return f"HTTP {response.status_code} · {' '.join(response.text.split())[:120]}"
    message = " ".join(str(exc).split())
    return message if len(message) <= 140 else message[:137] + "..."


def _sysctl_value(name: str) -> str:
    try:
        result = subprocess.run(
            ["sysctl", "-n", name],
            check=True,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise PerformanceBenchmarkError(f"Could not read {name} via sysctl.") from exc
    return result.stdout.strip()


def require_m1_mac_studio() -> tuple[str, str]:
    """Fail unless this process is running on an Apple M1 Mac Studio."""
    system = platform.system()
    architecture = platform.machine()
    if system != "Darwin" or architecture != "arm64":
        raise PerformanceBenchmarkError(
            "This benchmark may only run on an Apple Silicon Mac Studio M1 "
            f"(detected {system}/{architecture})."
        )

    model_id = _sysctl_value("hw.model")
    cpu_brand = _sysctl_value("machdep.cpu.brand_string")
    if model_id not in M1_MAC_STUDIO_MODEL_IDS or not cpu_brand.startswith("Apple M1"):
        raise PerformanceBenchmarkError(
            "This benchmark may only run on a Mac Studio with an Apple M1 chip "
            f"(detected model={model_id!r}, cpu={cpu_brand!r})."
        )
    return model_id, cpu_brand


def validate_local_api_base(api_base: str) -> str:
    """Return a normalized base URL and reject non-local Ollama servers."""
    parsed = urlparse(api_base)
    if parsed.scheme not in {"http", "https"}:
        raise PerformanceBenchmarkError("--api-base must use http or https.")
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise PerformanceBenchmarkError(
            "--api-base must point to localhost so the measured server is the "
            "verified M1 Mac Studio."
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise PerformanceBenchmarkError(
            "--api-base must be a server base URL without a path, query, or fragment."
        )
    return api_base.rstrip("/")


def list_ollama_models(api_base: str) -> list[str]:
    """Return the unique model names reported by the local Ollama server."""
    url = f"{api_base}/api/tags"
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        detail = ""
        if exc.response is not None:
            detail = f" Response: {exc.response.text[:500]}"
        raise PerformanceBenchmarkError(
            f"Could not list Ollama models at {url}.{detail}"
        ) from exc
    except ValueError as exc:
        raise PerformanceBenchmarkError(
            "Ollama returned invalid JSON while listing models."
        ) from exc

    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        raise PerformanceBenchmarkError(
            "Ollama's /api/tags response contains no model list."
        )

    models = {
        name
        for item in raw_models
        if isinstance(item, dict)
        for name in (item.get("name") or item.get("model"),)
        if isinstance(name, str) and name.strip()
    }
    return sorted(models, key=str.casefold)


def list_running_ollama_models(api_base: str) -> list[str]:
    """Return the model names currently loaded according to Ollama /api/ps."""
    url = f"{api_base}/api/ps"
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        detail = ""
        if exc.response is not None:
            detail = f" Response: {exc.response.text[:500]}"
        raise PerformanceBenchmarkError(
            f"Could not list running Ollama models at {url}.{detail}"
        ) from exc
    except ValueError as exc:
        raise PerformanceBenchmarkError(
            "Ollama returned invalid JSON while listing running models."
        ) from exc

    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        raise PerformanceBenchmarkError(
            "Ollama's /api/ps response contains no model list."
        )

    models = {
        name
        for item in raw_models
        if isinstance(item, dict)
        for name in (item.get("name") or item.get("model"),)
        if isinstance(name, str) and name.strip()
    }
    return sorted(models, key=str.casefold)


def unload_all_ollama_models(api_base: str) -> None:
    """Unload every active Ollama model and verify that RAM is clear."""
    installed_models = list_ollama_models(api_base)
    running_models = list_running_ollama_models(api_base)
    _detail(
        f"Pre-run cleanup: {len(installed_models)} installed, "
        f"{len(running_models)} active Ollama model(s).",
    )

    for model in running_models:
        _detail(f"Unloading active model {model}...")
        url = f"{api_base}/api/generate"
        try:
            response = requests.post(
                url,
                json={"model": model, "keep_alive": 0, "stream": False},
                timeout=120,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            detail = ""
            if exc.response is not None:
                detail = f" Response: {exc.response.text[:500]}"
            raise PerformanceBenchmarkError(
                f"Could not unload Ollama model {model!r}.{detail}"
            ) from exc

    deadline = time.monotonic() + UNLOAD_TIMEOUT_SECONDS
    while True:
        remaining_models = list_running_ollama_models(api_base)
        if not remaining_models:
            break
        if time.monotonic() >= deadline:
            raise PerformanceBenchmarkError(
                "Ollama still reports active models after unload: "
                + ", ".join(remaining_models)
            )
        time.sleep(UNLOAD_POLL_INTERVAL_SECONDS)
    _detail("Pre-run cleanup complete: no Ollama model is active.")


def build_long_prompt(run_number: int, record_count: int) -> str:
    """Build a long, deterministic prompt with a run-specific first token.

    Every measured run uses different content from the beginning. This avoids
    measuring a large prefix restored from Ollama's prompt cache.
    """
    rng = random.Random(91_337 + run_number)
    nonce = f"run-{run_number:04d}-{rng.getrandbits(64):016x}"
    lines = [
        nonce,
        "Read the complete synthetic operations log below. Retain its details ",
        "while reading; do not answer until the END OF LOG marker.",
        "",
    ]

    for record_number in range(1, record_count + 1):
        amount = rng.randint(120, 9_800)
        days = rng.randint(3, 180)
        lines.append(
            f"Record {record_number:04d}: During the {rng.choice(_ADJECTIVES)} "
            f"cycle, the {rng.choice(_TEAMS)} team {rng.choice(_VERBS)} "
            f"{amount} {rng.choice(_ADJECTIVES)} {rng.choice(_OBJECTS)} at the "
            f"{rng.choice(_LOCATIONS)}. The activity was associated with "
            f"{rng.choice(_CONDITIONS)} and scheduled for another review after "
            f"{days} days."
        )

    lines.extend((
        "",
        "END OF LOG",
        "Write a detailed report of at least 800 words. Discuss recurring operational "
        "patterns, possible bottlenecks, data-quality risks, capacity planning, and "
        "concrete recommendations. Use continuous prose and do not quote the log.",
    ))
    return "\n".join(lines)


def _post_json(
    session: requests.Session,
    url: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Log request settings and response diagnostics without dumping long prompts."""
    if _VERBOSE.get():
        settings = {key: value for key, value in payload.items() if key != "messages"}
        settings["messages"] = [
            {"role": message["role"], "content_chars": len(message["content"])}
            for message in payload.get("messages", [])
        ]
        _detail(f"API request: POST {url}")
        _detail(f"  Parameters: {json.dumps(settings, sort_keys=True)}")
        _detail(f"  Timeout: {REQUEST_TIMEOUT_SECONDS}s")
    started = time.monotonic()
    response = None

    try:
        response = session.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
        _detail(
            f"API response: POST {url}: HTTP {response.status_code} "
            f"after {time.monotonic() - started:.2f}s "
            f"(Content-Type: {response.headers.get('Content-Type', 'unknown')})",
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        if data.get("error"):
            raise ValueError(f"API returned an error: {data['error']}")
    except (requests.RequestException, ValueError) as exc:
        if response is None and isinstance(exc, requests.RequestException):
            response = exc.response
        detail = (
            f"POST {url} failed after {time.monotonic() - started:.2f}s: "
            f"{type(exc).__name__}: {exc}"
        )
        if response is not None:
            body = response.text
            excerpt = body[:MAX_ERROR_RESPONSE_CHARS]
            if len(body) > MAX_ERROR_RESPONSE_CHARS:
                excerpt += f" ... [truncated; {len(body)} characters total]"
            detail += f"; HTTP {response.status_code}; Response: {excerpt!r}"
        else:
            detail += "; no HTTP response received"
        _detail(f"API error: {detail}")
        raise PerformanceBenchmarkError(detail) from exc

    if not _VERBOSE.get():
        return data

    metrics = {
        key: data[key]
        for key in (
            "done", "done_reason", "total_duration", "load_duration",
            "prompt_eval_count", "prompt_eval_cached_count", "prompt_eval_duration", "eval_count",
            "eval_duration", "usage",
        )
        if key in data
    }
    _detail(f"  Response keys: {', '.join(sorted(data))}")
    if metrics:
        _detail(f"  Metrics (durations in ns): {json.dumps(metrics, sort_keys=True)}")
    return data


def _post_openai_chat(
    session: requests.Session,
    api_base: str,
    model: str,
) -> dict[str, Any]:
    """Exercise Ollama's OpenAI-compatible endpoint independently of timing calls."""
    url = f"{api_base}/v1/chat/completions"
    data = _post_json(session, url, {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the single word ready."}],
        "stream": False,
        "temperature": 0,
        "seed": 91_336,
        "max_tokens": 8,
        "reasoning_effort": "none",
    })
    choices = data.get("choices")
    if (
        not isinstance(choices, list)
        or not choices
        or not isinstance(choices[0], dict)
        or not isinstance(choices[0].get("message"), dict)
    ):
        raise PerformanceBenchmarkError(
            f"POST {url} returned no chat completion; response keys: {sorted(data)}"
        )
    return data


def _ollama_log_position() -> tuple[int, int] | None:
    try:
        status = OLLAMA_SERVER_LOG.stat()
        return status.st_ino, status.st_size
    except OSError:
        return None


def _missing_metal_kernel_since(position: tuple[int, int] | None) -> str | None:
    """Only inspect newly appended log lines, so old crashes cannot trigger retries."""
    if position is None:
        return None
    try:
        with OLLAMA_SERVER_LOG.open("rb") as log:
            status = OLLAMA_SERVER_LOG.stat()
            if status.st_ino != position[0] or status.st_size < position[1]:
                return None
            log.seek(max(position[1], status.st_size - 65_536))
            lines = log.read(65_536).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if (
            "kernel not found in any metal library" in line
            and "kernel_mul_mm_id_map0_ne20_9'" in line
        ):
            return line
    return None


def _post_chat(
    session: requests.Session,
    api_base: str,
    model: str,
    prompt: str,
    *,
    num_ctx: int,
    num_predict: int,
    seed: int,
    num_batch: int | None = None,
) -> dict[str, Any]:
    options = {
        "temperature": 0,
        "seed": seed,
        "num_ctx": num_ctx,
        "num_predict": num_predict,
    }
    if num_batch is not None:
        options["num_batch"] = num_batch
    log_position = _ollama_log_position()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "keep_alive": "10m",
        "options": options,
    }
    try:
        return _post_json(session, f"{api_base}/api/chat", payload)
    except PerformanceBenchmarkError as exc:
        if "unexpected eof" in str(exc).lower():
            kernel_error = _missing_metal_kernel_since(log_position)
            if kernel_error:
                raise MissingMetalKernelError(
                    f"{exc}; Ollama server log: {kernel_error}"
                ) from exc
        raise


def _rate(data: dict[str, Any], count_key: str, duration_key: str) -> float:
    count = data.get(count_key)
    duration = data.get(duration_key)
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise PerformanceBenchmarkError(
            f"Ollama response has no positive integer {count_key!r}."
        )
    if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
        raise PerformanceBenchmarkError(
            f"Ollama response has no positive integer {duration_key!r}."
        )
    return count * 1_000_000_000 / duration


def measure_performance(
    api_base: str,
    model: str,
    *,
    runs: int,
    prompt_records: int,
    num_ctx: int,
    num_predict: int,
    num_batch: int | None = None,
) -> tuple[int, int]:
    """Warm the model, measure several runs, and return rounded medians."""
    with requests.Session() as session:
        _stage("  API-Test ...")
        openai_error = None
        try:
            _post_openai_chat(session, api_base, model)
        except PerformanceBenchmarkError as exc:
            openai_error = exc
            print(f"Warnung: {_error_text(exc)}", flush=True)
            print("  Weiter mit der nativen Ollama-API.", flush=True)
        else:
            print("OK", end="\n" if _VERBOSE.get() else " |", flush=True)

        try:
            try:
                return _measure_native_performance(
                    session, api_base, model, runs=runs, prompt_records=prompt_records,
                    num_ctx=num_ctx, num_predict=num_predict, num_batch=num_batch,
                )
            except MissingMetalKernelError as exc:
                if num_batch is not None and num_batch < 32:
                    raise
                _detail(f"Confirmed Metal kernel failure: {exc}")
                print(
                    "Fehlender Metal-Kernel. Messungen aus Versuch 1 verworfen.\n"
                    f"  Neustart mit num_batch={METAL_SAFE_NUM_BATCH}. "
                    "Die kleinere Batchgröße beeinflusst den Prompt-Durchsatz.",
                    flush=True,
                )
                try:
                    return _measure_native_performance(
                        session, api_base, model, runs=runs, prompt_records=prompt_records,
                        num_ctx=num_ctx, num_predict=num_predict,
                        num_batch=METAL_SAFE_NUM_BATCH, prompt_run_offset=runs,
                    )
                except PerformanceBenchmarkError as retry_error:
                    raise PerformanceBenchmarkError(
                        f"Original native benchmark failed: {exc}; "
                        f"retry with num_batch={METAL_SAFE_NUM_BATCH} failed: {retry_error}"
                    ) from retry_error
        except PerformanceBenchmarkError as exc:
            preflight_detail = (
                f"OpenAI-compatible preflight failed: {openai_error}"
                if openai_error is not None
                else "OpenAI-compatible preflight succeeded"
            )
            raise PerformanceBenchmarkError(
                f"{preflight_detail}; {exc}"
            ) from exc


def _measure_native_performance(
    session: requests.Session,
    api_base: str,
    model: str,
    *,
    runs: int,
    prompt_records: int,
    num_ctx: int,
    num_predict: int,
    num_batch: int | None,
    prompt_run_offset: int = 0,
) -> tuple[int, int]:
    output_rates: list[float] = []
    prompt_rates: list[float] = []
    attempt = 2 if prompt_run_offset else 1
    batch_label = f" (num_batch={num_batch})" if num_batch is not None else ""
    _stage(f"  Versuch {attempt} · Warm-up{batch_label} ...")
    try:
        _post_chat(
            session, api_base, model, "Reply with the single word ready.",
            num_ctx=num_ctx, num_predict=8, seed=91_336, num_batch=num_batch,
        )
    except PerformanceBenchmarkError as exc:
        raise type(exc)(f"native Ollama warm-up failed: {exc}") from exc

    print("OK", flush=True)
    for run_number in range(1, runs + 1):
        _stage(f"  Messung {run_number}/{runs} ...")
        started = time.monotonic()
        prompt_number = run_number + prompt_run_offset
        prompt = build_long_prompt(prompt_number, prompt_records)
        try:
            data = _post_chat(
                session,
                api_base,
                model,
                prompt,
                num_ctx=num_ctx,
                num_predict=num_predict,
                seed=91_337 + prompt_number,
                num_batch=num_batch,
            )
        except PerformanceBenchmarkError as exc:
            raise type(exc)(f"native Ollama run {run_number}/{runs} failed: {exc}") from exc

        prompt_count = data.get("prompt_eval_count")
        if not isinstance(prompt_count, int) or prompt_count < MIN_PROMPT_TOKENS:
            raise PerformanceBenchmarkError(
                f"Run {run_number} evaluated only {prompt_count!r} prompt tokens; "
                f"at least {MIN_PROMPT_TOKENS} are required. Increase "
                "--prompt-records or --num-ctx."
            )

        output_rate = _rate(data, "eval_count", "eval_duration")
        prompt_rate = _rate(data, "prompt_eval_count", "prompt_eval_duration")
        output_rates.append(output_rate)
        prompt_rates.append(prompt_rate)
        print(
            f"Output {output_rate:8.2f} tok/s | Prompt {prompt_rate:9.2f} tok/s"
            f" | {time.monotonic() - started:.1f} s",
            flush=True,
        )

    return round(statistics.median(output_rates)), round(statistics.median(prompt_rates))


def load_benchmark(benchmark_path: Path) -> dict[str, Any]:
    """Read and validate benchmark.json."""
    try:
        with benchmark_path.open("r", encoding="utf-8") as benchmark_file:
            benchmark = json.load(benchmark_file)
    except FileNotFoundError as exc:
        raise PerformanceBenchmarkError(f"Benchmark file not found: {benchmark_path}") from exc
    except json.JSONDecodeError as exc:
        raise PerformanceBenchmarkError(
            f"Benchmark file is not valid JSON: {benchmark_path}"
        ) from exc

    if not isinstance(benchmark, dict):
        raise PerformanceBenchmarkError("benchmark.json must contain a JSON object.")
    return benchmark


def has_performance_values(entry: Any) -> bool:
    """Return whether an entry already has both valid stored integer rates."""
    if not isinstance(entry, dict):
        return False
    values = (
        entry.get("_output_tokens_per_second"),
        entry.get("_prompt_tokens_per_second"),
    )
    return all(
        isinstance(value, int) and not isinstance(value, bool) and value > 0
        for value in values
    )


def benchmark_store_names(benchmark: dict[str, Any], model: str) -> list[str]:
    """Use every existing entry for the model, defaulting to its base name."""
    names = [
        name
        for name in (model, f"{model}-think", f"{model}-no_think")
        if name in benchmark
    ]
    return names or [model]


def has_consistent_performance(benchmark: dict[str, Any], store_names: list[str]) -> bool:
    """Skip a model only when every entry has the same valid rates."""
    rates = set()
    for name in store_names:
        entry = benchmark.get(name)
        if not has_performance_values(entry):
            return False
        rates.add((entry["_output_tokens_per_second"], entry["_prompt_tokens_per_second"]))
    return len(rates) == 1


def update_benchmark_entries(
    benchmark_path: Path,
    store_names: list[str],
    output_tokens_per_second: int,
    prompt_tokens_per_second: int,
) -> None:
    """Update the two performance fields for one or more benchmark entries."""
    benchmark = load_benchmark(benchmark_path)
    for store_name in store_names:
        entry = benchmark.setdefault(store_name, {})
        if not isinstance(entry, dict):
            raise PerformanceBenchmarkError(
                f"Benchmark entry {store_name!r} must be a JSON object."
            )

        entry["_output_tokens_per_second"] = int(output_tokens_per_second)
        entry["_prompt_tokens_per_second"] = int(prompt_tokens_per_second)

    temporary_path = benchmark_path.with_name(f".{benchmark_path.name}.performance.tmp")
    try:
        with temporary_path.open("w", encoding="utf-8") as benchmark_file:
            json.dump(benchmark, benchmark_file, indent=4)
            benchmark_file.write("\n")
        temporary_path.replace(benchmark_path)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise PerformanceBenchmarkError(
            f"Could not update benchmark file: {benchmark_path}"
        ) from exc


def update_benchmark(
    benchmark_path: Path,
    store_name: str,
    output_tokens_per_second: int,
    prompt_tokens_per_second: int,
) -> None:
    """Update exactly the two performance fields for one benchmark entry."""
    update_benchmark_entries(
        benchmark_path,
        [store_name],
        output_tokens_per_second,
        prompt_tokens_per_second,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure native Ollama prompt/output throughput on an M1 Mac Studio "
            "and store the rounded median rates in benchmark.json."
        )
    )
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--model", help="benchmark one Ollama model")
    selection.add_argument(
        "--all",
        action="store_true",
        help="benchmark local Ollama models with missing, invalid or inconsistent rates",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="show model selection, API requests, timing details and full errors",
    )
    parser.add_argument(
        "--store-name",
        help="write only this entry (default: all matching benchmark.json entries)",
    )
    parser.add_argument(
        "--api-base",
        default="http://localhost:11434",
        help="local Ollama base URL (default: http://localhost:11434)",
    )
    parser.add_argument("--runs", type=int, default=5, help="measured runs (default: 5)")
    parser.add_argument(
        "--prompt-records",
        type=int,
        default=200,
        help="synthetic records in each long prompt (default: 200)",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=16_384,
        help="Ollama context size used for the test (default: 16384)",
    )
    parser.add_argument(
        "--num-batch",
        type=int,
        help=(
            "native Ollama prompt batch size (default: server setting; "
            "automatically retry with 16 for a confirmed missing nine-expert Metal kernel)"
        ),
    )
    parser.add_argument(
        "--num-predict",
        type=int,
        default=512,
        help="maximum generated tokens per run (default: 512)",
    )
    parser.add_argument(
        "--benchmark",
        type=Path,
        default=DEFAULT_BENCHMARK_PATH,
        help="benchmark JSON path (default: benchmark.json beside this script)",
    )
    return parser


def measure_and_store(
    *,
    api_base: str,
    model: str,
    store_names: list[str],
    benchmark_path: Path,
    runs: int,
    prompt_records: int,
    num_ctx: int,
    num_predict: int,
    num_batch: int | None = None,
) -> tuple[int, int]:
    """Benchmark one model and immediately persist its two rates."""
    _stage("  Ollama vorbereiten ...")
    unload_all_ollama_models(api_base)
    print("OK", flush=True)
    output_rate, prompt_rate = measure_performance(
        api_base,
        model,
        runs=runs,
        prompt_records=prompt_records,
        num_ctx=num_ctx,
        num_predict=num_predict,
        num_batch=num_batch,
    )
    update_benchmark_entries(
        benchmark_path,
        store_names,
        output_rate,
        prompt_rate,
    )
    _detail(f"Stored in {benchmark_path}: {', '.join(store_names)}")
    return output_rate, prompt_rate


def _print_summary(
    results: dict[str, tuple[int, int] | None], skipped: int, elapsed: float,
) -> None:
    failures = sum(rates is None for rates in results.values())
    print(
        f"\nErgebnisse nach {elapsed:.1f} s  |  {len(results) - failures} gespeichert"
        f"  |  {failures} fehlgeschlagen  |  {skipped} übersprungen"
    )
    if len(results) > 1:
        print("\nMedian in tok/s")
        print("     Output     Prompt  Modell")
        for model, rates in results.items():
            if rates is None:
                print(f"     FEHLER          -  {model}")
            else:
                print(f"{rates[0]:11d}{rates[1]:11d}  {model}")
    if failures and not _VERBOSE.get():
        print("Für ausführliche Fehlerdetails --verbose verwenden.")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    token = _VERBOSE.set(args.verbose)

    try:
        # This must remain before API validation, session creation, or warm-up.
        model_id, cpu_brand = require_m1_mac_studio()

        if args.runs < 1:
            raise PerformanceBenchmarkError("--runs must be at least 1.")
        if args.prompt_records < 1:
            raise PerformanceBenchmarkError("--prompt-records must be at least 1.")
        if args.num_ctx < MIN_PROMPT_TOKENS + args.num_predict:
            raise PerformanceBenchmarkError(
                f"--num-ctx must be at least {MIN_PROMPT_TOKENS + args.num_predict}."
            )
        if args.num_predict < 1:
            raise PerformanceBenchmarkError("--num-predict must be at least 1.")
        if args.num_batch is not None and args.num_batch < 1:
            raise PerformanceBenchmarkError("--num-batch must be at least 1.")
        if args.all and args.store_name:
            raise PerformanceBenchmarkError("--store-name cannot be used with --all.")

        api_base = validate_local_api_base(args.api_base)
        benchmark_path = args.benchmark.resolve()
        _detail(f"Hardware verified: {model_id}, {cpu_brand}")
        started = time.monotonic()
        targets = {}
        skipped = 0
        if args.all:
            models = list_ollama_models(api_base)
            benchmark = load_benchmark(benchmark_path)
            for model in models:
                names = benchmark_store_names(benchmark, model)
                if has_consistent_performance(benchmark, names):
                    skipped += 1
                    _detail(f"Skip {model}: {', '.join(names)}")
                else:
                    targets[model] = names
                    _detail(f"Benchmark {model}: {', '.join(names)}")
            print(
                f"Installiert: {len(models)}  |  {skipped} übersprungen"
                f"  |  {len(targets)} zu messen",
                flush=True,
            )
            if not targets:
                return 0
        elif args.store_name:
            targets[args.model] = [args.store_name]
        else:
            targets[args.model] = benchmark_store_names(load_benchmark(benchmark_path), args.model)

        print(f"Messungen je Modell: {args.runs} · API-Test und Warm-up zählen nicht mit.", flush=True)
        results = {}
        failures = 0
        for position, (model, store_names) in enumerate(targets.items(), start=1):
            print(
                f"\n[{position}/{len(targets)}] {model}  |  "
                f"{len(results) - failures} gespeichert  |  {failures} fehlgeschlagen",
                flush=True,
            )
            try:
                rates = measure_and_store(
                    api_base=api_base,
                    model=model,
                    store_names=store_names,
                    benchmark_path=benchmark_path,
                    runs=args.runs,
                    prompt_records=args.prompt_records,
                    num_ctx=args.num_ctx,
                    num_predict=args.num_predict,
                    num_batch=args.num_batch,
                )
            except PerformanceBenchmarkError as exc:
                failures += 1
                results[model] = None
                print("FEHLER", flush=True)
                print(f"  {model}: {_error_text(exc)}", file=sys.stderr, flush=True)
                continue

            results[model] = rates
            print(
                f"  Median          Output {rates[0]:8d} tok/s | Prompt {rates[1]:9d} tok/s"
                " | gespeichert",
                flush=True,
            )

        _print_summary(results, skipped, time.monotonic() - started)
        return 1 if failures else 0
    except PerformanceBenchmarkError as exc:
        print(f"performance.py: error: {_error_text(exc)}", file=sys.stderr)
        return 1
    finally:
        _VERBOSE.reset(token)


if __name__ == "__main__":
    raise SystemExit(main())
