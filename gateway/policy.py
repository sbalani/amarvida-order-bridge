"""Pure, fail-closed rules for an operator-installed app-only forced command."""

import io
import json
import re
import tarfile
from pathlib import Path, PurePosixPath


APP = Path("/opt/amarvida-pedido")
REPO = "https://github.com/sbalani/amarvida-order-bridge.git"
BRANCH = "18.0"
PRODUCTION_BRANCH = "18.0-production"
IMAGE = "amarvida-pedido"
NETWORK = "mailcheap-private"
REPO_ID = 1482008293
WORKFLOW_ID = 439499774
WORKFLOW_PATH = ".github/workflows/test.yml"
SHA = re.compile(r"[0-9a-f]{40}\Z", re.ASCII)
SIMPLE = frozenset({"health", "status", "logs", "errors", "db-check", "migrate", "release-check"})
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_FILE = 4 * 1024 * 1024


def command(original):
    if not isinstance(original, str) or original != original.strip() or "\n" in original or "\r" in original:
        raise ValueError("Invalid forced command")
    if original in SIMPLE:
        return original, None
    match = re.fullmatch(r"(release|rollback) ([0-9a-f]{40})", original, re.ASCII)
    if not match:
        raise ValueError("Command not allowlisted")
    return match.group(1), match.group(2)


def safe_archive(data, destination):
    """Extract only fixed app source paths to a new root-owned staging directory."""
    if len(data) > MAX_ARCHIVE:
        raise ValueError("Archive too large")
    destination = Path(destination)
    if destination.exists():
        raise ValueError("Destination must not exist")
    destination.mkdir(mode=0o700)
    seen = set()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for index, member in enumerate(archive):
            if index >= 512 or member.size > MAX_FILE or not (member.isfile() or member.isdir()):
                raise ValueError("Unsafe archive member")
            name = member.name.rstrip("/")
            path = PurePosixPath(name)
            if (not name or name.startswith("/") or "\\" in name or
                    any(segment in ("", ".", "..") for segment in name.split("/")) or name in seen or
                    not (name == "order-web" or name.startswith("order-web/") or
                         name == "integration" or name == "integration/quotation-contract.js")):
                raise ValueError("Unsafe archive path")
            seen.add(name)
            total += member.size
            if total > MAX_ARCHIVE:
                raise ValueError("Archive contents too large")
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open("xb") as output:
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("Missing archive content")
                    data = source.read(MAX_FILE + 1)
                    if len(data) != member.size:
                        raise ValueError("Archive member length mismatch")
                    output.write(data)


def compose_image(source, sha, worker_flag=None):
    """Return a new compose document changing only services.api.image."""
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid commit SHA")
    data = json.loads(source)
    services = data.get("services", {})
    api = services.get("api")
    if (not isinstance(api, dict) or api.get("privileged") or api.get("volumes") or
            api.get("user") not in (None, "node") or api.get("ports") or api.get("devices") or
            api.get("cap_add") or api.get("network_mode") or api.get("pid")):
        raise ValueError("Unapproved app compose shape")
    api_networks = api.get("networks", {})
    if not isinstance(api_networks, (dict, list)) or len(api_networks) != 1:
        raise ValueError("Exactly one app-private network required")
    logical = next(iter(api_networks))
    network = data.get("networks", {}).get(logical)
    if not isinstance(network, dict) or network.get("external") is not True or network.get("name") != NETWORK:
        raise ValueError("Unapproved app network mapping")
    environment = api.get("environment")
    if isinstance(environment, list):
        values = {}
        for item in environment:
            if not isinstance(item, str) or "=" not in item:
                raise ValueError("Explicit off flags required in app compose")
            key, value = item.split("=", 1)
            if key in values:
                raise ValueError("Duplicate app compose environment key")
            values[key] = value
        environment = values
    if (not isinstance(environment, dict) or environment.get("WORKER_ENABLED") not in ("true", "false") or
            environment.get("MAIL_PREPARE_ENABLED") != "false"):
        raise ValueError("App worker must be explicit; mail remains off")
    if worker_flag is not None and environment["WORKER_ENABLED"] != worker_flag:
        raise ValueError("App runtime/compose worker flag mismatch")
    image = api.get("image", "")
    if not re.fullmatch(r"amarvida-pedido:[0-9a-f]{40}", image, re.ASCII):
        raise ValueError("Unapproved current app image")
    data["services"]["api"]["image"] = f"{IMAGE}:{sha}"
    return json.dumps(data, sort_keys=True, indent=2) + "\n"


def check_runs(payload, sha):
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid commit SHA")
    runs = payload.get("check_runs", [])
    run = payload.get("workflow_run", {})
    jobs = payload.get("jobs", [])
    workflow_runs = payload.get("workflow_runs", [])
    if (not isinstance(runs, list) or not isinstance(jobs, list) or
            not isinstance(workflow_runs, list) or not isinstance(run, dict) or
            len(runs) > 100 or len(jobs) > 100 or len(workflow_runs) > 100 or
            payload.get("truncated")):
        raise ValueError("Incomplete native CI evidence")
    if (run.get("head_sha") != sha or run.get("head_branch") != BRANCH or
            run.get("event") != "push" or run.get("workflow_id") != WORKFLOW_ID or
            run.get("path") != WORKFLOW_PATH or run.get("status") != "completed" or
            run.get("conclusion") != "success" or not isinstance(run.get("run_attempt"), int) or
            run["run_attempt"] < 1 or run.get("head_repository", {}).get("id") != REPO_ID or
            run.get("head_repository", {}).get("full_name") != "sbalani/amarvida-order-bridge"):
        raise ValueError("Incorrect native CI workflow/branch/repository")
    matching = [r for r in workflow_runs if r.get("head_sha") == sha]
    if not matching or not any(r.get("id") == run.get("id") for r in matching) or any(
        r.get("status") != "completed" or r.get("conclusion") != "success" or
        r.get("event") != "push" or r.get("head_branch") != BRANCH or
        r.get("workflow_id") != WORKFLOW_ID for r in matching
    ):
        raise ValueError("Active or failed native CI workflow")
    candidates = [r for r in runs if isinstance(r, dict) and
        r.get("head_sha") == sha and r.get("name") == "test" and
        r.get("status") == "completed" and r.get("conclusion") == "success" and
        r.get("app", {}).get("id") == 15368 and re.fullmatch(
            rf"https://github\.com/sbalani/amarvida-order-bridge/actions/runs/{run['id']}/job/[0-9]+",
            r.get("details_url", ""))]
    if not any(any(job.get("id") == check.get("id") and
        job.get("check_run_url") == f"https://api.github.com/repos/sbalani/amarvida-order-bridge/check-runs/{check['id']}" and
        job.get("head_sha") == sha and job.get("name") == "test" and
        job.get("run_attempt") == run["run_attempt"] and job.get("status") == "completed" and
        job.get("conclusion") == "success" for job in jobs) for check in candidates):
        raise ValueError("Native CI has not completed successfully for this SHA")


def redacted_log_counts(raw):
    lines = raw.splitlines()[-50:]
    return {"lines": len(lines),
            "errors": sum("error" in line.lower() for line in lines),
            "warnings": sum("warning" in line.lower() for line in lines)}
