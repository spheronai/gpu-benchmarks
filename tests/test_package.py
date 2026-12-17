import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import benchmark
from scripts import charts


class Server(BaseHTTPRequestHandler):
    requests = []
    metrics_headers = []
    lock = threading.Lock()
    state = {
        'requests': 0,
        'prompt_tokens': 0,
        'completion_tokens': 0,
        'prefix_queries': 0,
        'prefix_hits': 0,
        'prompt_cached': 0,
        'preemptions': 0,
        'ttft_sum': 0.0,
        'ttft_count': 0,
        'kv_usage': 0.92,
        'running': 0,
        'delay_s': 0.0,
    }

    @classmethod
    def reset_metrics(cls):
        with cls.lock:
            cls.metrics_headers.clear()
            cls.state.update({
                'requests': 0,
                'prompt_tokens': 0,
                'completion_tokens': 0,
                'prefix_queries': 0,
                'prefix_hits': 0,
                'prompt_cached': 0,
                'preemptions': 0,
                'ttft_sum': 0.0,
                'ttft_count': 0,
                'kv_usage': 0.92,
                'running': 0,
                'delay_s': 0.0,
            })

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/metrics-redirect':
            self.send_response(302)
            self.send_header('Location', '/metrics')
            self.end_headers()
            return
        if self.path != '/metrics':
            self.send_response(404)
            self.end_headers()
            return
        with self.lock:
            self.metrics_headers.append(self.headers.get('Authorization'))
            s = dict(self.state)
        body = (
            '# HELP vllm:request_success_total Count of successfully processed requests.\n'
            f'vllm:request_success_total{{model_name="test",finished_reason="stop"}} {s["requests"]}\n'
            f'vllm:prompt_tokens_total{{model_name="test"}} {s["prompt_tokens"]}\n'
            f'vllm:generation_tokens_total{{model_name="test"}} {s["completion_tokens"]}\n'
            f'vllm:prefix_cache_queries_total{{model_name="test"}} {s["prefix_queries"]}\n'
            f'vllm:prefix_cache_hits_total{{model_name="test"}} {s["prefix_hits"]}\n'
            f'vllm:prompt_tokens_cached_total{{model_name="test"}} {s["prompt_cached"]}\n'
            f'vllm:num_preemptions_total{{model_name="test"}} {s["preemptions"]}\n'
            f'vllm:time_to_first_token_seconds_sum{{model_name="test"}} {s["ttft_sum"]}\n'
            f'vllm:time_to_first_token_seconds_count{{model_name="test"}} {s["ttft_count"]}\n'
            f'vllm:kv_cache_usage_perc{{model_name="test"}} {s["kv_usage"]}\n'
            f'vllm:num_requests_running{{model_name="test"}} {s["running"]}\n'
        ).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; version=0.0.4')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        with self.lock:
            self.requests.append((body, self.headers.get('Authorization')))
            delay_s = self.state['delay_s']
            self.state['running'] += 1
        try:
            if delay_s > 0:
                time.sleep(delay_s)
            if body['model'] == 'http-error':
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'private-error-content')
                return
            if body['model'] == 'redirect':
                self.send_response(307)
                self.send_header('Location', '/destination')
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            if body['model'] == 'malformed':
                self.wfile.write(b'data: not-json\n\n')
                return
            frames = [{'choices': [{'delta': {'role': 'assistant'}}]}, {'choices': [{'delta': {'reasoning_content': 'thinking'}}]}, {'choices': [{'delta': {'content': 'answer'}, 'finish_reason': 'stop'}]}]
            if body['model'] != 'no-usage':
                frames.append({'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})
            for frame in frames:
                self.wfile.write(('data: ' + json.dumps(frame) + '\n\n').encode())
            if body['model'] != 'truncated':
                self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
            if body['model'] == 'test':
                with self.lock:
                    self.state['requests'] += 1
                    self.state['prompt_tokens'] += 10
                    self.state['completion_tokens'] += 4
                    self.state['prefix_queries'] += 10
                    self.state['prefix_hits'] += 9
                    self.state['prompt_cached'] += 9
                    self.state['preemptions'] += 1
                    self.state['ttft_sum'] += 0.1
                    self.state['ttft_count'] += 1
        finally:
            with self.lock:
                self.state['running'] = max(0, self.state['running'] - 1)


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Server)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}/v1/chat/completions'
        cls.metrics_url = f'http://127.0.0.1:{cls.server.server_port}/metrics'
        cls.metrics_redirect_url = f'http://127.0.0.1:{cls.server.server_port}/metrics-redirect'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def sample(self, model):
        return benchmark.one_request(self.url, model, 'offline-test-key', 20, 8, 3)

    def test_usage_and_reasoning(self):
        sample = self.sample('test')
        self.assertTrue(sample['ok'])
        self.assertEqual(sample['completion_tokens'], 4)
        self.assertEqual(sample['prompt_tokens'], 10)
        self.assertEqual(sample['content_chunks'], 2)
        self.assertIsNotNone(sample['ttft_ms'])
        self.assertIsNotNone(sample['tpot_estimate_ms'])

    def test_no_usage_is_null_not_chunks(self):
        sample = self.sample('no-usage')
        self.assertTrue(sample['ok'])
        self.assertIsNone(sample['completion_tokens'])
        self.assertIsNone(sample['tpot_estimate_ms'])

    def test_errors_are_redacted(self):
        for model in ['http-error', 'malformed', 'truncated', 'redirect']:
            sample = self.sample(model)
            self.assertFalse(sample['ok'])
            self.assertNotIn('private-error-content', json.dumps(sample))
            self.assertNotIn('offline-test-key', json.dumps(sample))
            self.assertIsNotNone(sample['error'])

    def test_level_warmup_and_unique_prompts(self):
        args = SimpleNamespace(url=self.url, model='test', input_words=20, max_tokens=8, timeout=3, requests=6, warmup_requests=2)
        with Server.lock:
            Server.requests.clear()
        result = benchmark.run_level(args, 2, 'offline-test-key')
        self.assertEqual(result['successful_requests'], 6)
        self.assertEqual(result['completion_tokens'], 24)
        self.assertEqual(result['prompt_tokens'], 60)
        self.assertEqual(result['errors'], 0)
        with Server.lock:
            calls = list(Server.requests)
        self.assertEqual(len(calls), 8)
        self.assertEqual(len(set(b['messages'][0]['content'] for b, _ in calls)), 8)
        self.assertTrue(all(auth == 'Bearer offline-test-key' for _, auth in calls))
        self.assertGreater(result['output_tok_s'], 0)

    def test_missing_aggregate_usage(self):
        args = SimpleNamespace(url=self.url, model='no-usage', input_words=20, max_tokens=8, timeout=3, requests=2, warmup_requests=0)
        result = benchmark.run_level(args, 1, 'offline-test-key')
        self.assertIsNone(result['output_tok_s'])
        self.assertIsNone(result['total_tok_s'])
        self.assertEqual(result['usage_completion_requests'], 0)

    def test_sse_comments_multiline(self):
        data = io.BytesIO(b': heartbeat\r\n\r\ndata: {"choices":\r\ndata: []}\r\n\r\ndata: [DONE]\n\n')
        frames = list(benchmark.events(data))
        self.assertEqual(json.loads(frames[0]), {'choices': []})
        self.assertEqual(frames[1], '[DONE]')

    def test_token_validation(self):
        for value in [None, True, -1, 2.5, '4']:
            self.assertIsNone(benchmark.token_count({'completion_tokens': value}, 'completion_tokens'))
        self.assertEqual(benchmark.token_count({'completion_tokens': 0}, 'completion_tokens'), 0)

    def test_prompt_modes_and_ignore_eos(self):
        with Server.lock:
            Server.requests.clear()
        rep_args = SimpleNamespace(url=self.url, model='test', input_words=30, max_tokens=8, timeout=3, requests=4, warmup_requests=1, prompt_mode='repeated', seed=11, ignore_eos=True)
        benchmark.run_level(rep_args, 2, 'offline-test-key')
        with Server.lock:
            rep_calls = list(Server.requests)
        self.assertEqual(len(rep_calls), 5)
        self.assertEqual(len(set(b['messages'][0]['content'] for b, _ in rep_calls)), 1)
        self.assertTrue(all(b.get('ignore_eos') is True for b, _ in rep_calls))

        with Server.lock:
            Server.requests.clear()
        sp_args = SimpleNamespace(url=self.url, model='test', input_words=40, max_tokens=8, timeout=3, requests=4, warmup_requests=0, prompt_mode='shared-prefix', shared_prefix_words=25, seed=7, ignore_eos=False)
        benchmark.run_level(sp_args, 2, 'offline-test-key')
        with Server.lock:
            sp_calls = list(Server.requests)
        contents = [b['messages'][0]['content'] for b, _ in sp_calls]
        self.assertEqual(len(set(contents)), 4)
        heads = {c.split('\nRequest ')[0] for c in contents}
        self.assertEqual(len(heads), 1)
        self.assertTrue(all('ignore_eos' not in b for b, _ in sp_calls))

    def test_metrics_reconciliation_kv_poll_and_cost(self):
        Server.reset_metrics()
        with Server.lock:
            Server.requests.clear()
            Server.state['delay_s'] = 0.04
        args = SimpleNamespace(
            url=self.url, model='test', input_words=20, max_tokens=8, timeout=3,
            requests=4, warmup_requests=1, metrics_url=self.metrics_url,
            metrics_poll_interval=0.01, gpu_hourly_rate=3.6,
        )
        result = benchmark.run_level(args, 2, 'offline-test-key')
        Server.reset_metrics()
        sm = result['server_metrics']
        self.assertIsNotNone(sm)
        self.assertEqual(sm['engine'], 'vLLM')
        self.assertFalse(sm['snapshot_error'])
        self.assertFalse(sm['counter_reset'])
        self.assertEqual(sm['server_requests'], 4)
        self.assertEqual(sm['server_prompt_tokens'], 40)
        self.assertEqual(sm['server_completion_tokens'], 16)
        self.assertEqual(sm['reconcile_gap_requests'], 0)
        self.assertEqual(sm['reconcile_gap_prompt_tokens'], 0)
        self.assertEqual(sm['reconcile_gap_completion_tokens'], 0)
        self.assertTrue(sm['reconciled_exact'])
        self.assertAlmostEqual(sm['prefix_cache_hit_pct'], 90.0)
        self.assertEqual(sm['prompt_tokens_cached'], 36)
        self.assertEqual(sm['preemptions'], 4)
        self.assertAlmostEqual(sm['server_ttft_mean_ms'], 100.0)
        self.assertGreater(sm['kv_cache_samples'], 0)
        self.assertAlmostEqual(sm['kv_cache_peak_pct'], 92.0)
        self.assertAlmostEqual(sm['kv_cache_pct_at_or_above_90'], 100.0)
        with Server.lock:
            self.assertTrue(all(h is None for h in Server.metrics_headers))
        cost = result['cost']
        self.assertIsNotNone(cost)
        self.assertAlmostEqual(cost['gpu_hourly_rate_usd'], 3.6)
        self.assertAlmostEqual(cost['window_cost_usd'], 3.6 * result['wall_s'] / 3600.0)
        self.assertAlmostEqual(cost['usd_per_request'], cost['window_cost_usd'] / 4)
        self.assertAlmostEqual(cost['usd_per_1m_output_tokens'], cost['window_cost_usd'] / 16 * 1_000_000.0)

    def test_metrics_redirect_refused_and_redacted(self):
        args = SimpleNamespace(
            url=self.url, model='test', input_words=20, max_tokens=8, timeout=3,
            requests=2, warmup_requests=0, metrics_url=self.metrics_redirect_url,
            metrics_poll_interval=0,
        )
        result = benchmark.run_level(args, 1, 'offline-test-key')
        sm = result['server_metrics']
        self.assertTrue(sm['snapshot_error'])
        self.assertIsNone(sm['engine'])
        self.assertIsNone(sm['reconciled_exact'])
        self.assertNotIn('metrics-redirect', json.dumps(result))

    def test_cli_end_to_end_redacts_urls_and_keys(self):
        Server.reset_metrics()
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / 'run.json'
            old_argv = sys.argv
            old_key = os.environ.get('OPENAI_API_KEY')
            try:
                os.environ['OPENAI_API_KEY'] = 'offline-test-key'
                sys.argv = [
                    'benchmark.py', '--url', self.url, '--model', 'test',
                    '--concurrency', '2', '--requests', '2', '--warmup-requests', '1',
                    '--input-words', '30', '--max-tokens', '8',
                    '--prompt-mode', 'shared-prefix', '--shared-prefix-words', '20',
                    '--ignore-eos', '--metrics-url', self.metrics_url,
                    '--metrics-poll-interval', '0', '--gpu-hourly-rate', '2.0',
                    '--output', str(out_path),
                ]
                buf = io.StringIO()
                old_stdout = sys.stdout
                try:
                    sys.stdout = buf
                    code = benchmark.main()
                finally:
                    sys.stdout = old_stdout
                self.assertEqual(code, 0)
            finally:
                sys.argv = old_argv
                if old_key is None:
                    os.environ.pop('OPENAI_API_KEY', None)
                else:
                    os.environ['OPENAI_API_KEY'] = old_key
            raw = out_path.read_text(encoding='utf-8')
            self.assertNotIn(self.url, raw)
            self.assertNotIn(self.metrics_url, raw)
            self.assertNotIn('offline-test-key', raw)
            report = json.loads(raw)
            self.assertEqual(report['schema'], 'spheron-sse-run-v1')
            self.assertEqual(report['prompt_mode'], 'shared-prefix')
            self.assertEqual(report['shared_prefix_words'], 20)
            self.assertTrue(report['ignore_eos'])
            self.assertFalse(report['endpoint_recorded'])
            self.assertFalse(report['metrics_endpoint_recorded'])
            self.assertEqual(report['gpu_hourly_rate_usd'], 2.0)
            self.assertTrue(report['levels'][0]['server_metrics']['reconciled_exact'])


