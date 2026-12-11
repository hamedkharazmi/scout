"""Linux filesystem boundary for Codex, separate from Scout data and credentials."""

import os
import platform
import shutil
from pathlib import Path

from .local import ScoutError, private_directory, private_file


class CodexIsolation:
    def __init__(self, executable: str, *, data_dir: Path | None = None):
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap:
            raise ScoutError("Install bubblewrap to run the Codex provider in isolation.")
        self.binary = native_binary(Path(executable))
        dedicated = os.environ.get("SCOUT_CODEX_HOME")
        self.dedicated = Path(dedicated).expanduser().resolve() if dedicated else None
        if self.dedicated is not None:
            for protected in (Path.cwd().resolve(), data_dir.resolve() if data_dir else None):
                if protected and (
                    self.dedicated.is_relative_to(protected) or protected.is_relative_to(self.dedicated)
                ):
                    raise ScoutError("SCOUT_CODEX_HOME must be a private directory separate from Scout and its data.")
            private_directory(self.dedicated)
        cache = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self.auth_file = (self.dedicated or cache) / "auth.json"
        private_file(self.auth_file)

    def command(self, directory: Path, args: list[str]):
        command = [
            self.bwrap, "--die-with-parent", "--unshare-user", "--unshare-pid",
            "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL",
            "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/home/scout",
            "--setenv", "CODEX_HOME", "/account", "--setenv", "LANG", "C.UTF-8",
            "--dir", "/home/scout", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr/bin", "/usr/bin", "--ro-bind", "/usr/lib", "/usr/lib",
            "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf", "--ro-bind-try", "/etc/hosts", "/etc/hosts",
            "--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs",
            "--ro-bind", str(self.binary), "/program/codex", "--bind", str(directory), "/work",
            "--chdir", "/work",
        ]
        command.extend(("--dir", "/account"))
        if self.auth_file.is_file():
            private_file(self.auth_file)
            command.extend(("--ro-bind", str(self.auth_file), "/account/auth.json"))
        return [*command, "--", "/program/codex", *args]


def native_binary(path: Path) -> Path:
    binary = path.resolve()
    if binary.suffix == ".js":
        target = {"x86_64": ("x64", "x86_64"), "aarch64": ("arm64", "aarch64")}.get(platform.machine())
        if target:
            package, architecture = target
            vendor = binary.parent.parent / "node_modules" / "@openai" / f"codex-linux-{package}" / "vendor"
            binary = vendor / f"{architecture}-unknown-linux-musl" / "bin" / "codex"
    try:
        with binary.open("rb") as executable:
            if executable.read(4) == b"\x7fELF" and os.access(binary, os.X_OK):
                return binary
    except OSError:
        pass
    raise ScoutError("Set SCOUT_CODEX_BIN to the native Codex executable, or install the supported npm package.")
