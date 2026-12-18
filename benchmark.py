"""Dependency-free closed-loop OpenAI-compatible SSE benchmark (Python 3.9+).

Optional server-side Prometheus /metrics verification (prefix cache hit rate,
preemptions, KV cache utilization and client-vs-server token reconciliation),
shared-prefix/repeated prompt modes and at-load GPU cost reporting incorporate
methodology contributed by qaisermehdi3-coder (qvunex) in issue #5.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


FILLER = 'computing history GPUs transformers memory scheduling inference latency throughput science systems'.split()
PROMPT_POLICIES = {
    'unique': 'unique UUID prefix plus random synthetic words; not tokenizer-sized',
    'shared-prefix': 'fixed shared prefix plus unique UUID and random synthetic tail; not tokenizer-sized',
    'repeated': 'single fixed synthetic prompt repeated for every request; not tokenizer-sized',
}
PROM_LINE_RE = re.compile(r'^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})?\s+(\S+)')
PROM_MODEL_RE = re.compile(r'model_name="((?:[^"\\]|\\.)*)"')
ENGINE_METRICS = {
    'vLLM': {
        'requests': 'vllm:request_success_total',
        'prompt_tokens': 'vllm:prompt_tokens_total',
        'completion_tokens': 'vllm:generation_tokens_total',
        'kv_usage': 'vllm:kv_cache_usage_perc',
        'running': 'vllm:num_requests_running',
    },
    'SGLang': {
        'requests': 'sglang:num_requests_total',
        'prompt_tokens': 'sglang:prompt_tokens_total',
        'completion_tokens': 'sglang:generation_tokens_total',
        'kv_usage': 'sglang:token_usage',
        'running': 'sglang:num_running_reqs',
    },
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def events(response):
    """Decode SSE data frames, including multi-line data and comments."""
    data = []
    for raw in response:
        line = raw.decode('utf-8').rstrip('\r\n')
        if not line:
            if data:
                yield '\n'.join(data)
                data = []
        elif line.startswith('data:'):
            data.append(line[5:].lstrip(' '))
    if data:
        yield '\n'.join(data)


def prompt(words):
    rng = random.Random()
    text = ' '.join(rng.choice(FILLER) for _ in range(words))
    return f'Request {uuid.uuid4()}.\n{text}\nWrite a detailed explanation of transformer inference.'


def make_prompt_fn(mode, input_words, shared_prefix_words=None, seed=7):
    if mode == 'unique':
        return lambda: prompt(input_words)
    if mode == 'repeated':
        rng = random.Random(seed)
        text = ' '.join(rng.choice(FILLER) for _ in range(input_words))
        fixed = f'Request fixed-{seed}.\n{text}\nWrite a detailed explanation of transformer inference.'
        return lambda: fixed
    if mode == 'shared-prefix':
        prefix_words = shared_prefix_words if shared_prefix_words is not None else max(1, input_words - 25)
        tail_words = max(0, input_words - prefix_words)
        rng = random.Random(seed)
        head = 'Reference notes for every answer:\n' + ' '.join(rng.choice(FILLER) for _ in range(prefix_words))

        def shared():
            tail_rng = random.Random()
            tail = ' '.join(tail_rng.choice(FILLER) for _ in range(tail_words))
            return f'{head}\nRequest {uuid.uuid4()}.\n{tail}\nWrite a detailed explanation of transformer inference.'

        return shared
    raise ValueError(f'Unknown prompt mode: {mode}')


def token_count(usage, key):
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if type(value) is int and value >= 0 else None


def validate_endpoint_url(raw_url, label):
    url = urllib.parse.urlsplit(raw_url)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError(f'Use an HTTP(S) {label} without credentials, query or fragment')
    if url.scheme == 'http' and url.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError(f'Use HTTPS for non-loopback {label}s')
    return url


def fetch_metrics(url, timeout):
    request = urllib.request.Request(url, headers={'Accept': 'text/plain'})
    opener = urllib.request.build_opener(NoRedirect)
    with opener.open(request, timeout=timeout) as response:
        return response.read().decode('utf-8', errors='replace')


def parse_prometheus(text):
    """Parse Prometheus text format into {(metric_name, model_name): [values]}."""
    values = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        match = PROM_LINE_RE.match(line)
        if not match:
            continue
        name, labels, raw_val = match.groups()
        try:
            val = float(raw_val)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        model_match = PROM_MODEL_RE.search(labels or '')
        model_name = model_match.group(1) if model_match else None
        values.setdefault((name, model_name), []).append(val)
    return values


def detect_engine(*snaps):
    found = [
        name for name, spec in ENGINE_METRICS.items()
        if any(key[0] == spec['requests'] for snap in snaps if snap for key in snap)
    ]
    return found[0] if len(found) == 1 else None


def select_models(before, after, req_metric, model, metrics_model=None):
    labels = sorted({m for name, m in (after or {}) if name == req_metric and m is not None})
    if metrics_model is not None:
        return [metrics_model] if metrics_model in labels else []
    if model in labels:
        return [model]
    if len(labels) == 1:
        return labels
    if not labels and any(name == req_metric for name, _ in (after or {})):
        return [None]
    return []


def metric_delta(before, after, metric_name, models):
    if not before or not after or not models:
        return None
    before_vals = [sum(before[(metric_name, m)]) for m in models if (metric_name, m) in before]
    after_vals = [sum(after[(metric_name, m)]) for m in models if (metric_name, m) in after]
    if len(before_vals) != len(models) or len(after_vals) != len(models):
        return None
    delta = sum(after_vals) - sum(before_vals)
    if delta < 0:
        return 'reset'
    return delta


def gauge_mean(snap, metric_name, models):
    if not snap or not models:
        return None
    vals = []
    for m in models:
        vals.extend(snap.get((metric_name, m), ()))
    if not vals:
        return None
    return sum(vals) / len(vals)


def gauge_sum(snap, metric_name, models):
    if not snap or not models:
        return None
    vals = []
    for m in models:
        vals.extend(snap.get((metric_name, m), ()))
    if not vals:
        return None
    return sum(vals)


class MetricsPoller:
    """Poll /metrics at a fixed interval while requests are in flight."""

    def __init__(self, url, interval_s, timeout):
        self.url = url
        self.interval_s = interval_s
        self.timeout = min(timeout, 5.0)
        self.snapshots = []
        self.errors = 0
        self._stop = threading.Event()
        self._thread = None

    def _run(self):
        while not self._stop.is_set():
            try:
                self.snapshots.append(parse_prometheus(fetch_metrics(self.url, self.timeout)))
            except Exception:
                self.errors += 1
            if self._stop.wait(self.interval_s):
                break

    def start(self):
        if self.interval_s > 0:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout + 1.0)


def summarize_metrics(before, after, poll_snapshots, poll_errors, snapshot_error,
                      client_ok, client_prompt_tokens, client_completion_tokens,
                      model, metrics_model=None):
    result = {
        'engine': None,
        'snapshot_error': snapshot_error,
        'poll_errors': poll_errors,
        'counter_reset': False,
        'server_requests': None,
        'server_prompt_tokens': None,
        'server_completion_tokens': None,
        'reconcile_gap_requests': None,
        'reconcile_gap_prompt_tokens': None,
        'reconcile_gap_completion_tokens': None,
        'reconciled_exact': None,
        'prefix_cache_queries': None,
        'prefix_cache_hits': None,
        'prefix_cache_hit_pct': None,
        'prompt_tokens_cached': None,
        'preemptions': None,
        'server_ttft_mean_ms': None,
        'kv_cache_samples': 0,
        'kv_cache_peak_pct': None,
        'kv_cache_p95_pct': None,
        'kv_cache_p50_pct': None,
        'kv_cache_mean_pct': None,
        'kv_cache_pct_at_or_above_90': None,
    }
    if snapshot_error or not before or not after:
        return result
    engine = detect_engine(before, after)
    result['engine'] = engine
    if engine is None:
        return result
    spec = ENGINE_METRICS[engine]
    models = select_models(before, after, spec['requests'], model, metrics_model)
    if not models:
        return result

    def read_int(metric_name):
        delta = metric_delta(before, after, metric_name, models)
        if delta == 'reset':
            result['counter_reset'] = True
            return None
        return int(round(delta)) if delta is not None else None

    def read_float(metric_name):
        delta = metric_delta(before, after, metric_name, models)
        if delta == 'reset':
            result['counter_reset'] = True
            return None
        return delta

    srv_req = read_int(spec['requests'])
    srv_in = read_int(spec['prompt_tokens'])
    srv_out = read_int(spec['completion_tokens'])
    result['server_requests'] = srv_req
    result['server_prompt_tokens'] = srv_in
    result['server_completion_tokens'] = srv_out

    if srv_req is not None:
        result['reconcile_gap_requests'] = srv_req - client_ok
    if srv_in is not None and client_prompt_tokens is not None:
        result['reconcile_gap_prompt_tokens'] = srv_in - client_prompt_tokens
    if srv_out is not None and client_completion_tokens is not None:
        result['reconcile_gap_completion_tokens'] = srv_out - client_completion_tokens

    if engine == 'vLLM':
        queries = read_int('vllm:prefix_cache_queries_total')
        hits = read_int('vllm:prefix_cache_hits_total')
        result['prefix_cache_queries'] = queries
        result['prefix_cache_hits'] = hits
        if queries is not None and hits is not None and queries > 0:
            result['prefix_cache_hit_pct'] = 100.0 * hits / queries
        result['prompt_tokens_cached'] = read_int('vllm:prompt_tokens_cached_total')
        result['preemptions'] = read_int('vllm:num_preemptions_total')
        ttft_sum = read_float('vllm:time_to_first_token_seconds_sum')
        ttft_cnt = read_float('vllm:time_to_first_token_seconds_count')
        if ttft_sum is not None and ttft_cnt is not None and ttft_cnt > 0:
            result['server_ttft_mean_ms'] = (ttft_sum / ttft_cnt) * 1000.0

    gaps = (
        result['reconcile_gap_requests'],
        result['reconcile_gap_prompt_tokens'],
        result['reconcile_gap_completion_tokens'],
    )
    if result['counter_reset']:
        result['reconciled_exact'] = False
    elif all(g is not None for g in gaps):
        result['reconciled_exact'] = all(g == 0 for g in gaps)

    active_kv = []
    for snap in poll_snapshots:
        running = gauge_sum(snap, spec['running'], models)
        usage = gauge_mean(snap, spec['kv_usage'], models)
        if running is not None and running > 0 and usage is not None:
            active_kv.append(usage * 100.0)
    result['kv_cache_samples'] = len(active_kv)
    if active_kv:
        result['kv_cache_peak_pct'] = max(active_kv)
        result['kv_cache_p95_pct'] = percentile(active_kv, 0.95)
        result['kv_cache_p50_pct'] = percentile(active_kv, 0.5)
        result['kv_cache_mean_pct'] = sum(active_kv) / len(active_kv)
        result['kv_cache_pct_at_or_above_90'] = 100.0 * sum(1 for x in active_kv if x >= 90.0) / len(active_kv)
    return result


def compute_cost(gpu_hourly_rate, wall_s, successful_requests, completion_tokens):
    if gpu_hourly_rate is None:
        return None
    window_cost = gpu_hourly_rate * wall_s / 3600.0
    return {
        'gpu_hourly_rate_usd': gpu_hourly_rate,
        'window_cost_usd': window_cost,
        'usd_per_request': window_cost / successful_requests if successful_requests > 0 else None,
        'usd_per_1m_output_tokens': (window_cost / completion_tokens) * 1_000_000.0 if completion_tokens else None,
    }


def one_request(url, model, key, input_words, max_tokens, timeout, *, prompt_fn=None, ignore_eos=False):
    sample = {'ok': False, 'error': None, 'ttft_ms': None, 'elapsed_s': None, 'prompt_tokens': None, 'completion_tokens': None, 'tpot_estimate_ms': None, 'content_chunks': 0}
    start = time.perf_counter()
    try:
        content = prompt_fn() if prompt_fn is not None else prompt(input_words)
        body = {'model': model, 'messages': [{'role': 'user', 'content': content}], 'stream': True, 'stream_options': {'include_usage': True}, 'max_tokens': max_tokens, 'temperature': 0}
        if ignore_eos:
            body['ignore_eos'] = True
        request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key, 'Accept': 'text/event-stream'})
        opener = urllib.request.build_opener(NoRedirect)
        first, done, finished = None, False, False
        with opener.open(request, timeout=timeout) as response:
            if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
                raise ValueError('not_sse')
            for event in events(response):
                if event.strip() == '[DONE]':
                    done = True
                    break
                chunk = json.loads(event)
                if chunk.get('error'):
                    raise ValueError('api_error')
                usage = chunk.get('usage')
                if usage is not None:
                    sample['prompt_tokens'] = token_count(usage, 'prompt_tokens')
                    sample['completion_tokens'] = token_count(usage, 'completion_tokens')
                for choice in chunk.get('choices') or []:
                    delta = choice.get('delta') or {}
                    if any(delta.get(k) for k in ['content', 'reasoning_content', 'reasoning', 'tool_calls']):
                        now = time.perf_counter()
                        if first is None:
                            first = now
                            sample['ttft_ms'] = (now - start) * 1000
                        sample['content_chunks'] += 1
                    if choice.get('finish_reason') is not None:
                        finished = True
        if not done or not finished:
            raise ValueError('incomplete_stream')
        sample['ok'] = True
    except urllib.error.HTTPError as exc:
        sample['error'] = f'http_{exc.code}'
    except Exception as exc:
        # Never persist response bodies, exception messages, URLs, prompts or keys.
        sample['error'] = 'stream_or_transport_' + type(exc).__name__
    sample['elapsed_s'] = time.perf_counter() - start
    tokens = sample['completion_tokens']
    if sample['ok'] and tokens is not None and tokens > 1 and sample['ttft_ms'] is not None:
        sample['tpot_estimate_ms'] = max(0, sample['elapsed_s'] * 1000 - sample['ttft_ms']) / (tokens - 1)
    return sample


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[round((len(values) - 1) * p)]


def run_level(args, concurrency, key):
    prompt_mode = getattr(args, 'prompt_mode', 'unique')
    shared_prefix_words = getattr(args, 'shared_prefix_words', None)
    seed = getattr(args, 'seed', 7)
    ignore_eos = getattr(args, 'ignore_eos', False)
    metrics_url = getattr(args, 'metrics_url', None)
    metrics_poll_interval = getattr(args, 'metrics_poll_interval', 1.0)
    metrics_model = getattr(args, 'metrics_model', None)
    gpu_hourly_rate = getattr(args, 'gpu_hourly_rate', None)

    prompt_fn = make_prompt_fn(prompt_mode, args.input_words, shared_prefix_words, seed)
    request = lambda: one_request(args.url, args.model, key, args.input_words, args.max_tokens, args.timeout, prompt_fn=prompt_fn, ignore_eos=ignore_eos)
    before_snap, after_snap, snapshot_error = None, None, False
    poller = None
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        warmup = list(pool.map(lambda _: request(), range(args.warmup_requests)))
        if metrics_url:
            try:
                before_snap = parse_prometheus(fetch_metrics(metrics_url, min(args.timeout, 10.0)))
            except Exception:
                snapshot_error = True
            poller = MetricsPoller(metrics_url, metrics_poll_interval, args.timeout)
            poller.start()
        start = time.perf_counter()
        try:
            samples = list(pool.map(lambda _: request(), range(args.requests)))
        finally:
            wall = time.perf_counter() - start
            if poller is not None:
                poller.stop()
        if metrics_url:
            try:
                after_snap = parse_prometheus(fetch_metrics(metrics_url, min(args.timeout, 10.0)))
            except Exception:
                snapshot_error = True
    ok = [s for s in samples if s['ok']]
    completion_complete = bool(ok) and all(s['completion_tokens'] is not None for s in ok)
    prompt_complete = bool(ok) and all(s['prompt_tokens'] is not None for s in ok)
    output = sum(s['completion_tokens'] for s in ok) if completion_complete else None
    inputs = sum(s['prompt_tokens'] for s in ok) if prompt_complete else None
    ttft = [s['ttft_ms'] for s in ok if s['ttft_ms'] is not None]
    tpots = [s['tpot_estimate_ms'] for s in ok if s['tpot_estimate_ms'] is not None]
    server_metrics = None
    if metrics_url:
        server_metrics = summarize_metrics(
            before_snap, after_snap, poller.snapshots if poller else [],
            poller.errors if poller else 0, snapshot_error,
            len(ok), inputs, output, args.model, metrics_model,
        )
    cost = compute_cost(gpu_hourly_rate, wall, len(ok), output)
    return {
        'concurrency': concurrency,
        'attempted_requests': len(samples),
        'successful_requests': len(ok),
        'errors': len(samples) - len(ok),
        'warmup_errors': sum(not s['ok'] for s in warmup),
        'wall_s': wall,
        'usage_completion_requests': sum(s['completion_tokens'] is not None for s in ok),
        'usage_prompt_requests': sum(s['prompt_tokens'] is not None for s in ok),
        'completion_tokens': output,
        'prompt_tokens': inputs,
        'output_tok_s': output / wall if output is not None else None,
        'total_tok_s': (output + inputs) / wall if output is not None and inputs is not None else None,
        'req_s': len(ok) / wall,
        'ttft_samples': len(ttft),
        'ttft_p50_ms': percentile(ttft, .5),
        'ttft_p95_ms': percentile(ttft, .95),
        'tpot_estimate_p50_ms': statistics.median(tpots) if tpots else None,
        'server_metrics': server_metrics,
        'cost': cost,
        'samples': samples,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='Full /v1/chat/completions URL of an existing endpoint')
    parser.add_argument('--model', required=True)
    parser.add_argument('--concurrency', default='1,4,8')
    parser.add_argument('--requests', type=int, default=32, help='Measured request count per level')
    parser.add_argument('--warmup-requests', type=int, default=4, help='Excluded requests before EACH level')
    parser.add_argument('--input-words', type=int, default=200)
    parser.add_argument('--max-tokens', type=int, default=256)
    parser.add_argument('--prompt-mode', choices=('unique', 'shared-prefix', 'repeated'), default='unique', help='Prompt reuse mode: unique (default), shared-prefix (shared head + unique tail), or repeated')
    parser.add_argument('--shared-prefix-words', type=int, default=None, help='Shared prefix word count for --prompt-mode shared-prefix (default: input-words - 25)')
    parser.add_argument('--seed', type=int, default=7, help='Deterministic seed for shared-prefix head or repeated prompt')
    parser.add_argument('--ignore-eos', action='store_true', help='Send ignore_eos=true so outputs run to --max-tokens (supported by vLLM and SGLang)')
    parser.add_argument('--metrics-url', default=None, help='Optional Prometheus /metrics URL (vLLM or SGLang) for prefix-cache, preemption, KV-cache and reconciliation telemetry')
    parser.add_argument('--metrics-poll-interval', type=float, default=1.0, help='Seconds between /metrics KV-cache polls during a level; 0 disables background polling')
    parser.add_argument('--metrics-model', default=None, help='Optional Prometheus model_name label filter when /metrics serves multiple models')
    parser.add_argument('--gpu-hourly-rate', type=float, default=None, help='Optional server GPU rate in USD/hour to compute at-load cost per request and per 1M output tokens')
    parser.add_argument('--timeout', type=float, default=120, help='Socket operation timeout, not absolute request deadline')
    parser.add_argument('--output', type=Path, required=True, help='NEW JSON path; exclusive creation')
    args = parser.parse_args()
    try:
        levels = [int(c) for c in args.concurrency.split(',')]
    except ValueError:
        parser.error('Concurrency must be comma-separated integers')
    if not levels or any(c < 1 for c in levels) or len(set(levels)) != len(levels):
        parser.error('Concurrency levels must be distinct positive integers')
    if args.requests < max(levels) or args.warmup_requests < 0 or args.input_words < 1 or args.max_tokens < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error('Requests must cover max concurrency; counts and timeout must be valid')
    if args.prompt_mode == 'shared-prefix':
        if args.input_words < 2:
            parser.error('--prompt-mode shared-prefix requires --input-words >= 2')
        prefix_words = args.shared_prefix_words if args.shared_prefix_words is not None else max(1, args.input_words - 25)
        if prefix_words < 1 or prefix_words >= args.input_words:
            parser.error('--shared-prefix-words must be at least 1 and less than --input-words')
        args.shared_prefix_words = prefix_words
    elif args.shared_prefix_words is not None:
        parser.error('--shared-prefix-words is only valid with --prompt-mode shared-prefix')
    if not math.isfinite(args.metrics_poll_interval) or args.metrics_poll_interval < 0:
        parser.error('--metrics-poll-interval must be a finite non-negative number')
    if args.gpu_hourly_rate is not None and (not math.isfinite(args.gpu_hourly_rate) or args.gpu_hourly_rate <= 0):
        parser.error('--gpu-hourly-rate must be a finite positive number')
    try:
        validate_endpoint_url(args.url, 'endpoint URL')
        if args.metrics_url is not None:
            validate_endpoint_url(args.metrics_url, 'metrics URL')
    except ValueError as exc:
        parser.error(str(exc))
    key = os.environ.get('OPENAI_API_KEY')
    if not key or '\n' in key or '\r' in key:
        parser.error('Set a valid OPENAI_API_KEY environment variable; no CLI keys accepted')
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error('Output must be a new file inside an existing directory')
    results = [run_level(args, level, key) for level in levels]
    report = {
        'schema': 'spheron-sse-run-v1',
        'created_utc': datetime.now(timezone.utc).isoformat(),
        'model': args.model,
        'runtime': 'python-stdlib',
        'method': 'fixed-count-closed-loop',
        'input_words': args.input_words,
        'max_tokens': args.max_tokens,
        'requests_per_level': args.requests,
        'warmup_requests_per_level': args.warmup_requests,
        'socket_timeout_s': args.timeout,
        'temperature': 0,
        'ignore_eos': args.ignore_eos,
        'prompt_mode': args.prompt_mode,
        'shared_prefix_words': args.shared_prefix_words if args.prompt_mode == 'shared-prefix' else None,
        'prompt_policy': PROMPT_POLICIES[args.prompt_mode],
        'endpoint_recorded': False,
        'metrics_endpoint_recorded': False,
        'gpu_hourly_rate_usd': args.gpu_hourly_rate,
        'levels': results,
    }
    with args.output.open('x', encoding='utf-8') as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write('\n')
    summary = {
        'levels': len(results),
        'errors': sum(r['errors'] for r in results),
        'usage_complete_levels': sum(r['completion_tokens'] is not None for r in results),
    }
    if args.metrics_url is not None:
        summary['reconciled_exact_levels'] = sum(
            bool(r['server_metrics'] and r['server_metrics']['reconciled_exact']) for r in results
        )
    print(json.dumps(summary))
    return 1 if any(r['errors'] or r['warmup_errors'] for r in results) else 0


if __name__ == '__main__':
    raise SystemExit(main())
