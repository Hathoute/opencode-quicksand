"""General launcher helpers shared by disk and runtime operations."""

import argparse
import socket
import subprocess
import sys
from pathlib import Path

from .config import PortMapping


def force_utf8_stdio() -> None:
    """Keep redirected guest output from failing on non-UTF-8 host consoles."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.jsonc")
    parser.add_argument("--init", action="store_true")
    return parser.parse_args()


def launcher_dir() -> Path:
    """Return the directory holding runtime SSH state and the launcher."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def validate_init_layout(script: Path) -> Path:
    if not script.is_file():
        raise FileNotFoundError(f"sandbox.initScript does not exist or is not a file: {script}")
    init_dir = script.parent / "init"
    if not init_dir.is_dir():
        raise FileNotFoundError(f"sandbox init mount does not exist or is not a directory: {init_dir}")
    return init_dir


def available_ssh_port(port_mappings: list[PortMapping], start: int = 52_222) -> int:
    configured = {
        source_port
        for source, source_port, _destination, _destination_port in port_mappings
        if source == "Host"
    }
    for port in range(start, 65_536):
        if port in configured:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
            try:
                candidate.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"no free loopback port available from {start} through 65535")


def ensure_keypair(key_path: Path) -> str:
    """Generate an ed25519 keypair once and return its public key line."""
    key_path.parent.mkdir(exist_ok=True)
    if not key_path.exists():
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", str(key_path)],
            check=True,
        )
    return key_path.with_suffix(".pub").read_text().strip()


def patch_frozen_qemu() -> None:
    """Avoid recursively launching the frozen executable as QEMU's reaper."""
    if not getattr(sys, "frozen", False):
        return
    from quicksand_core.qemu import process as qemu_process

    def start(self, command, env, console_log_path):
        if self._process is not None:
            raise RuntimeError("Process already started")
        self._command = list(command)
        self._console_log = console_log_path
        self._console_file = self._console_log.open("w")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._process = subprocess.Popen(
            command,
            stdout=self._console_file,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
        qemu_process.logger.debug("Started QEMU directly (frozen mode), PID %d", self._process.pid)

    qemu_process.VMProcessManager.start = start
    print("frozen mode: QEMU reaper wrapper disabled (direct spawn)")
