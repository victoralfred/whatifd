"""Synthetic verification of the OCI replay boundary."""

import os
import subprocess
from pathlib import Path

import pytest

from whatifd.adapters.protocols import RawTrace
from whatifd.adapters.stub import StubScorer
from whatifd.cli_pipeline import build_delta_fn
from whatifd.config import ChangeConfig
from whatifd.contract import ReplayConfig, ToolCache, TraceInput
from whatifd.replay.closure_errors import _ReplayStageError
from whatifd.runner_loader import RunnerLoadError, load_runner
from whatifd.types.sensitive import Sensitive


@pytest.mark.parametrize("target", ["python:never_import_for_isolated_run:run", "exec:echo"])
def test_isolated_mode_refuses_host_runner_lanes(target: str) -> None:
    with pytest.raises(RunnerLoadError, match="requires an isolated oci: runner"):
        load_runner(target, require_isolation=True)


@pytest.mark.parametrize("image", ["latest", "python:3.12", "--privileged", "/tmp/runner"])
def test_isolated_mode_requires_immutable_image(image: str) -> None:
    with pytest.raises(RunnerLoadError, match="immutable SHA-256"):
        load_runner(f"oci:{image}", require_isolation=True)


@pytest.mark.skipif(
    not os.environ.get("WHATIFD_TEST_OCI_BASE"),
    reason="set WHATIFD_TEST_OCI_BASE to a locally loaded Alpine-compatible image",
)
@pytest.mark.parametrize("stall", [False, True])
def test_disposable_runner_has_only_local_tool_capabilities(
    tmp_path: Path, monkeypatch, stall: bool
) -> None:
    image = os.environ["WHATIFD_TEST_OCI_BASE"]
    monkeypatch.setenv("WHATIFD_TEST_PARENT_CANARY", "parent-only")
    (tmp_path / "Dockerfile").write_text(
        f'FROM {image}\nCOPY probe.sh /probe.sh\nENTRYPOINT ["/bin/sh", "/probe.sh"]\n',
        encoding="utf-8",
    )
    finish = (
        "sleep 30\n"
        if stall
        else r"""request_id=$(printf '%s\n' "$request" | sed -n 's/.*"request_id":"\(r-[a-f0-9]*\)".*/\1/p')
test -n "$request_id"
printf '{"v":1,"type":"tool_lookup","request_id":"%s","lookup_id":"l-0","tool_name":"read","args":{}}\n' "$request_id"
read -r result
case "$result" in *recorded-only*) ;; *) exit 1 ;; esac
printf '{"v":1,"type":"replay_response","request_id":"%s","output":{"text":"confined"}}\n' "$request_id"
"""
    )
    (tmp_path / "probe.sh").write_text(
        """set -eu
test "$(id -u)" = 65532
test -z "${WHATIFD_TEST_PARENT_CANARY:-}"
test "$(ls /sys/class/net)" = lo
test ! -S /var/run/docker.sock
grep -q '^CapEff:[[:space:]]*0000000000000000' /proc/self/status
grep -q '^NoNewPrivs:[[:space:]]*1' /proc/self/status
! touch /blocked >/dev/null 2>&1
touch /tmp/scratch
echo '{"v":1,"type":"hello","protocol":"whatifd-exec/1"}'
read -r ack
read -r request
"""
        + finish,
        encoding="utf-8",
    )
    iid = tmp_path / "image-id"
    subprocess.run(
        ["docker", "build", "--network=none", "--pull=false", "--iidfile", str(iid), str(tmp_path)],
        check=True,
        timeout=100,
        capture_output=True,
    )
    image_id = iid.read_text().strip()
    try:
        loaded = load_runner(f"oci:{image_id}", require_isolation=True)
        if stall:
            replay = build_delta_fn(
                loaded_runner=loaded,
                scorer=StubScorer(),
                change=ChangeConfig(),
                replay_timeout_seconds=1.0,
            )
            with pytest.raises(_ReplayStageError) as failure:
                replay(
                    RawTrace(
                        trace_id="fixture",
                        cohort="baseline",
                        user_message=Sensitive("fixture", "user_content"),
                        original_response=Sensitive("original", "user_content"),
                    )
                )
            assert failure.value.replay_code == "runner_timeout"
        else:
            cache = ToolCache(cache={ToolCache._key("read", {}): "recorded-only"})
            result = loaded.callable_(TraceInput(user_message="fixture"), ReplayConfig(), cache)
            assert result.text == "confined"
    finally:
        subprocess.run(
            ["docker", "image", "rm", image_id], check=True, timeout=20, capture_output=True
        )
