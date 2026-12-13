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

FORBIDDEN_IMPORTS = {
    "socket", "ssl", "http", "urllib", "requests", "httpx", "aiohttp",
    "boto3", "botocore", "fastapi", "starlette", "uvicorn",
    "openai", "anthropic",
    "random", "secrets", "uuid", "time",
    "os", "sys", "subprocess", "shutil", "pathlib", "io", "tempfile", "glob",
    "yaml", "json", "jsonschema", "logging",
}  # fmt: skip
FORBIDDEN_LOCAL = {"cli", "adapters", "server", "evidence", "runtime"}
FORBIDDEN_CALLS = {"now", "utcnow", "today", "time", "monotonic", "open", "input", "print"}


def violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_IMPORTS:
                    found.append(f"{path.name}:{node.lineno} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0 and module.split(".")[0] in FORBIDDEN_IMPORTS:
                found.append(f"{path.name}:{node.lineno} imports from {module}")
            if node.level > 0 and module.split(".")[0] in FORBIDDEN_LOCAL:
                found.append(f"{path.name}:{node.lineno} imports local {module}")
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
def test_contract_catches_a_violation(tmp_path):
    """The check must reject what it claims to reject (existence is not a property)."""
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import socket\nfrom datetime import datetime\nx = datetime.now()\nopen('f')\n"
        "from .cli import main\n"
    )
    found = violations(bad)
    assert len(found) == 4, found


@pytest.mark.requirement("P7")
def test_request_carries_no_prompt_content():
    from dataclasses import fields

    from model_router.model import Request

    names = {f.name for f in fields(Request)}
    assert names.isdisjoint({"messages", "prompt", "content", "body", "input"})
