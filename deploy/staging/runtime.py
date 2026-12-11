"""Run approved previews in a container with a staging-only profile."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
import zipfile


NETWORK = "edging-hub-preview"
BRIDGE = "eh-preview"
SUBNET = "172.30.250.0/28"
GATEWAY = "172.30.250.1"
PREVIEW_ADDRESS = "172.30.250.2"
UID = 10000
STAGE_LIMIT = 2 * 1024**3
WHEEL_LIMIT = 256 * 1024**2
BUILDER = "edging-hub-preview-builder"
CONTROL = Path(__file__).resolve().parent


def run_arguments(image, profile, lock, *, name, revision, live=False, public_origin=None,
                  migration=False):
    command = [
        "docker", "run", "--name", name, "--user", f"{UID}:{UID}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
        "--pids-limit", "128", "--memory", "768m", "--memory-swap", "768m", "--cpus", "1.5",
        "--log-driver", "local", "--log-opt", "max-size=5m", "--log-opt", "max-file=2",
        "--mount", f"type=bind,src={profile},dst=/data",
        "--env", f"PULL_CD_REVISION={revision}",
        "--network", NETWORK if live else "none",
    ]
    if lock is not None:
        command += ["--mount", f"type=bind,src={lock},dst=/data/.game-start.lock"]
    if live:
        command += ["--ip", PREVIEW_ADDRESS]
    if migration:
        return command + ["--rm", "--entrypoint", "/opt/preview/runtime/bin/python", image,
                          "/opt/preview/adapter.py", "migrate", "/opt/preview", "/data"]
    if public_origin is not None:
        command += ["--env", f"EDGING_HUB_PUBLIC_ORIGIN={public_origin}"]
    return command + [image, "--bind", "0.0.0.0", "--trusted-proxy", GATEWAY,
                      "--no-browser", "--data-dir", "/data", "--port", "8764"]


def copy_profile(source, target):
    """The stopped container supplied these names, so never follow symlinks."""
    total = 0
    exclude = {"media-cache", "dialog-catalog.json", ".game-start.lock"}
    for folder, dirs, files in os.walk(source, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(folder) / name
            if name in exclude:
                if name in dirs:
                    dirs.remove(name)
                continue
            mode = path.lstat()
            if path.is_symlink() or not (stat.S_ISDIR(mode.st_mode) or stat.S_ISREG(mode.st_mode)):
                raise ValueError("unsupported entry in stopped staging profile")
            if stat.S_ISREG(mode.st_mode):
                total += mode.st_size
                if total > STAGE_LIMIT:
                    raise ValueError("staging profile exceeds its snapshot limit")
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(*exclude))


def own_profile(path):
    for folder, dirs, files in os.walk(path, followlinks=False):
        os.chown(folder, UID, UID, follow_symlinks=False)
        for name in [*dirs, *files]:
            os.chown(Path(folder) / name, UID, UID, follow_symlinks=False)


def build_image(payload, image, base_image, adapter):
    # The build context consists only of the trusted recipe and sealed wheels.
    wheels = list((payload / "install-inputs").iterdir())
    if not wheels or any(not p.is_file() or p.suffix != ".whl" for p in wheels):
        raise ValueError("the staging installer must contain only wheel files")
    expanded = 0
    file_count = 0
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            entries = archive.infolist()
            expanded += sum(entry.file_size for entry in entries)
            file_count += len(entries)
            if expanded > WHEEL_LIMIT or file_count > 20000:
                raise ValueError("unpacked staging wheels exceed the build limit")
    clear_builder()
    subprocess.run(["docker", "buildx", "create", "--name", BUILDER, "--driver", "docker-container",
                    "--driver-opt", "memory=1g,cpu-quota=150000"], check=True, timeout=30)
    try:
        with TemporaryDirectory(prefix="image-", dir=payload.parent) as temp:
            context = Path(temp)
            shutil.copyfile(CONTROL / "Containerfile", context / "Containerfile")
            shutil.copyfile(adapter, context / "adapter.py")
            shutil.copytree(payload / "install-inputs", context / "install-inputs")
            subprocess.run(["docker", "buildx", "build", "--builder", BUILDER, "--load",
                            "--tag", image, "--file", str(context / "Containerfile"),
                            "--build-arg", f"PYTHON_IMAGE={base_image}", str(context)], check=True, timeout=360)
    finally:
        clear_builder()


def clear_builder():
    previous = subprocess.run(["docker", "buildx", "inspect", BUILDER], capture_output=True, timeout=15)
    if previous.returncode == 0:
        subprocess.run(["docker", "buildx", "rm", "--force", BUILDER], check=True, timeout=30)


def migrate_profile(image, profile):
    # Migration imports code from the PR and therefore has the same mounts and restrictions as the preview.
    name = "edging-hub-preview-migration"
    command = run_arguments(image, profile, None, name=name, revision="", migration=True)
    clear_container(name)
    try:
        subprocess.run(command, check=True, timeout=90)
    finally:
        clear_container(name)


def clear_container(name):
    result = subprocess.run(["docker", "container", "inspect", name], capture_output=True, timeout=8)
    if result.returncode == 0:
        subprocess.run(["docker", "rm", "--force", name], stdout=subprocess.PIPE, check=True, timeout=30)


def ensure_network():
    """Install isolation before admitting a container on the dedicated bridge."""
    table = "edging_hub_preview"
    prior = subprocess.run(["nft", "list", "table", "inet", table], capture_output=True)
    replace = f"delete table inet {table}\n" if prior.returncode == 0 else ""
    rules = (CONTROL / "isolation.nft").read_text(encoding="utf-8")
    subprocess.run(["nft", "-f", "-"], input=replace + rules, text=True, check=True)
    previous = subprocess.run(["docker", "network", "inspect", NETWORK], capture_output=True, text=True)
    if previous.returncode:
        subprocess.run(["docker", "network", "create", "--driver", "bridge", "--subnet", SUBNET,
                        "--gateway", GATEWAY, "--opt", f"com.docker.network.bridge.name={BRIDGE}",
                        "--opt", "com.docker.network.bridge.enable_icc=false", NETWORK], check=True)
        return
    network, = json.loads(previous.stdout)
    options = network["Options"]
    subnet, = network["IPAM"]["Config"]
    if (network["Driver"] != "bridge" or network["EnableIPv6"] or subnet.get("Subnet") != SUBNET
            or subnet.get("Gateway") != GATEWAY or options.get("com.docker.network.bridge.name") != BRIDGE
            or options.get("com.docker.network.bridge.enable_icc") != "false"):
        raise ValueError("the existing staging network has unexpected settings")
