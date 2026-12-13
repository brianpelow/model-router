"""The quickstart: a clean clone to a routed request and record, timed in CI.

Framework sections 10.4, 11.1 and 13 (batch 6), target D12. The timed run itself is the
`quickstart` job in CI, which uses Docker Compose; these tests check what it runs.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.requirement("DX-QUICKSTART")
def test_the_quickstart_is_timed_on_a_clean_clone_in_ci():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    job = workflow["jobs"]["quickstart"]
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "git clone" in runs and "scripts/quickstart.sh docker" in runs
    script = (ROOT / "scripts/quickstart.sh").read_text()
    assert 'TARGET_SECONDS="${QUICKSTART_TARGET_SECONDS:-900}"' in script
    assert '[ "$ELAPSED" -le "$TARGET_SECONDS" ]' in script


@pytest.mark.requirement("DX-QUICKSTART")
def test_the_quickstart_script_parses():
    subprocess.run(["bash", "-n", str(ROOT / "scripts/quickstart.sh")], check=True)


def test_the_image_runs_as_a_non_root_user_and_installs_from_the_lockfile():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "USER router" in dockerfile and "uv sync --locked" in dockerfile
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    ports = compose["services"]["router"]["ports"]
    assert all(p.startswith("127.0.0.1:") for p in ports)  # not exposed beyond the host
