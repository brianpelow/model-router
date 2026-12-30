"""Load test for router-added latency (framework sections 6.1 and 13, batch 6; D7).

Starts the local gateway with the fake provider, sends an open-loop stream of requests at
a fixed rate, and reads the router's own measurement of added latency (request received
to first dispatch, including the state reads, the reservation and the synced evidence
append) from the traces it exports. Passes when p99 added latency is under the objective,
no request fails, and the achieved rate is within 5 percent of the target.

    uv run --extra server python scripts/loadtest.py --rate 200 --duration 30

Open loop means each request is sent at its scheduled time whether or not earlier ones
have answered, so a slow router cannot hide its slowness by slowing the client down.
The gate sends one request every 1/rate seconds. `--arrivals poisson` sends them at
random (seeded) with the same mean rate. Real traffic comes in bursts, and bursts show
queueing that even spacing hides, so CI reports that run too (ADR 0020). CI gates with
`--evidence-dir /dev/shm`, so the evidence file's sync measures the router and not the
hosted runner's disk, and reports the run on disk alongside it (ADR 0020, item 7).

The fake provider takes `--provider-latency` seconds per call (1.0 by default), so as
many requests are in flight as a real deployment would see: rate times provider latency.
A provider that answers instantly keeps one or two requests in flight and hides any
queueing for worker threads, which is router-added latency (ADR 0019).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDED = "model_router.added_latency_ms"
DECISION = "model_router.decision_id"
OBJECTIVE_MS = 25.0
DEFAULT_RATE = 200.0
DEFAULT_PROVIDER_LATENCY_S = 1.0
CLIENTS = 8
ARRIVALS = ("even", "poisson")
SEED = 7


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile. Exact for the sample, with no interpolation to flatter it."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def schedule(
    rate: float, duration_s: float, arrivals: str = "even", seed: int = SEED
) -> list[float]:
    """Send offsets for an open-loop run of rate * duration requests.

    Poisson arrivals space requests by exponential gaps with mean 1/rate, seeded so a
    run is repeatable. Even arrivals send one request every 1/rate seconds.
    """
    import random

    if rate <= 0 or duration_s <= 0:
        raise ValueError("rate and duration must be positive")
    if arrivals not in ARRIVALS:
        raise ValueError(f"arrivals must be one of {ARRIVALS}")
    count = int(rate * duration_s)
    if arrivals == "even":
        return [i / rate for i in range(count)]
    rng, t, out = random.Random(seed), 0.0, []
    for _ in range(count):
        out.append(t)
        t += rng.expovariate(rate)
    return out


def fsync_latencies(directory: Path, count: int = 200) -> list[float]:
    """Time `count` small appends with fsync in `directory`, in ms. The evidence file
    syncs once per group commit, so this disk's sync latency is part of router-added
    latency, and the verdict reports it so a slow disk can be told apart from a slow
    router (ADR 0020, item 7)."""
    probe = directory / "fsync-probe"
    times = []
    with probe.open("ab") as fh:
        for _ in range(count):
            started = time.perf_counter()
            fh.write(b"x" * 512 + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
            times.append((time.perf_counter() - started) * 1000)
    probe.unlink()
    return times


def added_latencies(traces_file: Path, decisions: set[str] | None = None) -> list[float]:
    """Router-added latency in ms from the route spans in an OTLP/JSON lines file, limited
    to the given decisions when they are named (so warm-up requests are left out)."""
    values = []
    for line in traces_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        for rs in json.loads(line)["resourceSpans"]:
            for ss in rs["scopeSpans"]:
                for span in ss["spans"]:
                    attrs = {a["key"]: a["value"] for a in span.get("attributes", [])}
                    if ADDED not in attrs:
                        continue
                    decision = attrs.get(DECISION, {}).get("stringValue")
                    if decisions is not None and decision not in decisions:
                        continue
                    v = attrs[ADDED]
                    values.append(float(v.get("doubleValue", v.get("intValue", 0))))
    return values


@dataclass
class Verdict:
    target_rate: float
    achieved_rate: float
    sent: int
    failed: int
    measured: int
    added_p50_ms: float
    added_p99_ms: float
    added_max_ms: float
    client_p99_ms: float
    client_overhead_p99_ms: float
    disk_fsync_p50_ms: float
    disk_fsync_p99_ms: float
    provider_latency_s: float
    peak_in_flight: int
    objective_ms: float
    arrivals: str
    passed: bool
    reasons: list[str]


def judge(
    target_rate: float,
    elapsed_s: float,
    statuses: list[int],
    client_ms: list[float],
    added_ms: list[float],
    objective_ms: float = OBJECTIVE_MS,
    provider_latency_s: float = DEFAULT_PROVIDER_LATENCY_S,
    peak_in_flight: int = 0,
    arrivals: str = "even",
    fsync_ms: list[float] | None = None,
) -> Verdict:
    sent = len(statuses)
    failed = sum(1 for s in statuses if s != 200)
    achieved = sent / elapsed_s if elapsed_s > 0 else 0.0
    reasons = []
    if failed:
        reasons.append(f"{failed} of {sent} requests did not return 200")
    if achieved < 0.95 * target_rate:
        reasons.append(f"achieved {achieved:.1f} rps, under 95 percent of {target_rate:.0f}")
    if len(added_ms) < sent - failed:
        reasons.append(f"only {len(added_ms)} of {sent - failed} requests reported latency")
    p99 = percentile(added_ms, 99) if added_ms else float("inf")
    if p99 >= objective_ms:
        reasons.append(f"p99 router-added latency {p99:.2f} ms is not under {objective_ms} ms")
    return Verdict(
        target_rate,
        round(achieved, 1),
        sent,
        failed,
        len(added_ms),
        round(percentile(added_ms, 50), 3) if added_ms else float("inf"),
        round(p99, 3),
        round(max(added_ms), 3) if added_ms else float("inf"),
        round(percentile(client_ms, 99), 3) if client_ms else float("inf"),
        # What the client saw beyond the provider's own time: router-added latency plus
        # what the gate cannot see, such as time before the handler starts. Reported,
        # not gated, so a gap between the two is visible.
        round(percentile(client_ms, 99) - provider_latency_s * 1000, 3)
        if client_ms
        else float("inf"),
        round(percentile(fsync_ms, 50), 3) if fsync_ms else float("nan"),
        round(percentile(fsync_ms, 99), 3) if fsync_ms else float("nan"),
        provider_latency_s,
        peak_in_flight,
        objective_ms,
        arrivals,
        not reasons,
        reasons,
    )


# ------------------------------------------------------------------ running it


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _drive(url: str, key: str, rate: float, offsets: list[float]):
    """Send on schedule. Returns statuses, client latencies, decision ids and elapsed time."""
    import httpx

    body = {"messages": [{"role": "user", "content": "Load test"}], "max_tokens": 32}
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Route-Task": "summarize",
        "X-Route-Data-Class": "internal",
    }
    statuses: list[int] = []
    client_ms: list[float] = []
    decisions: set[str] = set()
    errors: list[str] = []
    in_flight = [0, 0]  # current, peak
    # Idle connections expire on the client before the server closes them (5 s), so a
    # reused connection never races a server-side close. The requests are spread over
    # several clients because a connection pool checks every open connection on each
    # request: one pool holding hundreds of connections makes the load generator the
    # bottleneck, and it then sends in bursts the router has to absorb (ADR 0020). Each
    # pool keeps enough idle connections for its share of the requests in flight, so
    # connections are reused rather than reopened.
    limits = httpx.Limits(max_connections=256, max_keepalive_connections=256, keepalive_expiry=2.0)
    clients = [httpx.AsyncClient(base_url=url, limits=limits, timeout=30) for _ in range(CLIENTS)]
    sent = [0]
    try:

        async def one() -> None:
            client = clients[sent[0] % CLIENTS]
            sent[0] += 1
            in_flight[0] += 1
            in_flight[1] = max(in_flight[1], in_flight[0])
            t0 = time.perf_counter()
            try:
                r = await client.post("/v1/chat/completions", json=body, headers=headers)
                statuses.append(r.status_code)
                if r.headers.get("x-route-decision-id"):
                    decisions.add(r.headers["x-route-decision-id"])
            except httpx.HTTPError as exc:
                statuses.append(0)
                errors.append(type(exc).__name__)
            client_ms.append((time.perf_counter() - t0) * 1000)
            in_flight[0] -= 1

        start = time.perf_counter()
        tasks = []
        for offset in offsets:
            delay = start + offset - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.create_task(one()))
        # The send window: the last request left one interval before this point.
        elapsed = time.perf_counter() - start + 1 / rate
        await asyncio.gather(*tasks)
    finally:
        for client in clients:
            await client.aclose()
    if errors and os.environ.get("LOADTEST_DEBUG"):
        print("client errors", sorted(set(errors)), file=sys.stderr)
    return statuses, client_ms, decisions, elapsed, in_flight[1]


def _wait_healthy(url: str) -> None:
    import httpx

    for _ in range(200):
        try:
            if httpx.get(url + "/healthz", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError("the gateway did not become healthy")


def provider_script(path: Path, catalog: Path, latency_s: float) -> None:
    """A fake-provider script where every model takes `latency_s` per call."""
    import yaml

    models = [m["id"] for m in yaml.safe_load(catalog.read_text(encoding="utf-8"))["models"]]
    path.write_text(
        yaml.safe_dump({m: [{"delay_s": latency_s, "output_tokens": 32}] for m in models}),
        encoding="utf-8",
    )


def run(
    rate: float,
    duration_s: float,
    warmup: int,
    objective_ms: float,
    provider_latency_s: float = DEFAULT_PROVIDER_LATENCY_S,
    arrivals: str = "even",
    evidence_dir: str | None = None,
) -> Verdict:
    # Flush pending disk writes first. Installing dependencies just before this leaves
    # hundreds of megabytes waiting to be written, and while the disk drains them each
    # evidence fsync can take 20 to 250 ms. That measures the setup, not the router
    # (ADR 0020, item 7).
    os.sync()
    work = Path(tempfile.mkdtemp(prefix="loadtest-"))
    fsync_ms = fsync_latencies(Path(evidence_dir or work))
    script = work / "provider.yaml"
    provider_script(script, ROOT / "examples/local/catalog.yaml", provider_latency_s)
    env = {
        **os.environ,
        "MR_KEYS": str(work / "keys.yaml"),
        "MR_EVIDENCE": str(Path(evidence_dir or work) / f"evidence-{work.name}.jsonl"),
        "MR_TELEMETRY": f"file:{work / 'telemetry'}",
        "MR_FAKE_SCRIPT": str(script),
    }
    router = [sys.executable, "-m", "model_router.cli"]
    key = subprocess.run(
        [*router, "keys", "issue", "t-demo", "--keys", env["MR_KEYS"]],
        env=env, cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip().splitlines()[-1]  # fmt: skip
    port = _free_port()
    server = subprocess.Popen(
        [*router, "serve", "--port", str(port), "--log-level", "warning"],
        env=env, cwd=ROOT,
    )  # fmt: skip
    url = f"http://127.0.0.1:{port}"
    try:
        _wait_healthy(url)
        # Warm-up requests are sent first and left out of the measurement.
        if warmup:
            asyncio.run(_drive(url, key, rate, schedule(rate, warmup / rate, arrivals, SEED + 1)))
        statuses, client_ms, decisions, elapsed, peak = asyncio.run(
            _drive(url, key, rate, schedule(rate, duration_s, arrivals))
        )
    finally:
        # A graceful stop flushes the telemetry queue.
        server.terminate()
        server.wait(timeout=60)
    added = added_latencies(work / "telemetry" / "traces.jsonl", decisions)
    if os.environ.get("LOADTEST_DEBUG"):
        from collections import Counter

        print("statuses", Counter(statuses), "work", work, file=sys.stderr)
    return judge(rate, elapsed, statuses, client_ms, added, objective_ms, provider_latency_s, peak,
                 arrivals, fsync_ms)  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--rate", type=float, default=DEFAULT_RATE, help="requests per second")
    p.add_argument("--duration", type=float, default=30.0, help="seconds of measured load")
    p.add_argument("--warmup", type=int, default=200, help="requests sent before measuring")
    p.add_argument("--objective-ms", type=float, default=OBJECTIVE_MS)
    p.add_argument(
        "--provider-latency",
        type=float,
        default=DEFAULT_PROVIDER_LATENCY_S,
        help="seconds the fake provider takes per call",
    )
    p.add_argument("--arrivals", choices=ARRIVALS, default="even",
                   help="random (Poisson) or evenly spaced arrivals")  # fmt: skip
    p.add_argument("--evidence-dir", help="directory for the evidence file (default: a temp dir)")
    p.add_argument("--out", help="write the verdict as JSON")
    args = p.parse_args(argv)
    verdict = run(args.rate, args.duration, args.warmup, args.objective_ms, args.provider_latency,
                  args.arrivals, args.evidence_dir)  # fmt: skip
    text = json.dumps(asdict(verdict), indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(
                f"Load test: {verdict.sent} requests at {verdict.achieved_rate} rps "
                f"({verdict.arrivals} arrivals), "
                f"router-added p50 {verdict.added_p50_ms} ms, p99 {verdict.added_p99_ms} ms "
                f"(objective under {verdict.objective_ms} ms), with a "
                f"{verdict.provider_latency_s} s provider and {verdict.peak_in_flight} in flight, "
                f"{'passed' if verdict.passed else 'failed'}\n"
            )
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main())
