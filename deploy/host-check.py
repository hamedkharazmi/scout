"""Read-only Ubuntu deployment inventory and an optional inference-free Codex check."""

import argparse
import asyncio
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path


def command(*args):
    if not shutil.which(args[0]):
        return {"status": "unavailable"}
    try:
        response = subprocess.run(args, text=True, capture_output=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "failed"}
    lines = response.stdout.splitlines()
    return {"status": "ok", "value": lines[0]} if response.returncode == 0 and lines else {"status": "failed"}


def proc_value(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def namespace_probe():
    if os.geteuid() == 0:
        return "requires the unprivileged deployment account"
    executable = shutil.which("bwrap")
    if not executable:
        return "bubblewrap unavailable"
    try:
        result = subprocess.run([
            executable, "--die-with-parent", "--unshare-user", "--unshare-pid",
            "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            "--proc", "/proc", "--dev", "/dev", "--", "/usr/bin/true",
        ], capture_output=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "probe failed"
    return "passed" if result.returncode == 0 else "namespace or mount denied"


def inventory():
    release = next((line.partition("=")[2].strip('"') for line in (proc_value("/etc/os-release") or "").splitlines()
                    if line.startswith("PRETTY_NAME=")), None)
    meminfo = (proc_value("/proc/meminfo") or "").splitlines()
    memory = {}
    for line in meminfo:
        label, _, value = line.partition(":")
        if label in {"MemTotal", "MemAvailable", "SwapTotal"}:
            memory[label + "_MiB"] = int(value.split()[0]) // 1024
    disks = {}
    for target in ("/", "/opt", "/var/lib"):
        usage = shutil.disk_usage(target)
        disks[target] = {"free_MiB": usage.free // 1048576, "filesystem": command("findmnt", "-T", target, "-no", "FSTYPE")}
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE check_fts USING fts5(content)")
            fts5 = True
        except sqlite3.OperationalError:
            fts5 = False
    return {
        "os": release, "machine": platform.machine(), "kernel": platform.release(),
        "cpu_available": len(os.sched_getaffinity(0)), "memory": memory, "disks": disks,
        "python": platform.python_version(), "python_meets_requirement": sys.version_info >= (3, 12),
        "sqlite": sqlite3.sqlite_version, "sqlite_fts5": fts5,
        "node": command("node", "--version"), "npm": command("npm", "--version"),
        "codex": command(os.environ.get("SCOUT_CODEX_BIN") or "codex", "--version"),
        "bubblewrap": command("bwrap", "--version"), "systemd": command("systemctl", "--version"),
        "user_namespaces_max": proc_value("/proc/sys/user/max_user_namespaces"),
        "unprivileged_userns_clone": proc_value("/proc/sys/kernel/unprivileged_userns_clone"),
        "apparmor_userns_restriction": proc_value("/proc/sys/kernel/apparmor_restrict_unprivileged_userns"),
        "namespace_probe": namespace_probe(),
    }


def check_codex():
    from scout.codex_provider import CodexProvider
    from scout.local import ScoutError
    from scout.providers import ProviderError

    if os.geteuid() == 0:
        print("Run this check as the unprivileged Scout service account.", file=sys.stderr)
        return 1
    namespace = namespace_probe()
    if namespace != "passed":
        print(f"Scout Bubblewrap startup check failed. {namespace}.", file=sys.stderr)
        return 1
    try:
        provider = CodexProvider(data_dir=Path(os.environ.get("SCOUT_DATA_DIR", "data")))
        asyncio.run(provider.verify_installation())
    except (ScoutError, ProviderError) as error:
        print(f"Scout Codex startup check failed. {error}", file=sys.stderr)
        return 1
    print("Scout Codex isolation, pinned version and ChatGPT sign-in passed. No inference requested.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true", help="verify the installed Scout Codex sandbox")
    args = parser.parse_args()
    if args.codex:
        return check_codex()
    print(json.dumps(inventory(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
