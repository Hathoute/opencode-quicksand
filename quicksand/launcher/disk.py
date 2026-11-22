"""Persistent QCOW2 base/init layer lifecycle."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from quicksand import Mount, NetworkMode, Sandbox

from .config import SandboxSettings
from .network import resolve_https_ipv4
from .util import mount_type, SMB_RELAY_PORT


@dataclass(frozen=True)
class ImagePaths:
    image: Path
    previous: Path
    next: Path


class DiskManager:
    def __init__(self, settings: SandboxSettings, configured_mounts: list[Mount]):
        self.settings = settings
        self.configured_mounts = configured_mounts
        name = settings.image_name
        self.paths = ImagePaths(
            image=settings.cache_dir / name,
            previous=settings.cache_dir / f".{name}.previous",
            next=settings.cache_dir / f".{name}.next",
        )

    def prepare_runtime(self) -> Path:
        self._recover_interrupted_update()
        if not self.paths.image.exists():
            raise RuntimeError(
                f"sandbox image is not initialized; run again with --init: {self.settings.image_name}"
            )
        try:
            self._validate_updated_save(self.paths.image)
        except ValueError as error:
            raise RuntimeError(
                f"sandbox image requires initialization with --init: {self.settings.image_name}"
            ) from error
        return self.paths.image

    async def initialize(self, init_mount_dir: Path) -> None:
        try:
            lifecycle = await self._stage_init_image()
            print(
                f"Sandbox image: {self.settings.image_name} "
                f"({lifecycle}; rebuilding overlays/1.qcow2)"
            )
            print(f"Init mount: {init_mount_dir} -> /mnt/init (not persisted automatically)")
            with tempfile.TemporaryDirectory(
                prefix=f"opencode-quicksand-{self.settings.image_name}-"
            ) as update_dir:
                update_workspace = Path(update_dir)
                update_name = "updated"
                async with Sandbox(
                    image=str(self.paths.next),
                    network_mode=NetworkMode.FULL,
                    cpus=self.settings.cpus,
                    memory=self.settings.memory,
                    disk_size=self.settings.disk_size,
                    mounts=[
                        Mount(str(init_mount_dir), "/mnt/init", type=mount_type()),
                        *self.configured_mounts,
                    ],
                ) as sandbox:
                    await self._run_init_script(sandbox, lifecycle)
                    print(
                        f"Capturing initialized delta: "
                        f"{self.settings.image_name}/overlays/1.qcow2"
                    )
                    await sandbox.save(update_name, workspace=update_workspace)
                qemu_img = self._qemu_img()
                self._install_init_delta(qemu_img, update_workspace / update_name)
                self._activate_updated_image()
            print(f"Sandbox image updated: {self.settings.image_name}")
        finally:
            self._remove_save(self.paths.next)
            if self.paths.image.exists():
                self._remove_save(self.paths.previous)
            elif self.paths.previous.exists() and not self.paths.image.exists():
                self.paths.previous.rename(self.paths.image)

    async def _stage_init_image(self) -> str:
        self._recover_interrupted_update()
        if self.paths.image.exists():
            self._stage_saved_base(self.paths.image)
            lifecycle = "update"
        else:
            lifecycle = "create"
            print(f"Creating base sandbox layer: {self.settings.image_name}/overlays/0.qcow2")
            with tempfile.TemporaryDirectory(
                prefix=f"opencode-quicksand-{self.settings.image_name}-base-"
            ) as base_dir:
                base_workspace = Path(base_dir)
                base_name = "base"
                async with Sandbox(
                    image=self.settings.base_image,
                    network_mode=NetworkMode.FULL,
                    cpus=self.settings.cpus,
                    memory=self.settings.memory,
                    disk_size=self.settings.disk_size,
                ) as sandbox:
                    await sandbox.save(base_name, workspace=base_workspace)
                self._stage_saved_base(base_workspace / base_name)

        self._create_empty_init_layer(self._qemu_img())
        return lifecycle

    async def _run_init_script(self, sandbox: Sandbox, lifecycle: str) -> None:
        print(f"Running {self.settings.init_script} ({lifecycle})...")
        https_addresses = resolve_https_ipv4(self.settings.firewall_allowed_https)
        variables = [
            f"SANDBOX_LIFECYCLE={shlex.quote(lifecycle)}",
            f"SANDBOX_IMAGE_TYPE={shlex.quote(self.settings.base_image)}",
            f"SANDBOX_IMAGE_TAG={shlex.quote(self.settings.image_tag)}",
            "SANDBOX_EXECUTION_USER=" + shlex.quote(json.dumps(self.settings.execution_user)),
            "SANDBOX_EXECUTION_GROUPS=" + shlex.quote(json.dumps(self.settings.execution_groups)),
            "SANDBOX_FIREWALL_ALLOWED_HTTPS_IPV4="
            + shlex.quote(" ".join(https_addresses)),
        ]
        if sys.platform == "win32":
            # The pinned SMB relay port; install-firewall.sh allowlists it in
            # the guest policy so boot-time CIFS mounts survive the firewall.
            variables.append(f"SANDBOX_SMB_RELAY_PORT={shlex.quote(str(SMB_RELAY_PORT))}")
        command = " ".join([*variables, "bash -s"])
        result = await sandbox.execute(
            command,
            # Windows checkouts with core.autocrlf give the script CRLF endings,
            # which guest bash rejects ("set: pipefail: invalid option name").
            stdin=self.settings.init_script.read_bytes().replace(b"\r\n", b"\n"),
            timeout=1800,
            on_stdout=lambda chunk: print(chunk, end="", flush=True),
            on_stderr=lambda chunk: print(chunk, file=sys.stderr, end="", flush=True),
        )
        if result.exit_code != 0:
            raise RuntimeError(f"sandbox.initScript failed with exit code {result.exit_code}")

    def _recover_interrupted_update(self) -> None:
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        if self.paths.image.exists():
            self._validate_source_save(self.paths.image)
            self._remove_save(self.paths.previous)
        elif self.paths.previous.exists():
            self._validate_source_save(self.paths.previous)
            print(f"Recovering interrupted image update: {self.settings.image_name}")
            self.paths.previous.rename(self.paths.image)
        self._remove_save(self.paths.next)

    def _stage_saved_base(self, base_path: Path) -> None:
        base_layer = base_path / "overlays" / "0.qcow2"
        if not base_layer.is_file():
            raise RuntimeError(f"sandbox base image has no 0.qcow2: {base_path}")

        self._remove_save(self.paths.next)
        next_overlays = self.paths.next / "overlays"
        next_overlays.mkdir(parents=True)
        self._stage_base_layer(base_layer, next_overlays / "0.qcow2")
        shutil.copy2(base_path / "manifest.json", self.paths.next / "manifest.json")

    def _create_empty_init_layer(self, qemu_img: Path) -> None:
        overlays = self.paths.next / "overlays"
        result = self._run_qemu_img(
            qemu_img,
            ["create", "-f", "qcow2", "-b", "0.qcow2", "-F", "qcow2", "1.qcow2"],
            cwd=overlays,
        )
        if result.returncode != 0:
            raise RuntimeError(f"failed to create initialized image layer: {result.stderr.strip()}")
        self._validate_updated_save(self.paths.next)

    def _install_init_delta(self, qemu_img: Path, update_path: Path) -> None:
        update_overlays = self._save_overlays(update_path)
        if len(update_overlays) != 1:
            raise RuntimeError(f"initialized image must contain one captured delta: {update_path}")

        next_overlays = self.paths.next / "overlays"
        next_base_layer = next_overlays / "0.qcow2"
        next_init_layer = next_overlays / "1.qcow2"
        next_init_layer_tmp = next_overlays / "1.qcow2.next"
        shutil.copy2(update_overlays[0], next_init_layer_tmp)

        # The captured overlay backed the empty layer 1, so repointing it
        # directly to layer 0 cannot expose data from a removed intermediate.
        result = self._run_qemu_img(
            qemu_img,
            [
                "rebase",
                "-u",
                "-f",
                "qcow2",
                "-b",
                next_base_layer.name,
                "-F",
                "qcow2",
                next_init_layer_tmp.name,
            ],
            cwd=next_overlays,
        )
        if result.returncode != 0:
            raise RuntimeError(f"failed to link initialized delta to base: {result.stderr.strip()}")

        os.replace(next_init_layer_tmp, next_init_layer)
        self._validate_updated_save(self.paths.next)
        result = self._run_qemu_img(qemu_img, ["check", next_init_layer.name], cwd=next_overlays)
        if result.returncode != 0:
            raise RuntimeError(f"initialized image layer failed validation: {result.stderr.strip()}")

        # Set the future absolute backing path before the atomic directory swap.
        final_base_layer = self.paths.image / "overlays" / "0.qcow2"
        result = self._run_qemu_img(
            qemu_img,
            [
                "rebase",
                "-u",
                "-f",
                "qcow2",
                "-b",
                str(final_base_layer),
                "-F",
                "qcow2",
                str(next_init_layer),
            ],
        )
        if result.returncode != 0:
            raise RuntimeError(f"failed to finalize initialized image backing: {result.stderr.strip()}")

    def _activate_updated_image(self) -> None:
        had_previous = self.paths.image.exists()
        if had_previous:
            self.paths.image.rename(self.paths.previous)
        try:
            self.paths.next.rename(self.paths.image)
            self._validate_updated_save(self.paths.image)
        except Exception:
            self._remove_save(self.paths.image)
            if had_previous and self.paths.previous.exists():
                self.paths.previous.rename(self.paths.image)
            raise
        self._remove_save(self.paths.previous)

    @staticmethod
    def _qemu_img() -> Path:
        from quicksand_core import get_runtime

        return get_runtime().qemu_img

    @staticmethod
    def _run_qemu_img(
        qemu_img: Path, arguments: list[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(qemu_img), *arguments],
            cwd=cwd,
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

    @staticmethod
    def _stage_base_layer(source: Path, destination: Path) -> None:
        try:
            os.link(source, destination)
        except OSError:
            shutil.copy2(source, destination)

    @staticmethod
    def _remove_save(path: Path) -> None:
        if path.exists():
            shutil.rmtree(path)

    @staticmethod
    def _save_overlays(path: Path) -> list[Path]:
        return sorted((path / "overlays").glob("*.qcow2"), key=lambda item: item.name)

    @classmethod
    def _validate_source_save(cls, path: Path) -> None:
        Sandbox.validate_save(path)
        layer_names = [layer.name for layer in cls._save_overlays(path)]
        if layer_names not in (["0.qcow2"], ["0.qcow2", "1.qcow2"]):
            raise ValueError(f"unexpected sandbox image layers in {path}: {layer_names}")

    @classmethod
    def _validate_updated_save(cls, path: Path) -> None:
        Sandbox.validate_save(path)
        layer_names = [layer.name for layer in cls._save_overlays(path)]
        if layer_names != ["0.qcow2", "1.qcow2"]:
            raise ValueError(f"updated sandbox image must contain 0.qcow2 and 1.qcow2: {path}")
