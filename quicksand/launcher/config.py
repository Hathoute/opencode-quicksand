"""Sandbox launcher configuration loading and validation."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

PortMapping = tuple[str, int, str, int]
DirectoryMount = tuple[Path, str]
ExecutionID = int | str


@dataclass(frozen=True)
class SandboxSettings:
    base_image: str
    image_tag: str
    init_script: Path
    cache_dir: Path
    firewall_allowed_https: list[str]
    port_mappings: list[PortMapping]
    mounts: list[DirectoryMount]
    execution_user: ExecutionID
    execution_groups: list[ExecutionID]
    cpus: int
    memory: str
    disk_size: str
    enable_display: bool

    @property
    def image_name(self) -> str:
        return f"{self.base_image}-{self.image_tag}"


def load_config(file: Path) -> SandboxSettings:
    if not file.is_file():
        raise FileNotFoundError(f"config file not found: {file}")
    config = json.loads(_strip_trailing_commas(_strip_comments(file.read_text())))
    try:
        sandbox = config["sandbox"]
        image = sandbox.get("image", "ubuntu")
        image_tag = sandbox.get("imageTag", "default")
        cpus = sandbox.get("cpus", 1)
        memory = sandbox.get("memory", "512M")
        disk_size = sandbox.get("diskSize", "10G")
        enable_display = sandbox.get("enableDisplay", False)
        init_script = sandbox["initScript"]
        cache_dir = sandbox["cacheDir"]
        firewall_config = sandbox.get("firewall", {})
        execution_config = sandbox.get("execution", {})
        mount_config = sandbox.get("mounts", [])
        environment = sandbox.get("env", {})
        port_mapping = sandbox["portMapping"]
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError(f"invalid sandbox config in {file}: {error}") from error

    if not isinstance(image, str) or not image.strip():
        raise ValueError("sandbox.image must be a non-empty string")
    if not isinstance(image_tag, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", image_tag):
        raise ValueError(
            "sandbox.imageTag must start with an alphanumeric character and contain only "
            "letters, digits, '.', '_', or '-'"
        )
    if isinstance(cpus, bool) or not isinstance(cpus, int) or cpus < 1:
        raise ValueError("sandbox.cpus must be a positive integer")
    if not isinstance(memory, str) or not memory.strip():
        raise ValueError("sandbox.memory must be a non-empty string")
    if not isinstance(disk_size, str) or not disk_size.strip():
        raise ValueError("sandbox.diskSize must be a non-empty string")
    if not isinstance(enable_display, bool):
        raise ValueError("sandbox.enableDisplay must be a boolean")
    if not isinstance(init_script, str) or not init_script.strip():
        raise ValueError("sandbox.initScript must be a non-empty string")
    if not isinstance(cache_dir, str) or not cache_dir.strip():
        raise ValueError("sandbox.cacheDir must be a non-empty string")

    _validate_environment(environment)
    return SandboxSettings(
        base_image=image,
        image_tag=image_tag,
        init_script=_resolve(file.parent, init_script),
        cache_dir=_resolve(file.parent, cache_dir),
        firewall_allowed_https=_parse_firewall(firewall_config),
        port_mappings=_parse_port_mappings(port_mapping),
        mounts=_parse_mounts(mount_config, file.parent),
        execution_user=_parse_execution_user(execution_config),
        execution_groups=_parse_execution_groups(execution_config),
        cpus=cpus,
        memory=memory,
        disk_size=disk_size,
        enable_display=enable_display,
    )


def _validate_port(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 65_535:
        raise ValueError(f"{name} must be an integer between 1 and 65535")


def _parse_firewall(value: object) -> list[str]:
    if not isinstance(value, dict):
        raise ValueError("sandbox.firewall must be an object")
    allowed_https = value.get("allowed_https", [])
    if not isinstance(allowed_https, list):
        raise ValueError("sandbox.firewall.allowed_https must be an array of hostnames")

    hostnames: list[str] = []
    for index, value in enumerate(allowed_https):
        if not isinstance(value, str):
            raise ValueError(f"sandbox.firewall.allowed_https[{index}] must be a hostname string")
        hostname = value.rstrip(".").lower()
        labels = hostname.split(".")
        valid = (
            0 < len(hostname) <= 253
            and len(labels) >= 2
            and all(
                0 < len(label) <= 63
                and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) is not None
                for label in labels
            )
        )
        if not valid:
            raise ValueError(
                f"sandbox.firewall.allowed_https[{index}] is not a valid hostname: {value}"
            )
        if hostname not in hostnames:
            hostnames.append(hostname)
    return hostnames


def _parse_execution_user(value: object) -> ExecutionID:
    execution = _execution_object(value)
    user = _parse_execution_id(execution.get("user", "quicksand"), "sandbox.execution.user")
    if user in {0, "root"}:
        raise ValueError("sandbox.execution.user must not be root")
    return user


def _parse_execution_groups(value: object) -> list[ExecutionID]:
    execution = _execution_object(value)
    groups = execution.get("groups", ["quicksand", "podman"])
    if not isinstance(groups, list) or not groups:
        raise ValueError("sandbox.execution.groups must be a non-empty array")
    return [
        _parse_execution_id(group, f"sandbox.execution.groups[{index}]")
        for index, group in enumerate(groups)
    ]


def _execution_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("sandbox.execution must be an object")
    return value


def _parse_execution_id(value: object, name: str) -> ExecutionID:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer or POSIX name")
    if isinstance(value, int):
        if value < 0 or value > 2**31 - 1:
            raise ValueError(f"{name} integer must be between 0 and {2**31 - 1}")
        return value
    if isinstance(value, str) and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value):
        return value
    raise ValueError(f"{name} must be a non-negative integer or POSIX name")


def _parse_port_mappings(value: object) -> list[PortMapping]:
    if not isinstance(value, list):
        raise ValueError("sandbox.portMapping must be an array")
    mappings: list[PortMapping] = []
    for index, mapping in enumerate(value):
        if not isinstance(mapping, dict):
            raise ValueError(f"sandbox.portMapping[{index}] must be an object")
        try:
            source = _parse_endpoint(mapping["from"], f"sandbox.portMapping[{index}].from")
            destination = _parse_endpoint(mapping["to"], f"sandbox.portMapping[{index}].to")
        except KeyError as error:
            raise ValueError(f"invalid sandbox.portMapping[{index}]: missing {error}") from error
        mappings.append((*source, *destination))
    return mappings


def _parse_endpoint(value: object, name: str) -> tuple[str, int]:
    if not isinstance(value, str):
        raise ValueError(f"{name} must use Host(<port>) or Guest(<port>)")
    match = re.fullmatch(r"(Host|Guest)\(([0-9]+)\)", value)
    if not match:
        raise ValueError(f"{name} must use Host(<port>) or Guest(<port>)")
    port = int(match.group(2))
    _validate_port(port, name)
    return match.group(1), port


def _parse_mounts(value: object, base: Path) -> list[DirectoryMount]:
    if not isinstance(value, list):
        raise ValueError("sandbox.mounts must be an array")
    mounts: list[DirectoryMount] = []
    for index, mount in enumerate(value):
        if not isinstance(mount, dict):
            raise ValueError(f"sandbox.mounts[{index}] must be an object")
        try:
            host = mount["host"]
            guest = mount["guest"]
        except KeyError as error:
            raise ValueError(f"invalid sandbox.mounts[{index}]: missing {error}") from error
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"sandbox.mounts[{index}].host must be a non-empty string")
        if not isinstance(guest, str) or not guest.startswith("/"):
            raise ValueError(f"sandbox.mounts[{index}].guest must be an absolute guest path")
        if guest in {"/data", "/mnt/init"}:
            raise ValueError(f"sandbox.mounts[{index}].guest conflicts with reserved mount {guest}")
        mounts.append((_resolve(base, host), guest))
    return mounts


def _validate_environment(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("sandbox.env must be an object")
    for key, item in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"sandbox.env has invalid variable name: {key}")
        if not isinstance(item, str):
            raise ValueError(f"sandbox.env.{key} must be a string")


def _resolve(base: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def _strip_comments(text: str) -> str:
    output: list[str] = []
    index = 0
    quoted = False
    escaped = False
    while index < len(text):
        char = text[index]
        if quoted:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            index += 1
            continue
        if char == '"':
            quoted = True
            output.append(char)
            index += 1
            continue
        if text[index : index + 2] == "//":
            index += 2
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        if text[index : index + 2] == "/*":
            index += 2
            while index < len(text) and text[index : index + 2] != "*/":
                if text[index] == "\n":
                    output.append("\n")
                index += 1
            index += 2
            continue
        output.append(char)
        index += 1
    return "".join(output)


def _strip_trailing_commas(text: str) -> str:
    output: list[str] = []
    quoted = False
    escaped = False
    for index, char in enumerate(text):
        if quoted:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
            output.append(char)
            continue
        if char == "," and text[index + 1 :].lstrip().startswith(("}", "]")):
            continue
        output.append(char)
    return "".join(output)
