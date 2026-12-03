#!/usr/bin/env python3
"""REVIEW ONLY: operator installs root-owned as an app-only SSH forced command.

Never install or invoke this wrapper against a live host from the workspace.
It accepts *only* SSH_ORIGINAL_COMMAND; no caller path, shell or Docker args.
"""

import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

if __package__ in (None, ""):
    # Operator copies root-owned gateway package under this fixed app config dir.
    # SSH cannot supply PYTHONPATH or choose a module path.
    sys.path.insert(0, "/opt/amarvida-pedido/config")
from gateway import policy


ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


class GatewayError(Exception):
    pass


class Gateway:
    def __init__(self, base=policy.APP, owner=0, runner=None, fetcher=None, clock=None, sleep=None):
        # Production main() supplies only the fixed APP and UID 0. Synthetic
        # tests inject an isolated fixture and fake runner; SSH cannot do so.
        self.base = Path(base)
        self.owner = owner
        self.runner = runner or self._execute
        self.fetcher = fetcher or self._fetch_checks
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.compose = self.base / "compose.json"
        self.runtime = self.base / "config/runtime.env"
        self.template = self.base / "config/Dockerfile.approved"
        self.cache = self.base / "repo.git"
        self.state = self.base / "config/deploy-state.json"
        self.lock = self.base / "config/deploy.lock"
        self.history = self.base / "config/history.jsonl"
        self.releases = self.base / "releases"

    @staticmethod
    def _execute(args, binary=False, limit=policy.MAX_ARCHIVE, timeout=60):
        if binary:
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  stdin=subprocess.DEVNULL, env=ENV, cwd="/") as process:
                result = process.stdout.read(limit + 1)
                if len(result) > limit:
                    process.kill()
                    process.wait()
                    raise GatewayError("App archive exceeds limit")
                if process.wait(timeout=45) != 0:
                    raise GatewayError("App command failed")
                return result
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, env=ENV, cwd="/", timeout=timeout, check=False)
        if result.returncode or len(result.stdout) > 8192:
            raise GatewayError("App command failed")
        return result.stdout.decode("utf-8", "strict")

    @staticmethod
    def _fetch_checks(sha):
        root = "https://api.github.com/repos/sbalani/amarvida-order-bridge"
        def get(url):
            request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                           "User-Agent": "amarvida-app-gateway"})
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise GatewayError("CI response exceeds limit")
            return json.loads(raw)
        checks = get(f"{root}/commits/{sha}/check-runs?per_page=100")
        workflow = get(f"{root}/actions/workflows/{policy.WORKFLOW_ID}/runs?head_sha={sha}&branch={policy.BRANCH}&event=push&per_page=100")
        runs = workflow.get("workflow_runs", [])
        if checks.get("total_count", 101) > 100 or workflow.get("total_count", 101) > 100 or not runs:
            raise GatewayError("Incomplete native CI runs")
        # Only the most recent source-branch run may authorize promotion.
        run_id = max(r["id"] for r in runs)
        current = get(f"{root}/actions/runs/{run_id}")
        attempt = current.get("run_attempt")
        if not isinstance(attempt, int) or attempt < 1:
            raise GatewayError("Incomplete native CI attempt")
        jobs = get(f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        if jobs.get("total_count", 101) > 100:
            raise GatewayError("Incomplete native CI jobs")
        return {"check_runs": checks["check_runs"], "workflow_run": current,
                "workflow_runs": runs, "jobs": jobs["jobs"]}

    def _owned(self, path, directory=False):
        info = path.lstat()  # rejects missing files, never follows symlinks
        if info.st_uid != self.owner or info.st_mode & 0o022 or not (
            stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
        ):
            raise GatewayError("App path ownership/type/mode invalid")
        return path

    def _base_paths(self):
        for path in (self.base, self.base / "config", self.releases, self.cache):
            self._owned(path, directory=True)

    def _layout(self):
        self._base_paths()
        for path in (self.compose, self.runtime, self.template, self.cache / "config", self.state):
            self._owned(path)
        if (self.runtime.stat().st_mode & 0o077) or (self.state.stat().st_mode & 0o077):
            raise GatewayError("Runtime secrets and deploy state must be mode 0600")
        worker_flag = self._flags()
        compose = json.loads(self.compose.read_text())
        active = json.loads(self.state.read_text())
        if not policy.SHA.fullmatch(active.get("active", "")):
            raise GatewayError("Current app SHA missing")
        policy.compose_image(json.dumps(compose), active["active"], worker_flag)
        if compose["services"]["api"]["image"] != f"{policy.IMAGE}:{active['active']}":
            raise GatewayError("Compose image differs from active state")
        return active

    def _flags(self):
        flags = {}
        for line in self.runtime.read_text().splitlines():
            if line.startswith(("WORKER_ENABLED=", "MAIL_PREPARE_ENABLED=")):
                key, value = line.split("=", 1)
                if key in flags:
                    raise GatewayError("Duplicate app mail/worker flag")
                flags[key] = value
        if flags.get("WORKER_ENABLED") not in ("true", "false") or flags.get("MAIL_PREPARE_ENABLED") != "false":
            raise GatewayError("Worker flag must be explicit; mail must remain off")
        return flags["WORKER_ENABLED"]

    @contextmanager
    def _locked(self):
        fd = os.open(self.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if info.st_uid != self.owner or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise GatewayError("App lock ownership invalid")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _compose_cmd(self, *args):
        return ["docker", "compose", "-f", str(self.compose), *args]

    def _run_app(self, command, image=None):
        if image is None:
            return self.runner(self._compose_cmd("exec", "-T", "api", "node", "order-web/ops.js", command))
        return self.runner(["docker", "run", "--rm", "--network", policy.NETWORK,
                            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                            "--env-file", str(self.runtime), "-e", "WORKER_ENABLED=false",
                            "-e", "MAIL_PREPARE_ENABLED=false", image,
                            "node", "order-web/ops.js", command])

    def _ready(self, args):
        """Bound transient startup only; errors still fail closed after 45s."""
        deadline = self.clock() + 45
        while True:
            try:
                return self.runner(args, timeout=min(10, max(0.1, deadline - self.clock())))
            except Exception as exc:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise GatewayError("App readiness failed within 45 seconds") from exc
                self.sleep(min(2, remaining))

    def _git(self, *args, binary=False):
        return self.runner(["git", "--git-dir", str(self.cache), *args], binary=binary)

    def _upstream(self, sha):
        remote = self._git("config", "--get", "remote.origin.url").strip()
        if remote != policy.REPO:
            raise GatewayError("App repository remote mismatch")
        self._git("fetch", "--no-tags", "--depth=1", "origin",
                  f"refs/heads/{policy.BRANCH}:refs/remotes/origin/{policy.BRANCH}")
        if self._git("rev-parse", f"refs/remotes/origin/{policy.BRANCH}^{{commit}}").strip() != sha:
            raise GatewayError("Requested SHA is not public 18.0 HEAD")
        # Operator fast-forwards the protected promotion branch in GitHub UI.
        # This gateway never creates/pushes a branch or bypasses GitHub access.
        self._git("fetch", "--no-tags", "--depth=1", "origin",
                  f"refs/heads/{policy.PRODUCTION_BRANCH}:refs/remotes/origin/{policy.PRODUCTION_BRANCH}")
        if self._git("rev-parse", f"refs/remotes/origin/{policy.PRODUCTION_BRANCH}^{{commit}}").strip() != sha:
            raise GatewayError("Requested SHA is not approved production branch HEAD")
        policy.check_runs(self.fetcher(sha), sha)

    def _image(self, sha):
        return f"{policy.IMAGE}:{sha}"

    def _compatible_image(self, sha, check_db=False):
        image = self._image(sha)
        if self.runner(["docker", "image", "inspect", "--format", "{{.Config.User}}", image]).strip() != "node":
            raise GatewayError("Non-root app image missing")
        self._run_app("bridge-check", image)
        if check_db:
            self._run_app("db-check", image)

    def _atomic(self, target, content):
        with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, prefix=".app-staged-",
                                         encoding="utf-8", delete=False) as output:
            name = output.name
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)

    def _record(self, state, event):
        self._atomic(self.state, json.dumps(state, sort_keys=True) + "\n")
        fd = os.open(self.history, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            if os.fstat(fd).st_uid != self.owner or os.fstat(fd).st_mode & 0o077:
                raise GatewayError("App history ownership invalid")
            os.write(fd, (json.dumps(event, sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)

    def _promote(self, sha, previous, action="release"):
        original = self.compose.read_text()
        self._atomic(self.compose, policy.compose_image(original, sha, self._flags()))
        try:
            self.runner(self._compose_cmd("up", "-d", "--no-deps", "api"))
            self._ready(self._compose_cmd("exec", "-T", "api", "node", "order-web/ops.js", "bridge-check"))
            self._ready(self._compose_cmd("exec", "-T", "api", "node", "order-web/ops.js", "release-check"))
        except Exception:
            self._atomic(self.compose, original)
            self.runner(self._compose_cmd("up", "-d", "--no-deps", "api"))
            try:
                self._ready(self._compose_cmd("exec", "-T", "api", "node", "order-web/ops.js", "release-check"))
            except Exception as exc:
                raise GatewayError("Promotion and restore readiness failed; operator intervention required") from exc
            raise GatewayError("Promotion failed; compatible app code restored, DB unchanged")
        self._record({"active": sha, "previous": previous},
                     {"action": action, "active": sha, "previous": previous})

    def _release(self, sha, state):
        self._upstream(sha)
        old_sha = state["active"]
        self._compatible_image(old_sha)  # safe rollback must be possible first
        archive = self._git("archive", "--format=tar", sha, "order-web", "integration/quotation-contract.js", binary=True)
        stage = self.releases / sha
        try:
            policy.safe_archive(archive, stage)
            image = self._image(sha)
            self.runner(["docker", "build", "--file", str(self.template), "--tag", image, str(stage)])
            self._compatible_image(sha)
            self._run_app("migrate", image)  # additive indexes/ledger, no rollback of data
            self._compatible_image(old_sha, check_db=True)  # migration must not strand rollback
            # Candidate has no host ports, bind mounts, Docker socket or mail/worker.
            candidate = "amarvida-candidate-" + sha[:12]
            self.runner(["docker", "run", "-d", "--name", candidate, "--network", policy.NETWORK,
                         "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                         "--env-file", str(self.runtime), "-e", "WORKER_ENABLED=false",
                         "-e", "MAIL_PREPARE_ENABLED=false", "-e", "BIND=0.0.0.0",
                         "-e", "APP_URL=http://127.0.0.1:8080", image])
            try:
                self._ready(["docker", "exec", candidate, "node", "order-web/ops.js", "release-check"])
            finally:
                self.runner(["docker", "rm", "-f", candidate])
            self._promote(sha, old_sha)
        finally:
            # Never follow links; only this gateway's new root-owned staging dir.
            if stage.exists() and stage.is_dir() and not stage.is_symlink():
                shutil.rmtree(stage)

    def run(self, original):
        action, sha = policy.command(original)
        self._base_paths()  # own the directory before opening its lock file
        with self._locked():
            state = self._layout()  # compose/state read only under the lock
            if action == "release":
                if sha == state["active"]:
                    raise GatewayError("Already active")
                self._release(sha, state)
            elif action == "rollback":
                if state.get("previous") != sha or not policy.SHA.fullmatch(sha):
                    raise GatewayError("Only previous deployed app SHA may roll back")
                self._compatible_image(sha, check_db=True)
                self._promote(sha, state["active"], "rollback")
            elif action in ("health", "db-check", "migrate", "release-check"):
                self._run_app(action)
                if action == "release-check":
                    self._run_app("bridge-check")
            elif action == "errors":
                # The app CLI returns counts, never UUIDs, addresses or credentials.
                return json.loads(self._run_app("errors"))
            elif action == "logs":
                raw = self.runner(self._compose_cmd("logs", "--no-color", "--tail=50", "api"))
                return policy.redacted_log_counts(raw)
            elif action == "status":
                return {"active": state["active"], "previous": state.get("previous")}
            return {"status": "ok", "command": action}


def main():
    if os.geteuid() != 0 or len(sys.argv) != 1:
        raise GatewayError("Fixed root-owned forced-command entry only")
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    result = Gateway().run(original)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(json.dumps({"status": "denied"}))
        sys.exit(1)
