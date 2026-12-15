import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import performance


def make_response(body, status=200):
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = "application/json"
    response._content = body.encode("utf-8")
    return response


class HardwareGuardTests(unittest.TestCase):
    @patch("performance._post_openai_chat")
    @patch("performance._post_chat")
    @patch("performance.unload_all_ollama_models")
    @patch("performance.list_ollama_models")
    @patch("performance.platform.machine", return_value="x86_64")
    @patch("performance.platform.system", return_value="Linux")
    def test_main_terminates_before_request_on_wrong_hardware(
        self, _system, _machine, list_models, unload_models, post_chat, post_openai
    ):
        result = performance.main(["--all"])

        self.assertEqual(result, 1)
        list_models.assert_not_called()
        unload_models.assert_not_called()
        post_chat.assert_not_called()
        post_openai.assert_not_called()

    @patch("performance._sysctl_value")
    @patch("performance.platform.machine", return_value="arm64")
    @patch("performance.platform.system", return_value="Darwin")
    def test_m1_ultra_mac_studio_is_accepted(self, _system, _machine, sysctl):
        sysctl.side_effect = ["Mac13,2", "Apple M1 Ultra"]

        self.assertEqual(
            performance.require_m1_mac_studio(),
            ("Mac13,2", "Apple M1 Ultra"),
        )

    @patch("performance._sysctl_value")
    @patch("performance.platform.machine", return_value="arm64")
    @patch("performance.platform.system", return_value="Darwin")
    def test_newer_mac_studio_is_rejected(self, _system, _machine, sysctl):
        sysctl.side_effect = ["Mac14,13", "Apple M2 Ultra"]

        with self.assertRaises(performance.PerformanceBenchmarkError):
            performance.require_m1_mac_studio()


class RequestDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        token = performance._VERBOSE.set(True)
        self.addCleanup(performance._VERBOSE.reset, token)

    def test_native_request_logs_settings_status_and_timings_without_prompt(self):
        session = Mock()
        session.post.return_value = make_response(json.dumps({
            "done": True,
            "prompt_eval_count": 5_000,
            "prompt_eval_duration": 2_000_000_000,
            "eval_count": 100,
            "eval_duration": 1_000_000_000,
        }))
        output = io.StringIO()

        with redirect_stdout(output):
            performance._post_chat(
                session, "http://localhost:11434", "test-model", "long prompt content",
                num_ctx=16_384, num_predict=512, seed=42,
            )

        log = output.getvalue()
        self.assertIn("POST http://localhost:11434/api/chat", log)
        self.assertIn('"num_ctx": 16384', log)
        self.assertIn('"think": false', log)
        self.assertIn('"content_chars": 19', log)
        self.assertIn("HTTP 200", log)
        self.assertIn('"eval_duration": 1000000000', log)
        self.assertNotIn("long prompt content", log)
        self.assertEqual(session.post.call_args.kwargs["timeout"], 1_200)
        self.assertNotIn("num_batch", session.post.call_args.kwargs["json"]["options"])

    def test_explicit_batch_size_is_sent_in_native_options(self):
        session = Mock()
        session.post.return_value = make_response('{"done": true}')
        with redirect_stdout(io.StringIO()):
            performance._post_chat(
                session, "http://localhost:11434", "test-model", "prompt",
                num_ctx=16_384, num_predict=512, seed=42, num_batch=16,
            )
        self.assertEqual(session.post.call_args.kwargs["json"]["options"]["num_batch"], 16)

    def test_openai_preflight_uses_compatibility_endpoint_and_parameters(self):
        session = Mock()
        session.post.return_value = make_response(json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "ready"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1},
        }))
        output = io.StringIO()

        with redirect_stdout(output):
            performance._post_openai_chat(session, "http://localhost:11434", "test-model")

        self.assertEqual(
            session.post.call_args.args[0],
            "http://localhost:11434/v1/chat/completions",
        )
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["max_tokens"], 8)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertNotIn("options", payload)
        self.assertIn('"completion_tokens": 1', output.getvalue())

    def test_http_error_preserves_status_response_and_exception_type(self):
        session = Mock()
        session.post.return_value = make_response('{"error":"unexpected EOF"}', status=500)
        output = io.StringIO()

        with redirect_stdout(output), self.assertRaises(
            performance.PerformanceBenchmarkError
        ) as raised:
            performance._post_openai_chat(session, "http://localhost:11434", "test-model")

        for detail in ("/v1/chat/completions", "HTTP 500", "HTTPError", "unexpected EOF"):
            self.assertIn(detail, str(raised.exception))
            self.assertIn(detail, output.getvalue())
        self.assertIsInstance(raised.exception.__cause__, requests.HTTPError)

    def test_transport_error_includes_exception_message_without_response(self):
        for exception in (
            requests.ConnectionError("connection refused"),
            requests.Timeout("read timed out"),
        ):
            with self.subTest(exception=exception):
                session = Mock()
                session.post.side_effect = exception
                with redirect_stdout(io.StringIO()), self.assertRaises(
                    performance.PerformanceBenchmarkError
                ) as raised:
                    performance._post_openai_chat(session, "http://localhost:11434", "test-model")

                self.assertIn(type(exception).__name__, str(raised.exception))
                self.assertIn(str(exception), str(raised.exception))
                self.assertIn("no HTTP response received", str(raised.exception))

    def test_invalid_json_and_embedded_error_include_response_body(self):
        for body in ("not JSON", "[]", '{"error":"runner stopped"}'):
            with self.subTest(body=body):
                session = Mock()
                session.post.return_value = make_response(body)
                with redirect_stdout(io.StringIO()), self.assertRaises(
                    performance.PerformanceBenchmarkError
                ) as raised:
                    performance._post_openai_chat(session, "http://localhost:11434", "test-model")

                self.assertIn(body, str(raised.exception))
                self.assertIn("HTTP 200", str(raised.exception))

    def test_invalid_completion_is_not_reported_as_preflight_success(self):
        session = Mock()
        session.post.return_value = make_response('{"choices": []}')
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(
            performance.PerformanceBenchmarkError, "returned no chat completion"
        ):
            performance._post_openai_chat(session, "http://localhost:11434", "test-model")

    def test_long_error_response_is_bounded_and_truncation_is_explicit(self):
        session = Mock()
        session.post.return_value = make_response("x" * 5_000, status=500)
        with redirect_stdout(io.StringIO()), self.assertRaises(
            performance.PerformanceBenchmarkError
        ) as raised:
            performance._post_openai_chat(session, "http://localhost:11434", "test-model")

        self.assertIn("truncated; 5000 characters total", str(raised.exception))
        self.assertNotIn("x" * 4_001, str(raised.exception))


