"""Wires a runnable router from environment variables (framework sections 10.1 and 13, batch 6).

This is the local gateway that `docker compose up` and `router serve` run. It imports no
web framework (P6): `server.app_from_env` wraps what this module builds. Everything here
is an adapter around the tested core: the configuration loader with last known good,
the in-memory state store, a synced evidence file and the provider adapters the catalog
needs. The AWS adapters for state and evidence arrive in batch 5 (ADR 0018).

Settings, all optional:

| Variable | Default | Meaning |
|---|---|---|
| `MR_POLICY` | `examples/local/policy.yaml` | Policy file |
| `MR_CATALOG` | `examples/local/catalog.yaml` | Catalog file |
| `MR_KEYS` | `.router/keys.yaml` | Key hashes written by `router keys issue` |
| `MR_EVIDENCE` | `.router/evidence.jsonl` | Synced evidence chain |
| `MR_WRITER_ID` | `local-1` | Writer id on every record |
| `MR_CONFIG_COMMIT` | `local` | Commit recorded as config provenance |
| `MR_FAKE_SCRIPT` | none | YAML of scripted faults for fake models (section 10.4) |
| `MR_OPENAI_BASE_URL` | none | Endpoint for `openai_compatible` catalog entries |
| `MR_OPENAI_API_KEY_ENV` | `OPENAI_API_KEY` | Name of the variable holding that endpoint's key |
| `MR_AWS_REGION` | `AWS_REGION` | Region for `bedrock` catalog entries (needs the bedrock extra) |
| `MR_MAX_CONCURRENCY` | `1024` | Requests served at once. Above rate times provider latency |
| `MR_TELEMETRY` | none | `file:<dir>` or `otlp:<url>`. `OTEL_EXPORTER_OTLP_ENDPOINT` also works |
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from .adapters import ProviderError, ScriptedAdapter, Step
from .adapters.base import Usage
from .cli import load_doc, load_schema
from .config import ConfigLoader
from .evidence import ChainWriter, record_hash
from .keys import Credential, KeyStore, key_hash
from .pipeline import Alarm, Router, reconcile_expired
from .sinks import EvidenceLog, FileSink
from .state import InMemoryStateStore
from .telemetry_export import FileSender, OtlpHttpSender, TelemetryExporter

DEFAULTS = {
    "MR_POLICY": "examples/local/policy.yaml",
    "MR_CATALOG": "examples/local/catalog.yaml",
    "MR_KEYS": ".router/keys.yaml",
    "MR_EVIDENCE": ".router/evidence.jsonl",
    "MR_WRITER_ID": "local-1",
    "MR_CONFIG_COMMIT": "local",
    "MR_OPENAI_API_KEY_ENV": "OPENAI_API_KEY",
}
RECONCILE_INTERVAL_S = 30.0


class SetupError(RuntimeError):
    """The deployment cannot start. The message says what to fix."""


@dataclass
class Local:
    router: Router
    keys: KeyStore
    exporter: TelemetryExporter | None
    settings: dict[str, str]
    stop: threading.Event
    lock: object = None

    def close(self) -> None:
        self.stop.set()
        if self.exporter is not None:
            self.exporter.shutdown()
        if self.lock is not None:
            self.lock.close()  # releases the evidence lock
            self.lock = None


def settings_from(env: Mapping[str, str]) -> dict[str, str]:
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in env.items() if k.startswith(("MR_", "OTEL_")) and v})
    return merged


# ------------------------------------------------------------------ keys


def read_keys(path: str | Path) -> list[dict]:
    p = Path(path)
    if not p.is_file():
        return []
    doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return list(doc.get("keys") or [])


def write_keys(path: str | Path, entries: list[dict]) -> None:
    """Replace the keys file atomically through a unique temporary file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(yaml.safe_dump({"keys": entries}, sort_keys=False))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _keys_locked(path: Path):
    """Serialize read-modify-write of the keys file across processes (ADR 0019)."""
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def issue_key(path: str | Path, kind: str, principal: str, days: int, now: datetime) -> str:
    """Issue a key, store only its hash, and return the plaintext once (section 7.3).

    The 90-day ceiling and the two-live-keys limit are the key store's own rules. The
    file is locked across the read and the write, and the key is returned only after its
    hash is read back, so a key that is shown is a key the gateway accepts."""
    p = Path(path)
    lifetime = timedelta(days=days)
    with _keys_locked(p):
        key = load_keys(p).issue(kind, principal, now, lifetime)
        entries = read_keys(p)
        entries.append(
            {
                "hash": key_hash(key),
                "kind": kind,
                "principal": principal,
                "expires_at": (now + lifetime).isoformat().replace("+00:00", "Z"),
            }
        )
        write_keys(p, entries)
        if load_keys(p).resolve(key, kind, now) != principal:
            raise SetupError(f"the key was not stored in {p}")
    return key


