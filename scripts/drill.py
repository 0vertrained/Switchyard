"""The Phase 1 failure drill. Run it against the local stack (`make up`, then `make drill`).

It checks the three things Phase 1 promised:

1. A key over its rate limit gets 429s, with Retry-After, and nothing else goes wrong.
2. A provider outage in the middle of steady traffic fails over with no client errors.
3. The gateway's cost ledger matches what the providers say they served, exactly.

It also reports latency and the gateway's own overhead from its Prometheus histogram.
It assumes it is the only traffic on the stack while it runs, and it resets the fake
providers' counters at the start. Exit status is 0 only if every check passes.

With several gateway replicas behind one address, as on Kubernetes, pass --replicas with a
name that resolves to each of them (a headless Service): the drill then reads every
replica's metrics and flushes every replica's ledger, not just whichever one answers. With
--spread as well, it sends each request to the next replica in turn, as a load balancer
that balances requests would. Without it, requests go to --gateway, and a Kubernetes
Service balances connections, not requests, so a client that keeps its connections open
can load some replicas far more than others. The report says how many each one served.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import socket
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

PROMPTS = [
    "Summarize the attached support ticket in two sentences.",
    "Classify this message as billing, technical or other.",
    "Write a SQL query that counts orders per day.",
    "Extract the dates from: the meeting moved from May 3 to May 10.",
    "Translate 'the train leaves at noon' into Spanish.",
    "Give three test cases for a function that parses durations.",
]


@dataclass
class Result:
    started: float
    status: int
    latency: float
    provider: str = ""
    fallbacks: int = 0
    cache: str = ""
    stream: bool = False
    error: str = ""


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    numbers: dict[str, Any] = field(default_factory=dict)

    def check(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append(Check(name, passed, detail))
        mark = "PASS" if passed else "FAIL"
        print(f"  [{mark}] {name}: {detail}")


# ---- helpers ---------------------------------------------------------------------------


def percentile(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


def counter_total(metrics_text: str, name: str) -> float:
    """The sum of every series of one Prometheus counter."""
    prefix = f"{name}{{"
    return sum(
        float(line.rsplit(" ", 1)[1])
        for line in metrics_text.splitlines()
        if line.startswith(prefix) or line.startswith(f"{name} ")
    )


def histogram(metrics_text: str, name: str) -> dict[float, float]:
    """Cumulative bucket counts of one unlabelled Prometheus histogram, summed over every
    scrape in the text (one per gateway replica)."""
    buckets: dict[float, float] = {}
    prefix = f"{name}_bucket{{"
    for line in metrics_text.splitlines():
        if line.startswith(prefix):
            labels, value = line[len(prefix) :].rsplit("} ", 1)
            le = labels.split('le="', 1)[1].split('"', 1)[0]
            bound = float("inf") if le == "+Inf" else float(le)
            buckets[bound] = buckets.get(bound, 0.0) + float(value)
    return buckets


def histogram_quantile(q: float, before: dict[float, float], after: dict[float, float]) -> float:
    """Prometheus-style quantile over the observations between two scrapes."""
    bounds = sorted(after)
    counts = [after[b] - before.get(b, 0.0) for b in bounds]
    total = counts[-1] if counts else 0
    if total <= 0:
        return float("nan")
    rank = q * total
    lower_bound, lower_count = 0.0, 0.0
    for bound, count in zip(bounds, counts, strict=True):
        if count >= rank:
            if bound == float("inf"):
                return lower_bound
            span = count - lower_count
            fraction = (rank - lower_count) / span if span else 0
            return lower_bound + (bound - lower_bound) * fraction
        lower_bound, lower_count = bound, count
    return lower_bound


async def replica_urls(gateway: str, replicas: str | None) -> list[str]:
    """Each gateway replica's own address, from a name that resolves to all of them.
    Without one, the gateway's address stands for its only replica."""
    if not replicas:
        return [gateway]
    host, _, port = replicas.rpartition(":")
    found = await asyncio.get_running_loop().getaddrinfo(host, int(port), proto=socket.IPPROTO_TCP)
    addresses = sorted({info[4][0] for info in found})
    if not addresses:
        raise SystemExit(f"{replicas} resolved to no gateway replicas")
    return [f"http://[{a}]:{port}" if ":" in a else f"http://{a}:{port}" for a in addresses]


