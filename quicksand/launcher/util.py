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


def mount_type() -> str:
    """Virtio-9p where supported; CIFS on Windows.

    Bundled Linux/macOS QEMU builds include virtfs, and virtio-9p avoids the
    SMB share-enumeration wedge. The Windows QEMU wheel ships without fsdev
    support (`-fsdev ...: fsdev support is disabled`), so any 9p mount aborts
    QEMU at startup with exit code 1; those mounts must ride the SMB relay.
    """
    return "cifs" if sys.platform == "win32" else "9p"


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


SMB_RELAY_PORT = 42445


def patch_windows_smb() -> None:
    """Make Quicksand's Windows SMB path work under the init-time firewall.

    Two Windows-only adjustments, both no-ops on POSIX hosts (whose mounts use
    guestfwd or virtio-9p):

    1. Pin the SMB relay to SMB_RELAY_PORT. The server normally binds an
       ephemeral loopback port, which the static init-time nftables policy
       cannot allowlist; CIFS mounts then fail with `mount error(115)` because
       the policy drops guest -> 10.0.2.2:<port>. A fixed port lets
       install-firewall.sh accept that traffic.
    2. Append `noperm` to the CIFS options. Without unix extensions the kernel
       maps every mounted file to root:root 0755, so the execution user cannot
       write the workspace; `noperm` hands access control to the SMB share.

    Mirrors QuicksandSMBTCPServer.start internals of quicksand-core 0.14.1
    (same monkeypatch approach as patch_frozen_qemu).
    """
    if sys.platform != "win32":
        return
    import socket
    import threading

    from quicksand_core import _types
    from quicksand_core.host import smb as smb_host

    original_cifs_opts = _types.MountOptions.__dict__["cifs_opts"].__func__

    def cifs_opts(username: str, password: str) -> str:
        return f"{original_cifs_opts(username, password)},noperm"

    _types.MountOptions.cifs_opts = staticmethod(cifs_opts)

    original_start = smb_host._ConfigBackedSMBServer.start

    def start(self) -> None:
        original_start(self)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", SMB_RELAY_PORT))
        except OSError as error:
            listener.close()
            raise RuntimeError(
                f"SMB relay port {SMB_RELAY_PORT} is unavailable; free it or change "
                "quicksand.launcher.util.SMB_RELAY_PORT"
            ) from error
        listener.listen(8)
        self._port_value = listener.getsockname()[1]
        self._server_sock = listener
        self._stopping.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, args=(listener,), name="quicksand-smb-accept", daemon=True
        )
        self._accept_thread.start()
        smb_host.logger.info(
            "QuicksandSMBTCPServer listening on 127.0.0.1:%d (config=%s)",
            self._port_value,
            self._config_path,
        )

    smb_host.QuicksandSMBTCPServer.start = start
    print(f"SMB relay pinned to 127.0.0.1:{SMB_RELAY_PORT} (Windows)")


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
