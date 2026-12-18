"""Syncs bot state with the GitHub `bot-state` branch for seamless Mac <-> Cloud handoff."""

import json
import logging
import os
from pathlib import Path
import subprocess
from typing import Dict, Optional, Tuple

log = logging.getLogger("telibot")


class StateSyncClient:
    """Fetches and force-pushes `state.json` on an orphan `bot-state` branch."""

    def __init__(
        self,
        repo_dir: Path,
        remote_url: str,
        deploy_key_path: Optional[Path] = None,
        branch: str = "bot-state",
        timeout: int = 15,
    ) -> None:
        self.repo_dir = repo_dir
        self.remote_url = remote_url
        self.deploy_key_path = deploy_key_path
        self.branch = branch
        self.timeout = timeout

    def _git_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if self.deploy_key_path and self.deploy_key_path.exists():
            known_hosts = self.repo_dir / "known_hosts"
            env["GIT_SSH_COMMAND"] = (
                f'ssh -i "{self.deploy_key_path}" '
                f'-o IdentitiesOnly=yes '
                f'-o StrictHostKeyChecking=accept-new '
                f'-o UserKnownHostsFile="{known_hosts}" '
                f'-o ConnectTimeout=10'
            )
        return env

    def _run_git(self, args: list, input_text: Optional[str] = None) -> str:
        proc = subprocess.run(
            ["/usr/bin/git", "-C", str(self.repo_dir), *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=self._git_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return proc.stdout.strip()

    def ensure_repo(self) -> None:
        first_init = not (self.repo_dir / "HEAD").exists()
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        if first_init:
            subprocess.run(
                ["/usr/bin/git", "init", "--bare", str(self.repo_dir)],
                check=True,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            self._run_git(["remote", "add", "origin", self.remote_url])
            self._run_git(["config", "user.name", "telibot-mac"])
            self._run_git(["config", "user.email", "telibot-mac@users.noreply.github.com"])
        else:
            existing = self._run_git(["remote", "get-url", "origin"])
            if existing != self.remote_url:
                self._run_git(["remote", "set-url", "origin", self.remote_url])

    def pull_state(self) -> Optional[Tuple[Dict[str, dict], Optional[str]]]:
        """Fetch latest `state.json` from `origin/<branch>`.

        Returns `(notified, mac_heartbeat_at)` if the branch exists, `None` if the remote
        branch does not exist yet, or raises on network/auth failure.
        """
        self.ensure_repo()
        try:
            self._run_git(["fetch", "origin", self.branch, "--depth=1"])
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "couldn't find remote ref" in msg or "remote ref does not exist" in msg:
                return None
            raise

        raw = self._run_git(["show", "FETCH_HEAD:state.json"])
        data = json.loads(raw)
        notified = data.get("notified")
        if not isinstance(notified, dict):
            notified = {}
        hb = data.get("mac_heartbeat_at")
        return notified, hb if isinstance(hb, str) else None

    def push_state(self, payload_text: str) -> bool:
        """Push `payload_text` as `state.json` in a single root commit on `origin/<branch>`."""
        try:
            self.ensure_repo()
            tmp_file = self.repo_dir / "state.json.stage"
            tmp_file.write_text(payload_text, encoding="utf-8")
            blob = self._run_git(["hash-object", "-w", str(tmp_file)])
            tree = self._run_git(["mktree"], input_text=f"100644 blob {blob}\tstate.json\n")
            commit = self._run_git(["commit-tree", tree, "-m", "Update ticket state [skip ci]"])
            self._run_git(["push", "-f", "origin", f"{commit}:refs/heads/{self.branch}"])
            return True
        except Exception as exc:
            log.warning("Could not push remote state to %s: %s", self.branch, exc)
            return False
