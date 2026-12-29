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
        host = self.binary.with_name("codex-code-mode-host")
        if not is_native_executable(host):
            raise ScoutError("The supported Codex installation needs an executable codex-code-mode-host beside the native codex binary.")
        self.host = host.resolve()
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

    def command(self, directory: Path, args: list[str], *, image_dir: Path | None = None):
        return self._command(directory, args, False, image_dir=image_dir)

    def auth_refresh_command(self,directory: Path,args: list[str]):
        if self.dedicated is None:
            raise ScoutError("A dedicated Codex sign-in directory is required for automatic refresh.")
        private_directory(self.dedicated)
        private_file(self.auth_file)
        return self._command(directory,args,True)

    def _command(self,directory: Path,args: list[str],refresh_auth: bool, *, image_dir: Path | None = None):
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
            "--ro-bind", str(self.binary), "/program/codex",
            "--ro-bind", str(self.host), "/program/codex-code-mode-host",
            "--bind", str(directory), "/work",
            "--chdir", "/work",
        ]
        if refresh_auth:
            # Only the trusted account refresh RPC gets a writable dedicated sign-in directory.
            command.extend(("--bind",str(self.dedicated),"/account"))
        else:
            command.extend(("--dir", "/account"))
            if self.auth_file.is_file():
                private_file(self.auth_file)
                command.extend(("--ro-bind", str(self.auth_file), "/account/auth.json"))
            if image_dir is not None:
                command.extend(("--bind", str(image_dir), "/account/generated_images"))
        return [*command, "--", "/program/codex", *args]


def native_binary(path: Path) -> Path:
    binary = path.resolve()
    if binary.suffix == ".js":
        target = {"x86_64": ("x64", "x86_64"), "aarch64": ("arm64", "aarch64")}.get(platform.machine())
        if target:
            package, architecture = target
            relative = Path("node_modules", "@openai", f"codex-linux-{package}", "vendor",
                            f"{architecture}-unknown-linux-musl", "bin", "codex")
            # npm and pnpm can nest the platform package or hoist it to an ancestor.
            for parent in binary.parents:
                candidate = (parent / relative).resolve()
                if is_native_executable(candidate):
                    return candidate
    if is_native_executable(binary):
        return binary
    raise ScoutError("Set SCOUT_CODEX_BIN to the native Codex executable, or install the supported npm package.")


def is_native_executable(path):
    try:
        if path.is_file() and os.access(path, os.X_OK):
            with path.open("rb") as executable:
                return executable.read(4) == b"\x7fELF"
    except OSError:
        pass
    return False
