#!/usr/bin/env python3
"""Create and configure the account used by OpenCode's SSH driver."""

import grp
import json
import os
import pwd
import shutil
import subprocess
import time
from pathlib import Path


def run(*arguments: str, input: str | None = None) -> None:
    subprocess.run(
        arguments,
        input=input,
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )


def group_name(value: int | str) -> str:
    try:
        return grp.getgrgid(value).gr_name if isinstance(value, int) else grp.getgrnam(value).gr_name
    except KeyError:
        if isinstance(value, str):
            run("groupadd", value)
            return value
        name = f"quicksand-{value}"
        run("groupadd", "--gid", str(value), name)
        return name


def user_name(value: int | str, primary_group: str) -> str:
    try:
        name = pwd.getpwuid(value).pw_name if isinstance(value, int) else pwd.getpwnam(value).pw_name
    except KeyError:
        name = value if isinstance(value, str) else f"quicksand-{value}"
        arguments = ["useradd", "--create-home", "--shell", "/bin/bash", "--gid", primary_group]
        if isinstance(value, int):
            arguments.extend(["--uid", str(value)])
        elif value == "quicksand":
            source = Path("/data") if Path("/data").is_mount() else Path("/mnt/init")
            owner = source.stat().st_uid
            if owner > 0:
                arguments.extend(["--non-unique", "--uid", str(owner)])
        run(*arguments, name)

    if name == "root" or pwd.getpwnam(name).pw_uid == 0:
        raise SystemExit("sandbox.execution.user must not resolve to root")
    return name


def change_uid(username: str, uid: int) -> None:
    previous = pwd.getpwnam(username).pw_uid
    passwd = Path("/etc/passwd")
    lines = passwd.read_text().splitlines()
    changed = False
    output = []
    for line in lines:
        fields = line.split(":")
        if fields[0] == username:
            fields[2] = str(uid)
            line = ":".join(fields)
            changed = True
        output.append(line)
    if not changed:
        raise SystemExit(f"sandbox execution user disappeared: {username}")
    temporary = passwd.with_name(".passwd-opencode")
    temporary.write_text("\n".join(output) + "\n")
    os.chmod(temporary, 0o644)
    os.chown(temporary, 0, 0)
    os.replace(temporary, passwd)
    shutil.rmtree(f"/run/user/{previous}", ignore_errors=True)


user_value = json.loads(os.environ.get("SANDBOX_EXECUTION_USER", '"quicksand"'))
group_values = json.loads(os.environ.get("SANDBOX_EXECUTION_GROUPS", '["quicksand", "podman"]'))
if not isinstance(group_values, list) or not group_values:
    raise SystemExit("sandbox execution groups must be a non-empty array")

groups = [group_name(value) for value in group_values]
username = user_name(user_value, groups[0])

# The default account follows the host owner's numeric UID so virtio-9p
# access=client permits normal workspace writes on macOS and Linux. During
# initialization /mnt/init provides that host identity; normal boots use /data.
if user_value == "quicksand":
    source = next((path for path in (Path("/data"), Path("/mnt/init")) if path.is_mount()), None)
    owner = source.stat().st_uid if source else 0
    current = pwd.getpwnam(username).pw_uid
    if owner > 0 and owner != current:
        if os.environ.get("SANDBOX_LIFECYCLE") not in {"create", "update"}:
            raise SystemExit(
                "sandbox execution UID does not match the host mount owner; run with --init"
            )
        display = subprocess.run(
            ("systemctl", "show", "--property=Id", "--value", "display-manager"),
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        ).stdout.strip()
        if display:
            subprocess.run(
                ("systemctl", "mask", "--runtime", display),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
            subprocess.run(
                ("systemctl", "--no-block", "stop", display),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
            subprocess.run(
                ("systemctl", "kill", "--kill-whom=all", "--signal=KILL", display),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        subprocess.run(
            ("loginctl", "disable-linger", username),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        subprocess.run(
            ("loginctl", "terminate-user", username),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        for _ in range(20):
            processes = subprocess.run(
                ("pgrep", "-u", str(current)),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if processes.returncode != 0:
                break
            time.sleep(0.1)
        if processes.returncode == 0:
            subprocess.run(
                ("pkill", "--signal", "KILL", "--uid", str(current)),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            time.sleep(0.1)
        change_uid(username, owner)

run("usermod", "--gid", groups[0], "--groups", ",".join(groups[1:]), username)
account = pwd.getpwnam(username)
home = Path(account.pw_dir)
home.mkdir(parents=True, exist_ok=True)
# Do not recurse into host-backed 9p mounts under the home directory.
run(
    "find",
    str(home),
    "-xdev",
    "!",
    "-fstype",
    "9p",
    "-exec",
    "chown",
    f"{account.pw_uid}:{account.pw_gid}",
    "{}",
    "+",
)

run("passwd", "--lock", username)

subuid = Path("/etc/subuid").read_text() if Path("/etc/subuid").exists() else ""
subgid = Path("/etc/subgid").read_text() if Path("/etc/subgid").exists() else ""
if f"{username}:" not in subuid:
    run("usermod", "--add-subuids", "165536-231071", username)
if f"{username}:" not in subgid:
    run("usermod", "--add-subgids", "165536-231071", username)

run("loginctl", "enable-linger", username)
tmpfiles = Path("/etc/tmpfiles.d/opencode-execution-user.conf")
tmpfiles.write_text(f"d /run/user/{account.pw_uid} 0700 {username} {groups[0]} -\n")
run("systemd-tmpfiles", "--create", str(tmpfiles))
print(username)
