import io
import json
import os
import tarfile
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from gateway import policy
from gateway.wrapper import Gateway, GatewayError


def ci_bundle(sha):
    run = {"id": 471, "workflow_id": policy.WORKFLOW_ID, "path": policy.WORKFLOW_PATH,
           "event": "push", "head_branch": policy.BRANCH, "head_sha": sha,
           "head_repository": {"id": policy.REPO_ID, "full_name": "sbalani/amarvida-order-bridge"},
           "status": "completed", "conclusion": "success", "run_attempt": 1}
    check = {"id": 42, "head_sha": sha, "name": "test", "status": "completed",
             "conclusion": "success", "app": {"id": 15368},
             "details_url": "https://github.com/sbalani/amarvida-order-bridge/actions/runs/471/job/42"}
    job = {"id": 42, "check_run_url": "https://api.github.com/repos/sbalani/amarvida-order-bridge/check-runs/42",
           "head_sha": sha, "name": "test", "run_attempt": 1, "status": "completed", "conclusion": "success"}
    return {"check_runs": [check], "workflow_run": run, "workflow_runs": [run.copy()], "jobs": [job]}


class TestPolicy(unittest.TestCase):
    def test_exact_forced_commands(self):
        for value in policy.SIMPLE:
            self.assertEqual(policy.command(value), (value, None))
        sha = "a" * 40
        self.assertEqual(policy.command(f"release {sha}"), ("release", sha))
        self.assertEqual(policy.command(f"rollback {sha}"), ("rollback", sha))
        for value in ("", "shell", "docker ps", "release a", "release " + "A" * 40,
                      "release " + sha + " extra", "release  " + sha, "migrate;whoami",
                      "logs --tail=500", " health", "health\nstatus", "db-check /etc/passwd"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                policy.command(value)

    def test_only_api_image_can_change(self):
        document = {"services": {"api": {"image": "amarvida-pedido:" + "a" * 40,
            "networks": {"private": {"ipv4_address": "10.0.6.10"}},
            "environment": {"WORKER_ENABLED": "false", "MAIL_PREPARE_ENABLED": "false"}},
            "edge": {"image": "edge:unchanged"}},
            "networks": {"private": {"external": True, "name": "mailcheap-private"}}}
        changed = json.loads(policy.compose_image(json.dumps(document), "b" * 40))
        self.assertEqual(changed["services"]["api"]["image"], "amarvida-pedido:" + "b" * 40)
        changed["services"]["api"]["image"] = document["services"]["api"]["image"]
        self.assertEqual(changed, document)
        for bad in ({"privileged": True}, {"volumes": ["/var/run/docker.sock:/var/run/docker.sock"]},
                    {"ports": ["8080:8080"]}, {"network_mode": "host"}, {"user": "root"},
                    {"environment": {"WORKER_ENABLED": "true", "MAIL_PREPARE_ENABLED": "true"}},
                    {"networks": ["outside"]}, {"image": "other:latest"}):
            sample = json.loads(json.dumps(document))
            sample["services"]["api"].update(bad)
            with self.assertRaises(ValueError):
                policy.compose_image(json.dumps(sample), "b" * 40)
        on = json.loads(json.dumps(document))
        on["services"]["api"]["environment"]["WORKER_ENABLED"] = "true"
        self.assertEqual(json.loads(policy.compose_image(json.dumps(on), "b" * 40, "true"))["services"]["api"]["environment"],
                         on["services"]["api"]["environment"])
        with self.assertRaises(ValueError):
            policy.compose_image(json.dumps(on), "b" * 40, "false")
        extra = json.loads(json.dumps(document))
        extra["services"]["api"]["networks"]["edge"] = {}
        with self.assertRaises(ValueError):
            policy.compose_image(json.dumps(extra), "b" * 40)
        wrong_name = json.loads(json.dumps(document))
        wrong_name["networks"]["private"]["name"] = "other"
        with self.assertRaises(ValueError):
            policy.compose_image(json.dumps(wrong_name), "b" * 40)

    def test_archive_rejects_paths_symlinks_devices_and_size(self):
        def pack(name, kind=tarfile.REGTYPE, content=b"safe"):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w") as archive:
                member = tarfile.TarInfo(name)
                member.type = kind
                member.size = len(content) if kind == tarfile.REGTYPE else 0
                if kind == tarfile.SYMTYPE:
                    member.linkname = "/etc/passwd"
                archive.addfile(member, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
            return stream.getvalue()
        with tempfile.TemporaryDirectory() as root:
            for idx, (name, kind) in enumerate((("../../etc/passwd", tarfile.REGTYPE),
                    ("/opt/amarvida-pedido/evil", tarfile.REGTYPE),
                    ("order-web/link", tarfile.SYMTYPE),
                    ("order-web/device", tarfile.CHRTYPE),
                    ("outside/file", tarfile.REGTYPE))):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    policy.safe_archive(pack(name, kind), Path(root) / str(idx))
            destination = Path(root) / "valid"
            policy.safe_archive(pack("order-web/package.json"), destination)
            self.assertEqual((destination / "order-web/package.json").read_bytes(), b"safe")
            with self.assertRaises(ValueError):
                policy.safe_archive(pack("order-web/package.json"), destination)
            with self.assertRaises(ValueError):
                policy.safe_archive(b"x" * (policy.MAX_ARCHIVE + 1), Path(root) / "large")

    def test_native_ci_must_match_exact_sha_and_app(self):
        sha = "a" * 40
        policy.check_runs(ci_bundle(sha), sha)
        for change in ({"head_sha": "b" * 40}, {"conclusion": "failure"},
                       {"status": "queued"}, {"app": {"id": 1}}, {"name": "unrelated"}):
            data = ci_bundle(sha)
            data["check_runs"][0].update(change)
            with self.assertRaises(ValueError):
                policy.check_runs(data, sha)
        for change in ({"workflow_id": 1}, {"path": ".github/workflows/other.yml"},
                       {"event": "workflow_dispatch"}, {"head_branch": "other"},
                       {"conclusion": "failure"}, {"status": "in_progress"},
                       {"head_repository": {"id": 1}}, {"run_attempt": 2}):
            data = ci_bundle(sha)
            data["workflow_run"].update(change)
            with self.assertRaises(ValueError):
                policy.check_runs(data, sha)
        data = ci_bundle(sha)
        data["workflow_runs"].append({**data["workflow_run"], "id": 472, "conclusion": "failure"})
        with self.assertRaises(ValueError):
            policy.check_runs(data, sha)
        data = ci_bundle(sha)
        data["jobs"][0]["run_attempt"] = 0
        with self.assertRaises(ValueError):
            policy.check_runs(data, sha)
        data = ci_bundle(sha)
        data["check_runs"][0]["details_url"] = "https://github.com/sbalani/amarvida-order-bridge/actions/runs/999/job/42"
        with self.assertRaises(ValueError):
            policy.check_runs(data, sha)

    def test_logs_are_metadata_only(self):
        result = policy.redacted_log_counts("customer@example.invalid\nERROR password=secret\nWARNING token=secret")
        self.assertEqual(result, {"lines": 3, "errors": 1, "warnings": 1})
        self.assertNotIn("secret", json.dumps(result))


class TestGateway(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "app"
        self.base.mkdir(mode=0o700)
        (self.base / "config").mkdir(mode=0o700)
        (self.base / "releases").mkdir(mode=0o700)
        (self.base / "repo.git").mkdir(mode=0o700)
        self.old = "a" * 40
        self.new = "b" * 40
        self.compose = {"services": {"api": {"image": "amarvida-pedido:" + self.old,
            "networks": {"private": {"ipv4_address": "10.0.6.10"}},
            "environment": {"WORKER_ENABLED": "false", "MAIL_PREPARE_ENABLED": "false"}},
            "edge": {"image": "edge:untouched"}, "egress": {"image": "egress:untouched"}},
            "networks": {"private": {"external": True, "name": "mailcheap-private"}}}
        self.write("compose.json", json.dumps(self.compose))
        self.write("config/runtime.env", "WORKER_ENABLED=false\nMAIL_PREPARE_ENABLED=false\nMONGODB_URI=synthetic-secret\n")
        self.write("config/Dockerfile.approved", "FROM node:24-alpine\nUSER node\n")
        self.write("config/deploy-state.json", json.dumps({"active": self.old, "previous": None}))
        self.write("repo.git/config", "[remote \"origin\"]\n")
        self.commands = []
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            member = tarfile.TarInfo("order-web/package.json")
            member.size = 2
            tar.addfile(member, io.BytesIO(b"{}"))
        self.archive = archive.getvalue()

        def fake_runner(args, binary=False, timeout=None):
            self.commands.append(args)
            if binary:
                return self.archive
            if args[:2] == ["git", "--git-dir"]:
                if "config" in args:
                    return policy.REPO + "\n"
                if "rev-parse" in args:
                    return self.new + "\n"
            if args[:3] == ["docker", "image", "inspect"]:
                return "node\n"
            if "logs" in args:
                return "customer@example.invalid\nERROR password=secret\n"
            if args[-1] == "errors":
                return '{"status":"ok","counts":{"manual_reconcile":0,"retry":0}}'
            return "ok\n"

        self.gateway = Gateway(self.base, owner=os.getuid(), runner=fake_runner,
                               fetcher=ci_bundle)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value):
        path = self.base / name
        path.write_text(value)
        path.chmod(0o600)

    def test_metadata_commands_and_rejected_origins(self):
        self.assertEqual(self.gateway.run("status"), {"active": self.old, "previous": None})
        self.assertEqual(self.gateway.run("logs"), {"lines": 2, "errors": 1, "warnings": 0})
        self.assertEqual(self.gateway.run("errors")["counts"]["manual_reconcile"], 0)
        self.assertEqual(self.gateway.run("db-check"), {"status": "ok", "command": "db-check"})
        self.assertEqual(self.gateway.run("migrate"), {"status": "ok", "command": "migrate"})
        self.assertEqual(self.gateway.run("release-check"), {"status": "ok", "command": "release-check"})
        self.assertTrue(any(args[-1] == "bridge-check" for args in self.commands))
        with self.assertRaises(ValueError):
            self.gateway.run("docker ps")
        with self.assertRaises(GatewayError):
            self.gateway.run("rollback " + self.new)
        self.assertEqual(self.compose["services"]["edge"]["image"], "edge:untouched")

    def test_root_owned_path_and_flags_fail_closed(self):
        (self.base / "config/runtime.env").chmod(0o644)
        with self.assertRaises(GatewayError):
            self.gateway.run("health")
        (self.base / "config/runtime.env").chmod(0o600)
        self.write("config/runtime.env", "WORKER_ENABLED=true\nMAIL_PREPARE_ENABLED=false\n")
        with self.assertRaises(ValueError):
            self.gateway.run("health")  # compose remains false; mismatched flags fail closed
        self.compose["services"]["api"]["environment"]["WORKER_ENABLED"] = "true"
        self.write("compose.json", json.dumps(self.compose))
        self.assertEqual(self.gateway.run("health"), {"status": "ok", "command": "health"})
        self.assertEqual(self.gateway.run("release " + self.new)["status"], "ok")
        self.assertEqual(json.loads((self.base / "compose.json").read_text())["services"]["api"]["environment"]["WORKER_ENABLED"], "true")
        self.assertTrue(any("WORKER_ENABLED=false" in args for args in self.commands if args[:2] == ["docker", "run"]))
        self.write("config/runtime.env", "WORKER_ENABLED=false\nMAIL_PREPARE_ENABLED=false\n")
        (self.base / "config/runtime.env").unlink()
        (self.base / "config/runtime.env").symlink_to(self.base / "config/deploy-state.json")
        with self.assertRaises(GatewayError):
            self.gateway.run("health")

    def test_locked_state_is_fresh_not_cached_before_flock(self):
        @contextmanager
        def changed_before_lock_yields():
            updated = json.loads(json.dumps(self.compose))
            updated["services"]["api"]["image"] = "amarvida-pedido:" + self.new
            self.write("compose.json", json.dumps(updated))
            self.write("config/deploy-state.json", json.dumps({"active": self.new, "previous": self.old}))
            yield
        self.gateway._locked = changed_before_lock_yields
        self.assertEqual(self.gateway.run("status"), {"active": self.new, "previous": self.old})

    def test_ci_gate_and_compose_release_rollback(self):
        runner = self.gateway.runner
        def unpromoted(args, binary=False, timeout=None):
            if "rev-parse" in args and "18.0-production" in args[-1]:
                return self.old + "\n"
            return runner(args, binary=binary, timeout=timeout)
        self.gateway.runner = unpromoted
        with self.assertRaises(GatewayError):
            self.gateway.run("release " + self.new)
        self.gateway.runner = runner
        self.gateway.fetcher = lambda sha: {**ci_bundle(sha), "check_runs": []}
        with self.assertRaises(ValueError):
            self.gateway.run("release " + self.new)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.gateway.fetcher = ci_bundle
        self.assertEqual(self.gateway.run("release " + self.new)["status"], "ok")
        changed = json.loads((self.base / "compose.json").read_text())
        changed["services"]["api"]["image"] = self.compose["services"]["api"]["image"]
        self.assertEqual(changed, self.compose)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text()),
                         {"active": self.new, "previous": self.old})
        self.assertFalse((self.base / "releases" / self.new).exists())
        self.assertEqual(self.gateway.run("rollback " + self.old)["status"], "ok")
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.assertTrue(all(isinstance(args, list) and args[0] in ("git", "docker") for args in self.commands))

    def test_release_rejects_archive_link_without_promoting(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            member = tarfile.TarInfo("order-web/escape")
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
            tar.addfile(member)
        self.archive = archive.getvalue()
        with self.assertRaises(ValueError):
            self.gateway.run("release " + self.new)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.assertEqual(json.loads((self.base / "compose.json").read_text()), self.compose)
        self.assertFalse(any(args[:2] == ["docker", "build"] for args in self.commands))

    def test_candidate_migration_must_leave_old_image_db_compatible(self):
        runner = self.gateway.runner
        def incompatible_old(args, binary=False, timeout=None):
            if args[:2] == ["docker", "run"] and args[-1] == "db-check" and f"amarvida-pedido:{self.old}" in args:
                raise GatewayError("Previous app DB check failed")
            return runner(args, binary=binary, timeout=timeout)
        self.gateway.runner = incompatible_old
        with self.assertRaises(GatewayError):
            self.gateway.run("release " + self.new)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.assertEqual(json.loads((self.base / "compose.json").read_text()), self.compose)
        self.assertTrue(any(args[-1] == "migrate" for args in self.commands))
        self.assertFalse(any("up" in args for args in self.commands))
        self.gateway.runner = runner
        # A rollback likewise must pass current-DB compatibility before changing compose.
        self.gateway.run("release " + self.new)
        self.gateway.runner = incompatible_old
        count = len(self.commands)
        with self.assertRaises(GatewayError):
            self.gateway.run("rollback " + self.old)
        self.assertEqual(len([args for args in self.commands[count:] if "up" in args]), 0)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.new)

    def test_candidate_active_and_rollback_wait_only_for_bounded_startup(self):
        runner = self.gateway.runner
        ticks = [0.0]
        calls = {"candidate": 0, "active": 0}
        def fake_sleep(seconds):
            ticks[0] += seconds
        def transient(args, binary=False, timeout=None):
            candidate = args[:2] == ["docker", "exec"] and args[-1] == "release-check"
            active = args[:2] == ["docker", "compose"] and args[-1] == "release-check"
            if candidate or active:
                key = "candidate" if candidate else "active"
                calls[key] += 1
                if calls[key] <= 2:
                    raise GatewayError("Synthetic first-five-seconds readiness 503")
            return runner(args, binary=binary, timeout=timeout)
        self.gateway.runner = transient
        self.gateway.clock = lambda: ticks[0]
        self.gateway.sleep = fake_sleep
        self.gateway.run("release " + self.new)
        self.assertEqual(calls, {"candidate": 3, "active": 3})
        self.gateway.run("rollback " + self.old)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)

    def test_persistent_startup_failure_fails_within_45s_and_restores_code(self):
        runner = self.gateway.runner
        ticks = [0.0]
        def fake_sleep(seconds):
            ticks[0] += seconds
        def no_candidate(args, binary=False, timeout=None):
            if args[:2] == ["docker", "exec"] and args[-1] == "release-check":
                raise GatewayError("Synthetic candidate never ready")
            return runner(args, binary=binary, timeout=timeout)
        self.gateway.runner = no_candidate
        self.gateway.clock = lambda: ticks[0]
        self.gateway.sleep = fake_sleep
        with self.assertRaisesRegex(GatewayError, "within 45 seconds"):
            self.gateway.run("release " + self.new)
        self.assertEqual(ticks[0], 45.0)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.assertEqual(json.loads((self.base / "compose.json").read_text()), self.compose)

    def test_persistent_active_failure_does_not_claim_successful_restore(self):
        runner = self.gateway.runner
        ticks = [0.0]
        def no_active(args, binary=False, timeout=None):
            if args[:2] == ["docker", "compose"] and args[-1] == "release-check":
                raise GatewayError("Synthetic active app never ready")
            return runner(args, binary=binary, timeout=timeout)
        self.gateway.runner = no_active
        self.gateway.clock = lambda: ticks[0]
        self.gateway.sleep = lambda seconds: ticks.__setitem__(0, ticks[0] + seconds)
        with self.assertRaisesRegex(GatewayError, "operator intervention required"):
            self.gateway.run("release " + self.new)
        self.assertEqual(json.loads((self.base / "config/deploy-state.json").read_text())["active"], self.old)
        self.assertEqual(json.loads((self.base / "compose.json").read_text()), self.compose)
        self.assertEqual(ticks[0], 90.0)  # 45s promoted + 45s restore gate


if __name__ == "__main__":
    unittest.main()