def load_keys(path: str | Path) -> KeyStore:
    store = KeyStore()
    for e in read_keys(path):
        expires = datetime.fromisoformat(str(e["expires_at"]).replace("Z", "+00:00"))
        store.add_hash(e["hash"], Credential(e["kind"], e["principal"], expires))
    return store


# ------------------------------------------------------------------ fake provider script


def fake_script(path: str | Path | None) -> dict[str, list[Step]]:
    """Scripted behaviour per fake model, so engineers can test their own fallback handling
    (section 10.4). Each model maps to a list of steps; the last one repeats.

        balanced-medium:
          - {error: throttled, retry_after: 1}
          - {text: recovered}
        careful-large:
          - {delay_s: 0.5}
    """
    if not path:
        return {}
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    script = {}
    for model, steps in doc.items():
        built = []
        for raw in steps or [{}]:
            raw = dict(raw or {})
            error = raw.pop("error", None)
            retry_after = raw.pop("retry_after", None)
            if error is not None:
                raw["error"] = ProviderError(str(error), "scripted fault", retry_after, Usage())
            built.append(Step(**raw))
        script[str(model)] = built
    return script


# ------------------------------------------------------------------ evidence chain


def repair_tail(path: Path) -> str | None:
    """Make the evidence file end on a whole record before anything is appended to it.

    An append is a single write of the record and its newline, then a sync. A process
    killed during that write can leave the last line without its newline, or leave part of
    a record. Appending after either would join two records on one line and make the whole
    file unreadable. A last line that is a complete record whose hash recomputes gets its
    newline back; it was written, but its request may not have been dispatched, so
    `router verify` lists it as a decision without an outcome. Anything else after the
    last newline was never committed, so its request was never dispatched (P5); it is
    moved to a `.torn-<offset>` file beside the evidence file and the file is cut back to
    the last whole record. Returns what was done, or None.
    """
    if not path.is_file():
        return None
    data = path.read_bytes()
    if not data or data.endswith(b"\n"):
        return None
    cut = data.rfind(b"\n") + 1
    tail = data[cut:]
    try:
        record = json.loads(tail)
        whole = isinstance(record, dict) and record_hash(record) == record.get("record_sha256")
    except ValueError:
        whole = False
    with path.open("r+b") as fh:
        if whole:
            fh.seek(0, os.SEEK_END)
            fh.write(b"\n")
        else:
            side = path.with_name(f"{path.name}.torn-{cut}")
            side.write_bytes(tail)
            fh.truncate(cut)
        fh.flush()
        os.fsync(fh.fileno())
    if whole:
        return f"restored the newline after the last record of {path}"
    return f"moved {len(tail)} torn bytes from the end of {path} to {path.name}.torn-{cut}"


def resume_chain(path: Path, writer_id: str) -> ChainWriter:
    """Continue the chain in an existing evidence file under a new epoch, linked to the old
    head, or start one (ADR 0013, item 8). Call `repair_tail` first."""
    writer = ChainWriter(writer_id)
    if not path.is_file() or path.stat().st_size == 0:
        return writer
    last, number = None, 0
    with path.open("rb") as fh:
        for n, line in enumerate(fh, 1):
            if line.strip():
                last, number = line, n
    if last is None:
        return writer
    try:
        record = json.loads(last)
    except ValueError as exc:
        raise SetupError(
            f"{path}:{number} is not a JSON record, so the chain cannot be resumed. See "
            "docs/operations/chain-gap.md before changing the file."
        ) from exc
    if record_hash(record) != record.get("record_sha256"):
        raise SetupError(
            f"{path}:{number} does not match its own hash, so the chain cannot be resumed. "
            "See docs/operations/chain-gap.md before changing the file."
        )
    if record.get("writer_id") != writer_id:
        raise SetupError(
            f"{path} belongs to writer {record.get('writer_id')!r}. Use a different "
            f"MR_EVIDENCE file or set MR_WRITER_ID to match."
        )
    writer.chain_epoch = record["chain_epoch"]
    writer.sequence = record["sequence"] + 1
    writer.head = record["record_sha256"]
    writer.next_epoch()
    return writer


def lock_evidence(path: Path):
    """Hold an exclusive lock on the evidence file for the life of the process, so two
    gateways can never append to one chain (ADR 0019). Returns the open lock file."""
    import fcntl

    handle = path.with_name(path.name + ".lock").open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise SetupError(
            f"another gateway is writing {path}. Run one process per evidence file: one "
            "`router serve`, or uvicorn with --workers 1."
        ) from exc
    return handle


# ------------------------------------------------------------------ adapters