class PerformanceCalculationTests(unittest.TestCase):
    def test_rate_uses_ollama_nanosecond_duration(self):
        data = {"eval_count": 75, "eval_duration": 826_062_839}

        self.assertAlmostEqual(
            performance._rate(data, "eval_count", "eval_duration"),
            90.792,
            places=3,
        )

    def test_benchmark_update_preserves_entry_and_adds_only_two_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "benchmark.json"
            path.write_text(
                json.dumps({"model-a": {"python-200": 12.5}}),
                encoding="utf-8",
            )

            performance.update_benchmark(path, "model-a", 91, 225)
            updated = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(
            updated,
            {
                "model-a": {
                    "python-200": 12.5,
                    "_output_tokens_per_second": 91,
                    "_prompt_tokens_per_second": 225,
                }
            },
        )
        self.assertIsInstance(updated["model-a"]["_output_tokens_per_second"], int)
        self.assertIsInstance(updated["model-a"]["_prompt_tokens_per_second"], int)

    def test_only_two_positive_integer_values_count_as_complete(self):
        self.assertTrue(
            performance.has_performance_values({
                "_output_tokens_per_second": 91,
                "_prompt_tokens_per_second": 225,
            })
        )
        self.assertFalse(
            performance.has_performance_values({
                "_output_tokens_per_second": 91,
            })
        )

    def test_existing_think_variants_are_both_selected(self):
        benchmark = {
            "model-a-think": {"python-200": 10},
            "model-a-no_think": {"python-200": 11},
        }

        self.assertEqual(
            performance.benchmark_store_names(benchmark, "model-a"),
            ["model-a-think", "model-a-no_think"],
        )

    def test_base_name_is_used_when_no_think_variant_exists(self):
        self.assertEqual(
            performance.benchmark_store_names({}, "new-model"),
            ["new-model"],
        )
        self.assertFalse(
            performance.has_performance_values({
                "_output_tokens_per_second": 91.5,
                "_prompt_tokens_per_second": 225,
            })
        )

    @patch("performance.measure_performance")
    @patch("performance.unload_all_ollama_models")
    @patch("performance.list_ollama_models")
    @patch("performance.require_m1_mac_studio")
    def test_all_skips_complete_models_and_benchmarks_the_rest(
        self, hardware, list_models, unload_models, measure
    ):
        hardware.return_value = ("Mac13,2", "Apple M1 Ultra")
        list_models.return_value = ["complete-model", "missing-model", "partial-model"]
        measure.side_effect = [(101, 201), (102, 202)]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "benchmark.json"
            path.write_text(
                json.dumps({
                    "complete-model": {
                        "_output_tokens_per_second": 90,
                        "_prompt_tokens_per_second": 190,
                    },
                    "partial-model-think": {"_output_tokens_per_second": 80},
                    "partial-model-no_think": {
                        "_output_tokens_per_second": 81,
                        "_prompt_tokens_per_second": 181,
                    },
                }),
                encoding="utf-8",
            )

            result = performance.main([
                "--all",
                "--runs", "1",
                "--benchmark", str(path),
            ])
            updated = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(result, 0)
        self.assertEqual(
            [call.args[1] for call in measure.call_args_list],
            ["missing-model", "partial-model"],
        )
        self.assertEqual(unload_models.call_count, 2)
        self.assertEqual(
            updated["complete-model"],
            {
                "_output_tokens_per_second": 90,
                "_prompt_tokens_per_second": 190,
            },
        )
        self.assertEqual(updated["missing-model"]["_output_tokens_per_second"], 101)
        self.assertEqual(
            updated["partial-model-think"]["_prompt_tokens_per_second"],
            202,
        )
        self.assertEqual(
            updated["partial-model-no_think"]["_output_tokens_per_second"],
            102,
        )

    @patch("performance.measure_performance", return_value=(101, 201))
    @patch("performance.unload_all_ollama_models")
    @patch("performance.list_ollama_models", return_value=["model-a"])
    @patch("performance.require_m1_mac_studio", return_value=("Mac13,2", "Apple M1 Ultra"))
    def test_all_refreshes_base_and_variants_once_when_rates_are_missing_or_differ(
        self, _hardware, _list_models, _unload_models, measure
    ):
        rates = {"_output_tokens_per_second": 90, "_prompt_tokens_per_second": 190}
        for base_rates in ({}, {**rates, "_prompt_tokens_per_second": 191}):
            with self.subTest(base_rates=base_rates), tempfile.TemporaryDirectory() as directory:
                measure.reset_mock()
                path = Path(directory) / "benchmark.json"
                benchmark = {
                    "model-a": {"python-200": 10, **base_rates},
                    "model-a-think": {"python-200": 11, **rates},
                    "model-a-no_think": {"python-200": 12, **rates},
                    "model-a-large-think": {"python-200": 13},
                }
                path.write_text(json.dumps(benchmark), encoding="utf-8")
                args = ["--all", "--benchmark", str(path)]
                self.assertEqual(performance.main(args), 0)
                for name in ("model-a", "model-a-think", "model-a-no_think"):
                    benchmark[name].update(_output_tokens_per_second=101, _prompt_tokens_per_second=201)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), benchmark)

                self.assertEqual(performance.main(args), 0)
                measure.assert_called_once()

    @patch("performance.requests.post")
    @patch("performance.list_running_ollama_models")
    @patch("performance.list_ollama_models")
    def test_pre_run_cleanup_unloads_every_active_model_and_verifies(
        self, list_models, list_running, post
    ):
        list_models.return_value = ["model-a", "model-b", "model-c"]
        list_running.side_effect = [["model-a", "model-c"], []]
        post.return_value = Mock()

        performance.unload_all_ollama_models("http://localhost:11434")

        self.assertEqual(list_models.call_count, 1)
        self.assertEqual(list_running.call_count, 2)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [call.kwargs["json"] for call in post.call_args_list],
            [
                {"model": "model-a", "keep_alive": 0, "stream": False},
                {"model": "model-c", "keep_alive": 0, "stream": False},
            ],
        )

    @patch("performance.requests.post")
    @patch("performance.time.sleep")
    @patch("performance.time.monotonic", side_effect=[0, 31])
    @patch("performance.list_running_ollama_models")
    @patch("performance.list_ollama_models", return_value=["model-a"])
    def test_pre_run_cleanup_fails_if_a_model_remains_active(
        self, _list_models, list_running, _monotonic, _sleep, post
    ):
        list_running.side_effect = [["model-a"], ["model-a"]]
        post.return_value = Mock()

        with self.assertRaisesRegex(
            performance.PerformanceBenchmarkError,
            "still reports active models",
        ):
            performance.unload_all_ollama_models("http://localhost:11434")

    @patch("performance.requests.Session")
    @patch("performance._post_chat")
    @patch("performance._post_openai_chat")
    def test_measurement_returns_rounded_medians(self, post_openai, post_chat, session_class):
        session_class.return_value.__enter__.return_value = Mock()
        post_chat.side_effect = [
            {},  # warm-up response is intentionally not included
            {
                "eval_count": 100,
                "eval_duration": 1_000_000_000,
                "prompt_eval_count": 5_000,
                "prompt_eval_duration": 2_000_000_000,
            },
            {
                "eval_count": 101,
                "eval_duration": 500_000_000,
                "prompt_eval_count": 5_000,
                "prompt_eval_duration": 1_000_000_000,
            },
            {
                "eval_count": 99,
                "eval_duration": 330_000_000,
                "prompt_eval_count": 5_000,
                "prompt_eval_duration": 500_000_000,
            },
        ]

        rates = performance.measure_performance(
            "http://localhost:11434",
            "test-model",
            runs=3,
            prompt_records=1,
            num_ctx=8_192,
            num_predict=100,
        )

        self.assertEqual(rates, (202, 5_000))
        post_openai.assert_called_once()
        self.assertEqual(post_chat.call_count, 4)


