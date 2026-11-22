"""Entrypoint for the persistent Quicksand sandbox launcher."""

import asyncio
from pathlib import Path

from quicksand import Mount

from launcher.config import load_config
from launcher.disk import DiskManager
from launcher.runtime import run_runtime
from launcher.util import (
    force_utf8_stdio,
    launcher_dir,
    mount_type,
    parse_arguments,
    patch_frozen_qemu,
    patch_windows_smb,
    validate_init_layout,
)


def main() -> None:
    force_utf8_stdio()
    arguments = parse_arguments()
    config_file = Path(arguments.config).expanduser().resolve()
    settings = load_config(config_file)
    workspace = Path.cwd().resolve()
    key_path = launcher_dir() / "ssh" / "quicksand_demo"
    configured_mounts = [Mount(str(host), guest, type=mount_type()) for host, guest in settings.mounts]
    for host, _guest in settings.mounts:
        host.mkdir(parents=True, exist_ok=True)

    patch_frozen_qemu()
    patch_windows_smb()
    disk = DiskManager(settings, configured_mounts)
    if arguments.init:
        init_mount_dir = validate_init_layout(settings.init_script)
        asyncio.run(disk.initialize(init_mount_dir))
        return

    image_path = disk.prepare_runtime()
    asyncio.run(run_runtime(settings, image_path, workspace, configured_mounts, key_path))


if __name__ == "__main__":
    main()