class MetricsAndCostTests(unittest.TestCase):
    def test_sglang_reconciliation_and_kv_usage(self):
        before = benchmark.parse_prometheus(
            'sglang:num_requests_total{model_name="m"} 5\n'
            'sglang:prompt_tokens_total{model_name="m"} 50\n'
            'sglang:generation_tokens_total{model_name="m"} 20\n'
        )
        after = benchmark.parse_prometheus(
            'sglang:num_requests_total{model_name="m"} 9\n'
            'sglang:prompt_tokens_total{model_name="m"} 90\n'
            'sglang:generation_tokens_total{model_name="m"} 36\n'
        )
        poll_idle = benchmark.parse_prometheus(
            'sglang:token_usage{model_name="m"} 0.10\n'
            'sglang:num_running_reqs{model_name="m"} 0\n'
        )
        poll_active = benchmark.parse_prometheus(
            'sglang:token_usage{model_name="m"} 0.75\n'
            'sglang:num_running_reqs{model_name="m"} 4\n'
        )
        sm = benchmark.summarize_metrics(before, after, [poll_idle, poll_active], 0, False, 4, 40, 16, 'm')
        self.assertEqual(sm['engine'], 'SGLang')
        self.assertTrue(sm['reconciled_exact'])
        self.assertEqual(sm['kv_cache_samples'], 1)
        self.assertAlmostEqual(sm['kv_cache_peak_pct'], 75.0)
        self.assertIsNone(sm['prefix_cache_hit_pct'])

    def test_counter_reset_and_missing_stay_null(self):
        before = benchmark.parse_prometheus(
            'vllm:request_success_total{model_name="m"} 10\n'
            'vllm:prompt_tokens_total{model_name="m"} 100\n'
            'vllm:generation_tokens_total{model_name="m"} 40\n'
        )
        after = benchmark.parse_prometheus(
            'vllm:request_success_total{model_name="m"} 2\n'
            'vllm:prompt_tokens_total{model_name="m"} 20\n'
            'vllm:generation_tokens_total{model_name="m"} 8\n'
        )
        sm = benchmark.summarize_metrics(before, after, [], 0, False, 2, 20, 8, 'm')
        self.assertTrue(sm['counter_reset'])
        self.assertFalse(sm['reconciled_exact'])
        self.assertIsNone(sm['server_requests'])
        self.assertIsNone(sm['preemptions'])

    def test_url_validation_rules(self):
        benchmark.validate_endpoint_url('http://127.0.0.1:8000/metrics', 'metrics URL')
        benchmark.validate_endpoint_url('https://example.com/metrics', 'metrics URL')
        for bad in ['http://example.com/metrics', 'https://user:pw@example.com/metrics', 'https://example.com/metrics?a=1', 'ftp://127.0.0.1/metrics']:
            with self.assertRaises(ValueError):
                benchmark.validate_endpoint_url(bad, 'metrics URL')

    def test_cost_missing_tokens(self):
        c = benchmark.compute_cost(2.0, 1800.0, 10, None)
        self.assertAlmostEqual(c['window_cost_usd'], 1.0)
        self.assertAlmostEqual(c['usd_per_request'], 0.1)
        self.assertIsNone(c['usd_per_1m_output_tokens'])


