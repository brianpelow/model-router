"""Import contract: the engine and meter perform no I/O (P1, P6, P7).

An AST check rather than a runtime one, so it holds for code paths no test
reaches. It rejects imports of I/O, network, clock, randomness, provider SDK and
web framework modules, calls that read the clock or open files, and imports of
the CLI or runtime layers.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "model_router"
PURE_MODULES = ["engine.py", "meter.py", "model.py", "explain.py"]
# lint is pure in behavior but validates with jsonschema, which reads no files itself.
LINT_ALLOWED = {"jsonschema"}

FORBIDDEN_IMPORTS = {
    "socket", "ssl", "http", "urllib", "requests", "httpx", "aiohttp",
    "boto3", "botocore", "fastapi", "starlette", "uvicorn",
    "openai", "anthropic",
    "random", "secrets", "uuid", "time",
    "os", "sys", "subprocess", "shutil", "pathlib", "io", "tempfile", "glob",
    "yaml", "json", "jsonschema", "logging", "importlib", "builtins", "ctypes",
}  # fmt: skip
FORBIDDEN_LOCAL = {"cli", "adapters", "server", "evidence", "runtime", "pipeline", "state", "sinks"}
FORBIDDEN_CALLS = {"now", "utcnow", "today", "time", "monotonic", "open", "input", "print",
                   "__import__", "import_module", "exec", "eval", "compile"}  # fmt: skip


def violations(path: Path, allowed: frozenset[str] = frozenset()) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in FORBIDDEN_IMPORTS - allowed:
                    found.append(f"{path.name}:{node.lineno} imports {alias.name}")
                if (
                    root == "model_router"
                    and alias.name.split(".")[1:2]
                    and (alias.name.split(".")[1] in FORBIDDEN_LOCAL)
                ):
                    found.append(f"{path.name}:{node.lineno} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            parts = module.split(".") if module else []
            if node.level == 0 and parts and parts[0] in FORBIDDEN_IMPORTS - allowed:
                found.append(f"{path.name}:{node.lineno} imports from {module}")
            local = []
            if node.level > 0:
                local = parts[:1] if parts else [a.name for a in node.names]
            elif parts[:1] == ["model_router"]:
                local = parts[1:2] if len(parts) > 1 else [a.name for a in node.names]
            for name in local:
                if name in FORBIDDEN_LOCAL - allowed:
                    found.append(f"{path.name}:{node.lineno} imports local {name}")
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in FORBIDDEN_CALLS:
                found.append(f"{path.name}:{node.lineno} calls {name}()")
    return found


@pytest.mark.requirement("P1", "P6", "P7")
@pytest.mark.parametrize("name", PURE_MODULES)
def test_pure_module_has_no_io(name):
    assert violations(SRC / name) == []


@pytest.mark.requirement("P1")
@pytest.mark.parametrize("name", ["evidence.py", "replay.py", "simulate.py", "cost_export.py"])
def test_record_modules_have_no_io_beyond_encoding(name):
    """Evidence, replay, simulate and export hash and encode JSON but read nothing."""
    # evidence is pure, so the other record modules may build on it; the engine may not.
    assert violations(SRC / name, frozenset({"json", "evidence"})) == []


@pytest.mark.requirement("P1")
def test_lint_module_has_no_io_beyond_schema_validation():
    assert violations(SRC / "lint.py", frozenset(LINT_ALLOWED)) == []


@pytest.mark.requirement("P1")
def test_contract_catches_a_violation(tmp_path):
    """The check must reject what it claims to reject (existence is not a property)."""
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import socket\nfrom datetime import datetime\nx = datetime.now()\nopen('f')\n"
        "from .cli import main\nfrom . import cli\nfrom model_router.cli import main\n"
        "import model_router.adapters\nimport importlib\nimportlib.import_module('os')\n"
        "__import__('os')\n"
    )
    found = violations(bad)
    assert len(found) == 10, found


@pytest.mark.requirement("P7")
def test_request_carries_no_prompt_content():
    from dataclasses import fields

    from model_router.model import Request

    names = {f.name for f in fields(Request)}
    assert names.isdisjoint({"messages", "prompt", "content", "body", "input"})