def build_adapters(catalog_doc: dict, settings: dict[str, str], sleep) -> dict:
    providers = {m["provider"] for m in catalog_doc.get("models", [])}
    adapters: dict = {}
    if "fake" in providers:
        # A long-running gateway keeps no per-call history (ADR 0019).
        adapters["fake"] = ScriptedAdapter(
            fake_script(settings.get("MR_FAKE_SCRIPT")), sleep=sleep, record=False
        )
    if "openai_compatible" in providers:
        base = settings.get("MR_OPENAI_BASE_URL")
        if not base:
            raise SetupError("the catalog lists openai_compatible models: set MR_OPENAI_BASE_URL")
        try:
            from .adapters.openai_compatible import OpenAICompatibleAdapter
        except ImportError as exc:
            raise SetupError("install the server extra: uv sync --extra server") from exc
        adapters["openai_compatible"] = OpenAICompatibleAdapter(
            base, settings.get("MR_OPENAI_API_KEY_ENV")
        )
    if "bedrock" in providers:
        from .adapters.bedrock import BedrockAdapter, bedrock_client

        try:
            region = settings.get("MR_AWS_REGION") or os.environ.get("AWS_REGION")
            if not region:
                raise SetupError("the catalog lists bedrock models: set MR_AWS_REGION")
            adapters["bedrock"] = BedrockAdapter(bedrock_client(region))
        except ImportError as exc:
            raise SetupError("the catalog lists bedrock models: uv sync --extra bedrock") from exc
    return adapters


def build_exporter(
    settings: dict[str, str], alarm: Callable[[str, str], None] = lambda name, detail: None
) -> TelemetryExporter | None:
    target = settings.get("MR_TELEMETRY")
    if not target and settings.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        target = "otlp:" + settings["OTEL_EXPORTER_OTLP_ENDPOINT"]
    if not target:
        return None
    kind, _, where = target.partition(":")
    if kind == "file":
        return TelemetryExporter(FileSender(where), alarm=alarm).start()
    if kind == "otlp":
        return TelemetryExporter(OtlpHttpSender(where), alarm=alarm).start()
    raise SetupError(f"MR_TELEMETRY must be file:<dir> or otlp:<url>, not {target!r}")


# ------------------------------------------------------------------ the router


def build(
    env: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    alarm: Callable[[Alarm], None] | None = None,
    **router_overrides,
) -> Local:
    settings = settings_from(os.environ if env is None else env)
    alarms: list = []

    def raise_alarm(a) -> None:
        alarms.append(a)
        if alarm is not None:
            alarm(a)
        else:
            print(f"ALARM {getattr(a, 'name', a)}: {getattr(a, 'detail', '')}", flush=True)

    policy_doc = load_doc(settings["MR_POLICY"])
    catalog_doc = load_doc(settings["MR_CATALOG"])
    loader = ConfigLoader(
        load_schema("policy.schema.json"),
        load_schema("catalog.schema.json"),
        alarm=lambda name, detail: raise_alarm(Alarm(name, detail)),
    )
    if not loader.load(policy_doc, catalog_doc, clock().date(), settings["MR_CONFIG_COMMIT"]):
        raise SetupError(
            "the policy or catalog failed its checks; run router lint "
            f"--policy {settings['MR_POLICY']} --catalog {settings['MR_CATALOG']}"
        )
    active = loader.active
    adapters = build_adapters(catalog_doc, settings, router_overrides.get("sleep", time.sleep))
    evidence = Path(settings["MR_EVIDENCE"])
    evidence.parent.mkdir(parents=True, exist_ok=True)
    lock = lock_evidence(evidence)
    try:
        repaired = repair_tail(evidence)
        if repaired:
            raise_alarm(Alarm("evidence_tail_repaired", repaired))
        writer = resume_chain(evidence, settings["MR_WRITER_ID"])
    except BaseException:
        lock.close()
        raise
    log = EvidenceLog(writer, FileSink(evidence))
    store = InMemoryStateStore(active.policy)
    exporter = build_exporter(settings, lambda name, detail: raise_alarm(Alarm(name, detail)))
    options = {
        "adapters": adapters,
        "alarm": raise_alarm,
        "telemetry": exporter,
        "clock": clock,
    }
    options.update(router_overrides)
    router = Router(active.policy, active.catalog, active.ref, store, log, **options)
    keys = load_keys(settings["MR_KEYS"])
    stop = threading.Event()

    def reconcile() -> None:
        # Holds whose request never reported back settle in full (section 4.2).
        while not stop.wait(RECONCILE_INTERVAL_S):
            try:
                reconcile_expired(store, log, clock())
            except Exception as exc:
                raise_alarm(Alarm("reconciler_failed", type(exc).__name__))

    threading.Thread(target=reconcile, name="reconciler", daemon=True).start()
    local = Local(router, keys, exporter, settings, stop, lock)
    atexit.register(local.close)
    return local