class ChartTests(unittest.TestCase):
    GROUP = {'model': 'm', 'config': None, 'engine': 'vLLM', 'engine_version': '0.0.1', 'gpu': 'GPU X', 'gpu_count': '1', 'area': 'single-node-sweeps', 'workload': 'w', 'precision': None, 'input_tokens': None, 'output_tokens': None, 'date': '2026-11-01'}

    def test_chart_eligibility(self):
        self.assertTrue(charts.eligible({'concurrency': '4', 'output_tok_s': '99'}))
        for value in [None, 'nan', 'inf', '0', '-1', '1.5']:
            self.assertFalse(charts.eligible({'concurrency': value, 'output_tok_s': '9'}))
        self.assertFalse(charts.eligible({'concurrency': '4', 'output_tok_s': None}))

    def test_svg_is_self_contained(self):
        import xml.etree.ElementTree as ET
        out = charts.svg(self.GROUP, [{'row_id': 1, 'concurrency': '1', 'output_tok_s': '10'}, {'row_id': 2, 'concurrency': '8', 'output_tok_s': '70'}])
        root = ET.fromstring(out)
        self.assertTrue(root.tag.endswith('svg'))
        self.assertNotIn('<script', out)
        self.assertIn('row 2: concurrency 8', out)

    def test_heading(self):
        self.assertEqual(charts.heading(self.GROUP), '**m** on **1x GPU X**, vLLM (0.0.1), 2026-11-01')


if __name__ == '__main__':
    unittest.main()
