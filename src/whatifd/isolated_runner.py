"""Network-disabled container runner using the existing stdio tool broker."""

from __future__ import annotations

import os
import re
import subprocess
from threading import Lock
from uuid import uuid4

from whatifd.contract import ReplayConfig, ReplayOutput, ToolCache, TraceInput
from whatifd.deadlines import Deadline
from whatifd.exec_runner import ExecRunner, ExecRunnerError, RunnerCleanupError

_IMAGE = re.compile(r"(?:[a-z0-9][a-z0-9./:_-]*@)?sha256:[a-f0-9]{64}", re.ASCII)
_DOCKER = ("docker", "--host=unix:///var/run/docker.sock")
_CLIENT_ENV = {"PATH": os.defpath, "LANG": "C.UTF-8"}


class IsolatedRunner:
    """Run each trace in a disposable, locally provisioned Docker container."""

    def __init__(self, image: str) -> None:
        if not _IMAGE.fullmatch(image):
            raise ValueError("An isolated runner requires an immutable SHA-256 image reference.")
        self._image = image
        self._active: tuple[str, ExecRunner] | None = None
        self._state_lock = Lock()
        self._replay_lock = Lock()

    def __call__(
        self,
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
        *,
        deadline: Deadline | None = None,
    ) -> ReplayOutput:
        if not self._replay_lock.acquire(blocking=False):
            raise ExecRunnerError("An isolated replay is already active.")
        try:
            name = f"whatifd-replay-{uuid4().hex}"
            argv = [
                *_DOCKER,
                "run",
                "--interactive",
                "--pull=never",
                "--name",
                name,
                "--network=none",
                "--ipc=none",
                "--read-only",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=65532:65532",
                "--pids-limit=64",
                "--memory=512m",
                "--memory-swap=512m",
                "--cpus=1",
                "--log-driver=none",
                "--env=HOME=/tmp",
                self._image,
            ]
            runner = ExecRunner(argv, env=_CLIENT_ENV)
            with self._state_lock:
                self._active = (name, runner)
            return runner(trace_input, config, tool_cache, deadline=deadline)
        finally:
            try:
                self.close()
            finally:
                self._replay_lock.release()

    def close(self) -> None:
        """Stop the attached client and remove this run's container."""
        with self._state_lock:
            active, self._active = self._active, None
        if active is None:
            return
        name, runner = active
        try:
            runner.close(force=True)
        finally:
            try:
                result = subprocess.run(
                    [*_DOCKER, "rm", "--force", "--volumes", name],
                    env=_CLIENT_ENV,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RunnerCleanupError("The isolated runner cleanup command failed.") from exc
            if result.returncode and b"No such container" not in result.stderr:
                raise RunnerCleanupError("Docker did not confirm removal of the isolated runner.")
