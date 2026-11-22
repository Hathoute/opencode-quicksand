"""Long-running sandbox VM, mounts, SSH, and display handling."""

import atexit
import asyncio
import json
import secrets
import shlex
import string
from pathlib import Path

from quicksand import Forward, Guest, Host, Mount, NetworkMode, Sandbox

from .config import SandboxSettings
from .mcp import MCP_HOST, MCP_PORT, start_mcp_server
from .util import available_ssh_port, ensure_keypair, mount_type


async def run_runtime(
    settings: SandboxSettings,
    image_path: Path,
    workspace: Path,
    configured_mounts: list[Mount],
    key_path: Path,
) -> None:
    public_key = ensure_keypair(key_path)
    ssh_host_port = available_ssh_port(settings.port_mappings)
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    ssh_port_path = settings.cache_dir / "ssh-port"
    ssh_user_path = settings.cache_dir / "ssh-user"
    vnc_port_path = settings.cache_dir / "vnc-port"
    screenshot_path = settings.cache_dir / "desktop.png"
    ssh_port_path.write_text(f"{ssh_host_port}\n")
    atexit.register(ssh_port_path.unlink, missing_ok=True)
    ssh_user_path.unlink(missing_ok=True)
    atexit.register(ssh_user_path.unlink, missing_ok=True)
    vnc_port_path.unlink(missing_ok=True)
    atexit.register(vnc_port_path.unlink, missing_ok=True)
    forwards = [
        Forward(
            Host(source_port) if source == "Host" else Guest(source_port),
            Host(destination_port) if destination == "Host" else Guest(destination_port),
        )
        for source, source_port, destination, destination_port in settings.port_mappings
    ]
    print(f"Starting runtime from sandbox image: {settings.image_name}")

    try:
        async with Sandbox(
            image=str(image_path),
            network_mode=NetworkMode.FULL,
            cpus=settings.cpus,
            memory=settings.memory,
            disk_size=settings.disk_size,
            enable_display=settings.enable_display,
            mounts=[Mount(str(workspace), "/data", type=mount_type()), *configured_mounts],
            port_forwards=[
                Forward(Host(ssh_host_port), Guest(22)),
                *forwards,
            ],
        ) as sandbox:
            print(f"SSH keypair: {key_path} (+ .pub)")
            if sandbox.vnc_port is not None:
                vnc_port_path.write_text(f"{sandbox.vnc_port}\n")
                await asyncio.sleep(2)
                await sandbox.screenshot(screenshot_path)

            host_entry_count = sum(1 for _ in workspace.iterdir())
            result = await sandbox.execute(
                "python3 -c 'import os; print(len(os.listdir(\"/data\")))'"
            )
            guest_output = result.stdout.strip()
            guest_entry_count = int(guest_output) if guest_output.isdigit() else None
            mount_ok = result.exit_code == 0 and guest_entry_count == host_entry_count
            print(
                f"Mount check  ({mount_type()} {workspace} as /data): "
                f"{'OK' if mount_ok else 'FAILED'} "
                f"(host={host_entry_count}, guest={guest_entry_count})"
            )

            root_key = await sandbox.execute(
                "mkdir -p /root/.ssh && cat > /root/.ssh/authorized_keys && "
                "chmod 700 /root/.ssh && chmod 600 /root/.ssh/authorized_keys",
                stdin=public_key + "\n",
                timeout=30,
            )
            if root_key.exit_code != 0:
                raise RuntimeError(f"failed to install root SSH key: {root_key.stderr or root_key.stdout}")

            execution_env = " ".join(
                [
                    "SANDBOX_EXECUTION_USER=" + shlex.quote(json.dumps(settings.execution_user)),
                    "SANDBOX_EXECUTION_GROUPS=" + shlex.quote(json.dumps(settings.execution_groups)),
                ]
            )
            configured = await sandbox.execute(
                f"{execution_env} /usr/local/sbin/opencode-configure-execution",
                timeout=30,
            )
            if configured.exit_code != 0:
                raise RuntimeError(
                    "failed to configure sandbox.execution; run with --init first: "
                    + (configured.stderr or configured.stdout)
                )
            execution_user = configured.stdout.strip().splitlines()[-1]
            git_config = await sandbox.execute(
                "git config --global core.preloadIndex false",
                user=execution_user,
                timeout=30,
            )
            if git_config.exit_code != 0:
                raise RuntimeError(
                    f"failed to configure Git for virtio-9p: {git_config.stderr or git_config.stdout}"
                )
            alphabet = string.ascii_letters + string.digits
            execution_password = "".join(secrets.choice(alphabet) for _ in range(20))
            root_password = "".join(secrets.choice(alphabet) for _ in range(20))
            passwords = await sandbox.execute(
                "chpasswd",
                stdin=f"{execution_user}:{execution_password}\nroot:{root_password}\n",
                timeout=30,
            )
            if passwords.exit_code != 0:
                raise RuntimeError(
                    f"failed to set randomized SSH passwords: {passwords.stderr or passwords.stdout}"
                )
            user_key = await sandbox.execute(
                "mkdir -p ~/.ssh && cat > ~/.ssh/authorized_keys && "
                "chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys",
                user=execution_user,
                stdin=public_key + "\n",
                timeout=30,
            )
            if user_key.exit_code != 0:
                raise RuntimeError(f"failed to install execution SSH key: {user_key.stderr or user_key.stdout}")
            ssh_user_path.write_text(f"{execution_user}\n")
            mcp_server = await start_mcp_server(sandbox, settings)

            print()
            print("Sandbox is ready:")
            print(f"  SSH (key):  ssh -i {key_path} -p {ssh_host_port} {execution_user}@127.0.0.1")
            print(
                f"  SSH (pw):   ssh -p {ssh_host_port} {execution_user}@127.0.0.1"
                f"          (password: {execution_password})"
            )
            print(
                f"  SSH debug:  ssh -p {ssh_host_port} root@127.0.0.1"
                f"          (password: {root_password})"
            )
            print(f"  Mount:      host {workspace} -> guest /data")
            print(f"  MCP:        http://{MCP_HOST}:{MCP_PORT}/mcp")
            print(f"  Port rule:  Host({ssh_host_port}) -> Guest(22) (automatic SSH)")
            if sandbox.vnc_port is not None:
                print(f"  Desktop VNC: vnc://127.0.0.1:{sandbox.vnc_port}")
                print(f"  Screenshot:  {screenshot_path}")
            for source, source_port, destination, destination_port in settings.port_mappings:
                print(f"  Port rule:  {source}({source_port}) -> {destination}({destination_port})")

            try:
                try:
                    await asyncio.to_thread(input, "Press Enter to stop the sandbox...")
                except EOFError:
                    print("(non-interactive: holding sandbox open for 5 minutes)")
                    await asyncio.sleep(300)
            finally:
                await mcp_server.close()
    finally:
        ssh_port_path.unlink(missing_ok=True)
        ssh_user_path.unlink(missing_ok=True)
        vnc_port_path.unlink(missing_ok=True)