class ProgressTests(unittest.TestCase):
    @patch("performance.require_m1_mac_studio", return_value=("Mac13,2", "Apple M1 Ultra"))
    @patch("performance.unload_all_ollama_models")
    @patch("performance.list_ollama_models", return_value=["done", "broken", "model-a", "model-b"])
    @patch("performance.requests.Session")
    def test_all_reports_live_progress_results_and_failures(
        self, session_class, _models, _unload, _hardware
    ):
        output, errors = io.StringIO(), io.StringIO()
        preflight = make_response('{"choices": [{"message": {"content": "ready"}}]}')
        measured = make_response(json.dumps({
            "eval_count": 100, "eval_duration": 1_000_000_000,
            "prompt_eval_count": 5_000, "prompt_eval_duration": 2_000_000_000,
        }))

        def respond(_url, json, **_kwargs):
            if "options" not in json:
                return preflight
            if json["model"] == "broken":
                return make_response('{"error":"runner stopped"}', status=500)
            if json["options"]["num_predict"] == 8:
                return make_response("{}")
            if json["model"] == "model-b":
                self.assertRegex(output.getvalue(), r"Median +Output +100 tok/s .*2500 tok/s .*gespeichert")
            self.assertTrue(output.getvalue().rstrip().endswith(("Messung 1/2 ...", "Messung 2/2 ...")))
            return measured

        session_class.return_value.__enter__.return_value.post.side_effect = respond
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output), redirect_stderr(errors):
            path = Path(directory) / "benchmark.json"
            path.write_text(json.dumps({
                "done": {"_output_tokens_per_second": 80, "_prompt_tokens_per_second": 150},
                "model-a-think": {}, "model-a-no_think": {},
            }))
            result = performance.main(["--all", "--benchmark", str(path), "--runs", "2"])

        self.assertEqual(result, 1)
        log = output.getvalue()
        self.assertIn("1 übersprungen  |  3 zu messen", log)
        self.assertIn("[3/3] model-b  |  1 gespeichert  |  1 fehlgeschlagen", log)
        self.assertEqual(log.count("Messung 2/2"), 2)
        self.assertRegex(log, r"Messung 1/2 .*Output +100\.00 tok/s .*Prompt +2500\.00 tok/s")
        self.assertIn("2 gespeichert  |  1 fehlgeschlagen  |  1 übersprungen", log)
        self.assertRegex(log, r"FEHLER +- +broken")
        self.assertRegex(log, r"100 +2500 +model-a")
        self.assertRegex(log, r"100 +2500 +model-b")
        self.assertIn("runner stopped", errors.getvalue())
        for detail in ("API request", "Parameters:", "Metrics", "Response keys", "/api/chat"):
            self.assertNotIn(detail, log)

    @patch("performance.require_m1_mac_studio", return_value=("Mac13,2", "Apple M1 Ultra"))
    @patch("performance.unload_all_ollama_models")
    @patch("performance.requests.Session")
    def test_single_model_verbose_diagnostics_are_opt_in(self, session_class, _unload, _hardware):
        responses = [
            make_response('{"choices": [{"message": {}}]}'),
            make_response('{}'),
            make_response(json.dumps({
                "eval_count": 100, "eval_duration": 1_000_000_000,
                "prompt_eval_count": 5_000, "prompt_eval_duration": 2_000_000_000,
            })),
        ]
        session_class.return_value.__enter__.return_value.post.side_effect = responses * 2
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "benchmark.json"
            path.write_text("{}")
            args = ["--model", "model-a", "--benchmark", str(path), "--runs", "1"]
            for options in (["--verbose"], []):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(performance.main(args + options), 0)
                self.assertIn("[1/1] model-a", output.getvalue())
                self.assertIn("Messung 1/1", output.getvalue())
                self.assertEqual("API request" in output.getvalue(), bool(options))
                self.assertEqual("Metrics" in output.getvalue(), bool(options))


