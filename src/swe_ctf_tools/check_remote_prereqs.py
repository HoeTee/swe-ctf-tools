#!/usr/bin/env python3
import argparse
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "configs" / "build-image.yaml"
SSH_OPTIONS = ["-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]


def load_config(path: Path) -> dict:
    if yaml is None:
        raise SystemExit("PyYAML is required: python -m pip install pyyaml")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def ssh(host: str, command: str) -> subprocess.CompletedProcess[str]:
    return run(["ssh", *SSH_OPTIONS, host, command])


def local_check(name: str, cmd: list[str] | None = None, path: str | None = None) -> bool:
    print(f"== {name} ==")
    if path is not None:
        ok = Path(path).is_dir()
        print("workdir ok" if ok else f"missing workdir: {path}")
        return ok
    assert cmd is not None
    proc = run(cmd)
    print(proc.stdout.strip())
    return proc.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = parser.parse_args()

    cfg = load_config(Path(args.config).resolve())
    remote = cfg["remote"]
    mode = str(remote.get("mode", "ssh")).lower()
    workdir = remote["workdir"]

    if mode == "local":
        failed = False
        failed |= not local_check("workdir", path=workdir)
        failed |= not local_check("docker", ["docker", "version", "--format", "{{.Server.Version}}"])
        failed |= not local_check("docker-info", ["docker", "info"])
        return 1 if failed else 0

    if mode != "ssh":
        raise RuntimeError("remote.mode must be either ssh or local")
    host = remote["host"]

    checks = [
        ("ssh", "printf 'ssh ok\\n'"),
        ("workdir", f"test -d {workdir!r} && printf 'workdir ok\\n'"),
        ("docker", "command -v docker && docker version --format '{{.Server.Version}}'"),
        ("docker-info", "docker info >/dev/null && printf 'docker info ok\\n'"),
    ]

    failed = False
    for name, command in checks:
        proc = ssh(host, command)
        print(f"== {name} ==")
        print(proc.stdout.strip())
        if proc.returncode != 0:
            failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