async def scrape(client: httpx.AsyncClient, replicas: list[str]) -> list[str]:
    """Every replica's metrics, in the order of the replicas."""
    pages = []
    for url in replicas:
        response = await client.get(f"{url}/metrics")
        response.raise_for_status()
        pages.append(response.text)
    return pages


async def wait_ready(client: httpx.AsyncClient, gateway: str) -> None:
    try:
        async with asyncio.timeout(90):
            while True:
                try:
                    if (await client.get(f"{gateway}/readyz")).status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(1)
    except TimeoutError:
        raise SystemExit(f"gateway at {gateway} did not become ready in 90s") from None


async def chat(
    client: httpx.AsyncClient,
    gateway: str,
    key: str,
    *,
    stream: bool = False,
    temperature: float = 0.7,
    prompt: str | None = None,
) -> Result:
    body: dict[str, Any] = {
        "model": "default",
        "messages": [{"role": "user", "content": prompt or random.choice(PROMPTS)}],  # noqa: S311
        "temperature": temperature,
        "stream": stream,
    }
    headers = {"Authorization": f"Bearer {key}", "X-Switchyard-Task": "drill"}
    started = time.perf_counter()
    try:
        if stream:
            async with client.stream(
                "POST", f"{gateway}/v1/chat/completions", json=body, headers=headers
            ) as response:
                text = (await response.aread()).decode()
                error = ""
                if response.status_code == 200 and not text.rstrip().endswith("data: [DONE]"):
                    error = "stream did not finish"
        else:
            response = await client.post(
                f"{gateway}/v1/chat/completions", json=body, headers=headers
            )
            error = "" if response.status_code == 200 else response.text[:200]
    except httpx.HTTPError as exc:
        return Result(started, 0, time.perf_counter() - started, stream=stream, error=repr(exc))
    h = response.headers
    return Result(
        started=started,
        status=response.status_code,
        latency=time.perf_counter() - started,
        provider=h.get("x-switchyard-provider", ""),
        fallbacks=int(h.get("x-switchyard-fallbacks", "0") or 0),
        cache=h.get("x-switchyard-cache", ""),
        stream=stream,
        error=error,
    )


# ---- the drill -------------------------------------------------------------------------