class PreflightDiagnosticsTests(unittest.TestCase):
    def measure_once(self):
        return performance.measure_performance(
            "http://localhost:11434", "test-model", runs=1, prompt_records=1,
            num_ctx=8_192, num_predict=100,
        )

    def test_openai_preflight_precedes_native_warmup_and_measurement(self):
        session = Mock()
        session.post.side_effect = [
            make_response('{"choices": [{"message": {"content": "ready"}}]}'),
            make_response('{"done": true}'),
            make_response(json.dumps({
                "eval_count": 100, "eval_duration": 1_000_000_000,
                "prompt_eval_count": 5_000, "prompt_eval_duration": 2_000_000_000,
            })),
        ]
        with patch("performance.requests.Session") as session_class, redirect_stdout(io.StringIO()):
            session_class.return_value.__enter__.return_value = session
            rates = self.measure_once()

        self.assertEqual(rates, (100, 2_500))
        self.assertEqual(
            [call.args[0] for call in session.post.call_args_list],
            [
                "http://localhost:11434/v1/chat/completions",
                "http://localhost:11434/api/chat",
                "http://localhost:11434/api/chat",
            ],
        )

    @patch("performance.requests.Session")
    @patch("performance._post_chat")
    @patch("performance._post_openai_chat")
    def test_both_warmup_errors_are_preserved(self, post_openai, post_chat, _session):
        post_openai.side_effect = performance.PerformanceBenchmarkError("OpenAI HTTP 500: EOF")
        post_chat.side_effect = performance.PerformanceBenchmarkError("native HTTP 500: runner stopped")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(
            performance.PerformanceBenchmarkError
        ) as raised:
            self.measure_once()

        for detail in ("OpenAI HTTP 500: EOF", "native HTTP 500: runner stopped"):
            self.assertIn(detail, str(raised.exception))
        self.assertIn("API-Test ... Warnung: OpenAI HTTP 500: EOF", output.getvalue())

    @patch("performance.requests.Session")
    @patch("performance._post_chat")
    @patch("performance._post_openai_chat")
    def test_native_failure_reports_that_openai_succeeded(self, _openai, post_chat, _session):
        post_chat.side_effect = performance.PerformanceBenchmarkError("native EOF")
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(
            performance.PerformanceBenchmarkError,
            "OpenAI-compatible preflight succeeded; native Ollama warm-up failed: native EOF",
        ):
            self.measure_once()

    @patch("performance.requests.Session")
    @patch("performance._post_chat")
    @patch("performance._post_openai_chat")
    def test_openai_failure_still_allows_native_measurement(self, post_openai, post_chat, _session):
        post_openai.side_effect = performance.PerformanceBenchmarkError("OpenAI HTTP 404")
        post_chat.side_effect = [
            {},
            {
                "eval_count": 100, "eval_duration": 1_000_000_000,
                "prompt_eval_count": 5_000, "prompt_eval_duration": 2_000_000_000,
            },
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            rates = self.measure_once()

        self.assertEqual(rates, (100, 2_500))
        self.assertIn("OpenAI HTTP 404", output.getvalue())
        self.assertIn("Weiter mit der nativen Ollama-API", output.getvalue())


class MetalBatchWorkaroundTests(unittest.TestCase):
    kernel_error = (
        "ggml_metal_library_compile_pipeline: kernel not found in any metal library: "
        "base = 'kernel_mul_mm_id_map0_ne20_9', "
        "name = 'kernel_mul_mm_id_map0_ne20_9_ne02=240'\n"
    )

    def measure(self, **kwargs):
        return performance.measure_performance(
            "http://localhost:11434", "test-model", runs=2, prompt_records=1,
            num_ctx=8_192, num_predict=100, **kwargs,
        )

    def test_only_fresh_matching_server_log_error_classifies_eof(self):
        for fresh, matching in ((True, True), (False, True), (True, False)):
            with self.subTest(fresh=fresh, matching=matching), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "server.log"
                path.write_text("old log\n" + (self.kernel_error if not fresh else ""))
                session = Mock()

                def respond(*_args, **_kwargs):
                    if fresh:
                        with path.open("a") as log:
                            line = self.kernel_error if matching else "runner stopped\n"
                            log.write(line)
                    return make_response('{"error":"unexpected EOF"}', status=500)

                session.post.side_effect = respond
                with patch("performance.OLLAMA_SERVER_LOG", path), redirect_stdout(io.StringIO()):
                    with self.assertRaises(performance.PerformanceBenchmarkError) as raised:
                        performance._post_chat(
                            session, "http://localhost:11434", "test-model", "prompt",
                            num_ctx=16_384, num_predict=512, seed=42,
                        )

                self.assertEqual(
                    isinstance(raised.exception, performance.MissingMetalKernelError),
                    fresh and matching,
                )

    def test_missing_or_rotated_log_does_not_classify_old_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "server.log"
            with patch("performance.OLLAMA_SERVER_LOG", path):
                self.assertIsNone(performance._ollama_log_position())
                self.assertIsNone(performance._missing_metal_kernel_since(None))
                path.write_text("old log\n")
                position = performance._ollama_log_position()
                path.rename(path.with_suffix(".old"))
                path.write_text(self.kernel_error)
                self.assertIsNone(performance._missing_metal_kernel_since(position))

    @patch("performance.requests.Session")
    @patch("performance._post_openai_chat")
    @patch("performance._post_chat")
    def test_retry_restarts_all_runs_with_new_prompts_and_discards_old_rates(
        self, post_chat, post_openai, _session
    ):
        def measurement(output_rate):
            return {
                "eval_count": output_rate, "eval_duration": 1_000_000_000,
                "prompt_eval_count": 5_000, "prompt_eval_duration": 2_000_000_000,
            }

        post_chat.side_effect = [
            {}, measurement(900), performance.MissingMetalKernelError("missing kernel"),
            {}, measurement(100), measurement(100),
        ]
        output = io.StringIO()
        with redirect_stdout(output), patch(
            "performance.build_long_prompt", wraps=performance.build_long_prompt
        ) as build_prompt:
            result = self.measure()

        self.assertEqual(result, (100, 2_500))
        post_openai.assert_called_once()
        self.assertEqual(
            [call.kwargs["num_batch"] for call in post_chat.call_args_list],
            [None, None, None, 16, 16, 16],
        )
        self.assertEqual([call.args[0] for call in build_prompt.call_args_list], [1, 2, 3, 4])
        self.assertIn("Messungen aus Versuch 1 verworfen", output.getvalue())
        self.assertIn("kleinere Batchgröße beeinflusst den Prompt-Durchsatz", output.getvalue())
        self.assertIn("Versuch 2 · Warm-up (num_batch=16)", output.getvalue())
        self.assertEqual(output.getvalue().count("Messung 1/2"), 2)

    @patch("performance.requests.Session")
    @patch("performance._post_openai_chat")
    @patch("performance._post_chat")
    def test_unconfirmed_eof_does_not_trigger_batch_retry(self, post_chat, _openai, _session):
        post_chat.side_effect = [{}, performance.PerformanceBenchmarkError("unexpected EOF")]
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(
            performance.PerformanceBenchmarkError, "unexpected EOF"
        ):
            self.measure()
        self.assertEqual(post_chat.call_count, 2)

    @patch("performance.requests.Session")
    @patch("performance._post_openai_chat")
    @patch("performance._post_chat")
    def test_safe_batch_failure_is_not_retried(self, post_chat, _openai, _session):
        post_chat.side_effect = performance.MissingMetalKernelError("missing kernel")
        with redirect_stdout(io.StringIO()), self.assertRaises(performance.PerformanceBenchmarkError):
            self.measure(num_batch=16)
        self.assertEqual(post_chat.call_count, 1)

    @patch("performance.requests.Session")
    @patch("performance._post_openai_chat")
    @patch("performance._post_chat")
    def test_failed_retry_preserves_original_and_retry_errors(self, post_chat, _openai, _session):
        post_chat.side_effect = [
            performance.MissingMetalKernelError("missing kernel"),
            performance.PerformanceBenchmarkError("retry connection failed"),
        ]
        with redirect_stdout(io.StringIO()), self.assertRaises(
            performance.PerformanceBenchmarkError
        ) as raised:
            self.measure()
        self.assertIn("missing kernel", str(raised.exception))
        self.assertIn("retry connection failed", str(raised.exception))
        self.assertEqual(post_chat.call_count, 2)

    @patch("performance.list_ollama_models")
    @patch("performance.require_m1_mac_studio", return_value=("Mac13,2", "Apple M1 Ultra"))
    def test_invalid_batch_size_fails_before_server_requests(self, _hardware, list_models):
        self.assertEqual(performance.main(["--all", "--num-batch", "0"]), 1)
        list_models.assert_not_called()


if __name__ == "__main__":
    unittest.main()