async def run(args: argparse.Namespace) -> Report:
    report = Report()
    admin = {"Authorization": f"Bearer {args.admin_token}"}
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=200)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        await wait_ready(client, args.gateway)
        replicas = await replica_urls(args.gateway, args.replicas)
        report.numbers["replicas"] = len(replicas)
        # Where requests go: in turn to each replica with --spread, otherwise to --gateway.
        targets = replicas if args.spread else [args.gateway]
        how = "spread over them in turn" if args.spread else f"sent to {args.gateway}"
        print(f"Gateway replicas: {len(replicas)}, requests {how}")
        for fake in (args.fake_a, args.fake_b):
            await client.post(f"{fake}/control", json={"reset": True})
            await client.post(f"{fake}/usage/reset")

        async def new_key(name: str, rpm: int) -> tuple[str, str]:
            response = await client.post(
                f"{args.gateway}/admin/keys",
                json={"name": name, "team": "drill", "rpm": rpm},
                headers=admin,
            )
            response.raise_for_status()
            data = response.json()
            return data["api_key"], data["key"]["key_id"]

        main_key, main_id = await new_key("drill-main", 1_000_000)
        limited_key, limited_id = await new_key("drill-limited", 60)

        # 1. Rate limits ---------------------------------------------------------------
        print("\n1. Rate limit: 150 requests at once from a key limited to 60 per minute")
        burst = await asyncio.gather(
            *(chat(client, targets[i % len(targets)], limited_key) for i in range(150))
        )
        statuses = [r.status for r in burst]
        ok, limited = statuses.count(200), statuses.count(429)
        other = len(statuses) - ok - limited
        report.numbers["rate_limit"] = {"ok": ok, "429": limited, "other": other}
        report.check(
            "key over its limit gets 429s",
            limited > 0 and other == 0 and ok <= 62,
            f"{ok} served, {limited} refused with 429, {other} other",
        )

        # 2. Outage under load ---------------------------------------------------------
        print(
            f"\n2. Outage: {args.rps} requests/s for {args.duration}s; fake-a goes "
            f"'{args.outage}' from {args.duration * 0.25:.0f}s to {args.duration * 0.65:.0f}s"
        )
        metrics_before = await scrape(client, replicas)
        tasks: list[asyncio.Task[Result]] = []
        outage_on = args.duration * 0.25
        outage_off = args.duration * 0.65
        phase = "before"
        windows: dict[str, list[Result]] = {"before": [], "during": [], "after": []}

        async def tracked(window: str, coro: Any) -> Result:
            result = await coro
            windows[window].append(result)
            return result

        start = time.perf_counter()
        interval = 1 / args.rps
        sent = 0
        while (elapsed := time.perf_counter() - start) < args.duration:
            if phase == "before" and elapsed >= outage_on:
                await client.post(f"{args.fake_a}/control", json={"mode": args.outage})
                phase = "during"
                print(f"   t={elapsed:4.1f}s  fake-a is down")
            elif phase == "during" and elapsed >= outage_off:
                await client.post(f"{args.fake_a}/control", json={"mode": "ok"})
                phase = "after"
                print(f"   t={elapsed:4.1f}s  fake-a is back")
            roll = random.random()  # noqa: S311
            target = targets[sent % len(targets)]
            if roll < 0.05:
                coro = chat(client, target, main_key, temperature=0, prompt=PROMPTS[0])
            else:
                coro = chat(client, target, main_key, stream=roll < 0.30)
            tasks.append(asyncio.create_task(tracked(phase, coro)))
            sent += 1
            next_at = start + sent * interval
            await asyncio.sleep(max(0.0, next_at - time.perf_counter()))
        results = list(await asyncio.gather(*tasks))
        if phase == "during":
            await client.post(f"{args.fake_a}/control", json={"mode": "ok"})
        metrics_after = await scrape(client, replicas)

        failed = [r for r in results if r.status != 200 or r.error]
        by_window = {}
        for name, items in windows.items():
            # Cache hits name the provider that first answered, so leave them out here.
            providers: dict[str, int] = {}
            for r in items:
                if r.cache != "hit":
                    providers[r.provider or "none"] = providers.get(r.provider or "none", 0) + 1
            latencies = [r.latency for r in items if r.status == 200]
            by_window[name] = {
                "requests": len(items),
                "providers": providers,
                "cache_hits": sum(1 for r in items if r.cache == "hit"),
                "fallbacks": sum(1 for r in items if r.fallbacks),
                "p50_ms": round(percentile(latencies, 0.5) * 1000, 1),
                "p95_ms": round(percentile(latencies, 0.95) * 1000, 1),
                "max_ms": round(max(latencies, default=float("nan")) * 1000, 1),
            }
            print(
                f"   {name:>6}: {len(items):4d} requests  served by {providers}  "
                f"cache hits {by_window[name]['cache_hits']}  "
                f"p50 {by_window[name]['p50_ms']}ms  p95 {by_window[name]['p95_ms']}ms  "
                f"max {by_window[name]['max_ms']}ms"
            )
        achieved = len(results) / args.duration
        counted = "switchyard_requests_total"
        served = [
            round(counter_total(after, counted) - counter_total(before, counted))
            for before, after in zip(metrics_before, metrics_after, strict=True)
        ]
        print(f"   requests answered by each replica: {served}")
        report.numbers["outage"] = {
            "requests": len(results),
            "achieved_rps": round(achieved, 1),
            "client_errors": len(failed),
            "requests_by_replica": served,
            "windows": by_window,
        }
        examples = "; ".join(f"{r.status} {r.error[:80]}" for r in failed[:3])
        report.check(
            "outage fails over with no client errors",
            not failed and by_window["during"]["providers"].get("fake-b", 0) > 0,
            f"{len(results)} requests, {len(failed)} client errors"
            + (f" (e.g. {examples})" if failed else "")
            + f", {by_window['during']['providers'].get('fake-b', 0)} served by fake-b "
            "during the outage",
        )
        report.check(
            "traffic returns to fake-a after the outage",
            by_window["after"]["providers"].get("fake-a", 0) > 0,
            f"after the outage: {by_window['after']['providers']}",
        )

        name = "switchyard_gateway_overhead_seconds"
        overhead_before = histogram("\n".join(metrics_before), name)
        overhead_after = histogram("\n".join(metrics_after), name)
        p50 = histogram_quantile(0.50, overhead_before, overhead_after) * 1000
        p95 = histogram_quantile(0.95, overhead_before, overhead_after) * 1000
        report.numbers["gateway_overhead_ms"] = {"p50": round(p50, 2), "p95": round(p95, 2)}
        report.check(
            "p95 gateway overhead under 50 ms",
            p95 < 50,
            f"p50 {p50:.1f} ms, p95 {p95:.1f} ms (time added on top of provider time)",
        )

        # 3. Ledger against provider usage ---------------------------------------------
        print("\n3. Ledger: the gateway's records against what the providers served")
        for url in replicas:
            flush = await client.post(f"{url}/admin/flush", headers=admin)
            flush.raise_for_status()
        summary = (
            await client.get(
                f"{args.gateway}/admin/ledger/summary",
                params=[("key_id", main_id), ("key_id", limited_id)],
                headers=admin,
            )
        ).json()
        ledger = {row["provider"]: row for row in summary["by_model"]}
        mismatches = []
        rows = []
        for name, url in (("fake-a", args.fake_a), ("fake-b", args.fake_b)):
            served = (await client.get(f"{url}/usage")).json()
            mine = ledger.get(name, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
            pairs = {
                "requests": (mine["requests"], served["requests"]),
                "input_tokens": (mine["input_tokens"], served["prompt_tokens"]),
                "output_tokens": (mine["output_tokens"], served["completion_tokens"]),
            }
            rows.append({"provider": name, **{k: list(v) for k, v in pairs.items()}})
            for field_name, (ours, theirs) in pairs.items():
                if ours != theirs:
                    mismatches.append(f"{name} {field_name}: ledger {ours}, provider {theirs}")
            print(
                f"   {name}: ledger {mine['requests']} requests, {mine['input_tokens']} in, "
                f"{mine['output_tokens']} out | provider {served['requests']} requests, "
                f"{served['prompt_tokens']} in, {served['completion_tokens']} out"
            )
        report.numbers["ledger"] = {"by_provider": rows, "cost_usd": summary["totals"]["cost_usd"]}
        report.check(
            "ledger matches provider usage",
            not mismatches,
            "exact match on requests and tokens for both providers"
            if not mismatches
            else "; ".join(mismatches),
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--gateway", default="http://127.0.0.1:8080")
    parser.add_argument(
        "--replicas",
        metavar="HOST:PORT",
        help="a name resolving to every gateway replica, such as a headless Service, so each "
        "one's metrics are read and ledger flushed (default: --gateway is the only replica)",
    )
    parser.add_argument(
        "--spread",
        action="store_true",
        help="send requests to each replica in turn, rather than to --gateway",
    )
    parser.add_argument("--admin-token", default="local-admin-token")
    parser.add_argument("--fake-a", default="http://127.0.0.1:9001")
    parser.add_argument("--fake-b", default="http://127.0.0.1:9002")
    parser.add_argument("--rps", type=float, default=50)
    parser.add_argument("--duration", type=float, default=40)
    parser.add_argument("--outage", choices=["error", "hang"], default="error")
    parser.add_argument("--report", type=Path, help="write the results here as JSON")
    args = parser.parse_args()
    report = asyncio.run(run(args))
    passed = all(c.passed for c in report.checks)
    print(f"\n{'All checks passed.' if passed else 'Some checks FAILED.'}")
    if args.report:
        args.report.write_text(
            json.dumps(
                {
                    "passed": passed,
                    "settings": {k: str(v) for k, v in vars(args).items() if k != "admin_token"},
                    "checks": [asdict(c) for c in report.checks],
                    "numbers": report.numbers,
                },
                indent=2,
            )
            + "\n"
        )
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
