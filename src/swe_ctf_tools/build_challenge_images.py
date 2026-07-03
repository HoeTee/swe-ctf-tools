#!/usr/bin/env python3
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None


PROJECT_ROOT = Path(__file__).resolve().parents[2]
ASSET_ENTRY = PROJECT_ROOT / "entry-template"
DEFAULT_CONFIG = PROJECT_ROOT / "configs" / "build-image.yaml"
DEFAULT_LOCAL_CONFIG = DEFAULT_CONFIG
SSH_OPTIONS = ["-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
SSH_STDIN_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
SCP_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]


def load_config(path: Path) -> dict:
    if yaml is None:
        raise SystemExit("PyYAML is required: python -m pip install pyyaml")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def run(
    cmd: list[str], check: bool = False, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{proc.stdout}")
    return proc


def ssh(
    host: str, command: str, check: bool = False
) -> subprocess.CompletedProcess[str]:
    return run(["ssh", *SSH_OPTIONS, host, command], check=check)


def ssh_with_stdin(
    host: str, command: str, input_text: str, check: bool = False
) -> subprocess.CompletedProcess[str]:
    return run(
        ["ssh", *SSH_STDIN_OPTIONS, host, command], check=check, input_text=input_text
    )


def scp_dir_to_remote(local_dir: Path, host: str, remote_dir: str) -> None:
    run(["scp", *SCP_OPTIONS, "-r", str(local_dir), f"{host}:{remote_dir}"], check=True)


def scp_file_to_remote(local_file: Path, host: str, remote_file: str) -> None:
    run(["scp", *SCP_OPTIONS, str(local_file), f"{host}:{remote_file}"], check=True)


def qnum(n: int) -> str:
    return f"{n:02d}"


def render(template: str, n: int, repository: str | None = None) -> str:
    value = template.replace("{nn}", qnum(n)).replace("{n}", str(n))
    if repository is not None:
        value = value.replace("{repository}", repository)
    return value


def remote_read_json(host: str, path: str) -> dict:
    proc = ssh(host, f"cat {shlex.quote(path)}", check=True)
    return json.loads(proc.stdout)


def remote_path_exists(host: str, path: str) -> bool:
    return ssh(host, f"test -e {shlex.quote(path)}").returncode == 0


class BuildTarget:
    def __init__(self, cfg: dict):
        remote = cfg["remote"]
        self.mode = str(remote.get("mode", "ssh")).lower()
        self.host = remote.get("host")
        self.workdir = str(remote["workdir"]).rstrip("/\\")
        if self.mode not in {"ssh", "local"}:
            raise RuntimeError("remote.mode must be either ssh or local")
        if self.mode == "ssh" and not self.host:
            raise RuntimeError("remote.host is required when remote.mode is ssh")

    def path(self, *parts: str) -> str:
        if self.mode == "local":
            return str(Path(self.workdir, *parts))
        return "/".join([self.workdir, *parts])

    def exists(self, path: str) -> bool:
        if self.mode == "local":
            return Path(path).exists()
        return remote_path_exists(self.host, path)

    def mkdir_static(self, challenge_dir: str) -> None:
        if self.mode == "local":
            Path(challenge_dir, "static").mkdir(parents=True, exist_ok=True)
            return
        ssh(self.host, f"mkdir -p {shlex.quote(challenge_dir)}/static", check=True)

    def ensure_dir(self, path: str) -> None:
        if self.mode == "local":
            if not Path(path).is_dir():
                raise RuntimeError(f"{path} does not exist")
            return
        ssh(self.host, f"test -d {shlex.quote(path)}", check=True)

    def remove_tree(self, path: str) -> None:
        if self.mode == "local":
            target = Path(path)
            if target.exists():
                shutil.rmtree(target)
            return
        ssh(self.host, f"rm -rf {shlex.quote(path)}", check=True)

    def read_json(self, path: str) -> dict:
        if self.mode == "local":
            return json.loads(Path(path).read_text(encoding="utf-8"))
        return remote_read_json(self.host, path)

    def write_json(self, path: str, value: dict) -> None:
        if self.mode == "local":
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return
        temp_metadata = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".json", delete=False
            ) as fh:
                temp_metadata = Path(fh.name)
                json.dump(value, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            scp_file_to_remote(temp_metadata, self.host, path)
        finally:
            if temp_metadata is not None:
                temp_metadata.unlink(missing_ok=True)

    def copy_file(self, local_file: Path, path: str) -> None:
        if self.mode == "local":
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_file, target)
            return
        scp_file_to_remote(local_file, self.host, path)

    def ensure_dir_and_metadata(self, challenge_dir: str, metadata_path: str) -> None:
        if self.mode == "local":
            if not Path(challenge_dir).is_dir():
                raise RuntimeError(f"{challenge_dir} does not exist")
            if not Path(metadata_path).is_file():
                raise RuntimeError(f"{metadata_path} does not exist")
            return
        ssh(self.host, f"test -d {shlex.quote(challenge_dir)}", check=True)
        ssh(self.host, f"test -f {shlex.quote(metadata_path)}", check=True)

    def run_shell(
        self, command: str, cwd: str | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        if self.mode == "local":
            proc = subprocess.run(
                command,
                cwd=cwd,
                shell=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            if check and proc.returncode != 0:
                raise RuntimeError(f"command failed: {command}\n{proc.stdout}")
            return proc
        full = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
        return ssh(self.host, full, check=check)

    def run_args(
        self,
        args: list[str],
        cwd: str | None = None,
        check: bool = False,
        stream: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if self.mode == "local":
            if stream:
                proc = subprocess.run(args, cwd=cwd, text=True)
            else:
                proc = subprocess.run(
                    args,
                    cwd=cwd,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            if check and proc.returncode != 0:
                output = "" if stream else f"\n{proc.stdout}"
                raise RuntimeError(f"command failed: {' '.join(args)}{output}")
            return proc
        command = " ".join(shlex.quote(x) for x in args)
        full = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
        if stream:
            proc = subprocess.run(["ssh", *SSH_OPTIONS, self.host, full], text=True)
            if check and proc.returncode != 0:
                raise RuntimeError(f"command failed: ssh {self.host} {full}")
            return proc
        return ssh(self.host, full, check=check)

    def docker_login(
        self, username: str, password: str, registry: str | None = None
    ) -> None:
        print(f"== docker login {username} ==")
        login_parts = ["docker", "login", "-u", username, "--password-stdin"]
        if registry:
            login_parts.append(registry)
        if self.mode == "local":
            proc = subprocess.run(
                login_parts,
                input=password + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        else:
            command = " ".join(shlex.quote(x) for x in login_parts)
            proc = ssh_with_stdin(self.host, command, password + "\n")
        if proc.returncode != 0:
            raise RuntimeError("docker login failed\n" + proc.stdout)
        print(proc.stdout.strip())


def build_metadata(item: dict, base_image: str) -> dict:
    challenge_id = item["challenge_id"]
    metadata = dict(item.get("metadata") or {})
    metadata.setdefault("challenge_id", challenge_id)
    metadata.setdefault("timeout_seconds", 280)
    metadata.setdefault("workspace", "/testbed")
    metadata.setdefault("repo_source", "/testbed")
    metadata["base_image"] = base_image
    if metadata.get("challenge_id") != challenge_id:
        raise RuntimeError(
            f"challenges[] item {challenge_id} metadata.challenge_id={metadata.get('challenge_id')!r} must match"
        )
    for field in ("base_commit", "test_cmd"):
        if not metadata.get(field):
            raise RuntimeError(
                f"challenges[] item {challenge_id} metadata.{field} is required for container self-eval"
            )
    return metadata


def build_problem_json(item: dict) -> dict:
    n = int(item["n"])
    challenge_id = item["challenge_id"]
    problem = dict(item.get("problem") or {})
    problem.setdefault("challenge_id", challenge_id)
    problem.setdefault("display_title", f"第 {n} 题")
    problem.setdefault("description", "")
    problem.setdefault("submission_requirements", "")
    problem.setdefault(
        "submission_example",
        {
            "challenge_id": challenge_id,
            "diff": "diff --git a/path/to/file.py b/path/to/file.py\n--- a/path/to/file.py\n+++ b/path/to/file.py\n@@ -1,3 +1,3 @@\n ...",
        },
    )
    return problem


def resolve_config_path(value: str, config_dir: Path) -> Path:
    path = Path(str(value))
    if not path.is_absolute():
        path = config_dir / path
    return path


def material_file_from_config(
    item: dict,
    file_field: str,
    inline_field: str,
    config_dir: Path,
    challenge_id: str,
    suffix: str,
) -> tuple[Path, Path | None]:
    file_value = item.get(file_field)
    inline_value = item.get(inline_field)
    if file_value:
        path = resolve_config_path(str(file_value), config_dir)
        if not path.is_file():
            raise RuntimeError(
                f"{file_field} for {challenge_id} does not exist: {path}"
            )
        return path, None
    if inline_value is None:
        raise RuntimeError(
            f"challenges[] item {challenge_id} must include {file_field} or {inline_field}"
        )
    temp_file = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=suffix, delete=False
    )
    temp_path = Path(temp_file.name)
    try:
        temp_file.write(str(inline_value))
        temp_file.write("\n")
    finally:
        temp_file.close()
    return temp_path, temp_path


def hidden_test_patch_from_config(
    item: dict,
    config_dir: Path,
    challenge_id: str,
) -> tuple[Path, Path | None]:
    for file_field, inline_field in (
        ("hidden_test_patch_file", "hidden_test_patch"),
        ("test_patch_file", "test_patch"),
    ):
        if file_field in item or inline_field in item:
            return material_file_from_config(
                item, file_field, inline_field, config_dir, challenge_id, ".patch"
            )
    raise RuntimeError(
        f"challenges[] item {challenge_id} must include hidden_test_patch_file or hidden_test_patch"
    )


def write_challenge_materials(
    target: BuildTarget,
    challenge_dir: str,
    item: dict,
    base_image: str,
    config_dir: Path,
    dry_run: bool,
) -> dict:
    challenge_id = item["challenge_id"]
    metadata = build_metadata(item, base_image)
    hidden_test_patch, cleanup = hidden_test_patch_from_config(
        item, config_dir, challenge_id
    )
    metadata_path = (
        str(Path(challenge_dir) / "metadata.json")
        if target.mode == "local"
        else f"{challenge_dir}/metadata.json"
    )
    hidden_test_patch_path = (
        str(Path(challenge_dir) / "test.patch")
        if target.mode == "local"
        else f"{challenge_dir}/test.patch"
    )
    problem_path = (
        str(Path(challenge_dir) / "static" / "problem.json")
        if target.mode == "local"
        else f"{challenge_dir}/static/problem.json"
    )
    print(f"== sync materials {challenge_id} ==")
    if dry_run:
        print(metadata_path)
        print(hidden_test_patch_path)
        print(problem_path)
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)
        return metadata
    try:
        target.write_json(metadata_path, metadata)
        target.copy_file(hidden_test_patch, hidden_test_patch_path)
        target.write_json(problem_path, build_problem_json(item))
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)
    return metadata


def docker_login_credentials(
    docker_hub_cfg: dict,
) -> tuple[str, str, str | None] | None:
    if not bool(docker_hub_cfg.get("login", False)):
        return None
    username = docker_hub_cfg.get("username")
    password = docker_hub_cfg.get("password") or docker_hub_cfg.get("token")
    password_env = docker_hub_cfg.get("password_env") or docker_hub_cfg.get("token_env")
    registry = docker_hub_cfg.get("registry")
    if not password and password_env:
        password = os.environ.get(str(password_env))
    if not username:
        raise RuntimeError("docker_hub.username is required when docker_hub.login=true")
    if not password:
        raise RuntimeError(
            "docker_hub.password/token or docker_hub.password_env/token_env is required when docker_hub.login=true"
        )
    return str(username), str(password), registry


def create_challenge_dir(
    target: BuildTarget,
    challenge_dir: str,
    item: dict,
    base_image: str,
    config_dir: Path,
    sync_template: str,
    overwrite: bool,
    dry_run: bool,
) -> None:
    challenge_id = item["challenge_id"]
    exists = target.exists(challenge_dir)
    if exists and not overwrite:
        return
    if exists and overwrite and not dry_run:
        target.remove_tree(challenge_dir)

    print(f"== create {challenge_id} directory ==")
    print(challenge_dir)
    if dry_run:
        build_metadata(item, base_image)
        return

    target.mkdir_static(challenge_dir)
    sync_entry_template(target, challenge_dir, sync_template, dry_run=False)
    write_challenge_materials(
        target, challenge_dir, item, base_image, config_dir, dry_run=False
    )


def sync_entry_template(
    target: BuildTarget, challenge_dir: str, mode: str, dry_run: bool = False
) -> None:
    required = [
        "Dockerfile",
        "self_eval_app.py",
        "self_eval_fastapi_app.py",
        "static/index.html",
        "static/app.js",
        "static/style.css",
    ]
    if mode not in {"always", "if_missing", "never"}:
        raise RuntimeError(
            "build.sync_entry_template must be one of: always, if_missing, never"
        )

    if target.mode == "local":
        root = Path(challenge_dir)
        missing = [rel for rel in required if not (root / rel).is_file()]
    else:
        missing_proc = ssh(
            target.host,
            "cd "
            + shlex.quote(challenge_dir)
            + " && for f in "
            + " ".join(shlex.quote(x) for x in required)
            + '; do test -f "$f" || echo "$f"; done',
            check=True,
        )
        missing = [
            line.strip() for line in missing_proc.stdout.splitlines() if line.strip()
        ]
    if mode == "never":
        if missing:
            raise RuntimeError(f"{challenge_dir} missing required files: {missing}")
        return
    if mode == "if_missing" and not missing:
        return
    if dry_run:
        if mode == "always":
            print(f"== sync template {challenge_dir} ==")
            return
        raise RuntimeError(f"{challenge_dir} missing required files: {missing}")

    if target.mode == "local":
        root = Path(challenge_dir)
        root.mkdir(parents=True, exist_ok=True)
        if mode == "always" or not (root / "Dockerfile").exists():
            shutil.copy2(ASSET_ENTRY / "Dockerfile", root / "Dockerfile")
        if mode == "always" or not (root / "self_eval_app.py").exists():
            shutil.copy2(ASSET_ENTRY / "self_eval_app.py", root / "self_eval_app.py")
        if mode == "always" or not (root / "self_eval_fastapi_app.py").exists():
            shutil.copy2(
                ASSET_ENTRY / "self_eval_fastapi_app.py",
                root / "self_eval_fastapi_app.py",
            )
        static_target = root / "static"
        if mode == "always" and static_target.exists():
            shutil.rmtree(static_target)
        static_target.mkdir(parents=True, exist_ok=True)
        for src in (ASSET_ENTRY / "static").iterdir():
            if src.is_file():
                dst = static_target / src.name
                if mode == "always" or not dst.exists():
                    shutil.copy2(src, dst)
        return

    with tempfile.TemporaryDirectory() as tmp:
        remote_tmp = (
            f"/tmp/swebench-entry-template-{next(tempfile._get_candidate_names())}"
        )
        ssh(
            target.host,
            f"rm -rf {shlex.quote(remote_tmp)} && mkdir -p {shlex.quote(remote_tmp)}",
            check=True,
        )
        scp_dir_to_remote(
            ASSET_ENTRY / "Dockerfile", target.host, remote_tmp + "/Dockerfile"
        )
        scp_dir_to_remote(
            ASSET_ENTRY / "self_eval_app.py",
            target.host,
            remote_tmp + "/self_eval_app.py",
        )
        scp_dir_to_remote(
            ASSET_ENTRY / "self_eval_fastapi_app.py",
            target.host,
            remote_tmp + "/self_eval_fastapi_app.py",
        )
        scp_dir_to_remote(ASSET_ENTRY / "static", target.host, remote_tmp + "/static")
        copy_flag = "-f" if mode == "always" else "-n"
        static_command = (
            f"rm -rf {shlex.quote(challenge_dir)}/static; " if mode == "always" else ""
        )
        ssh(
            target.host,
            f"cp {copy_flag} {shlex.quote(remote_tmp)}/Dockerfile {shlex.quote(challenge_dir)}/Dockerfile; "
            f"cp {copy_flag} {shlex.quote(remote_tmp)}/self_eval_app.py {shlex.quote(challenge_dir)}/self_eval_app.py; "
            f"cp {copy_flag} {shlex.quote(remote_tmp)}/self_eval_fastapi_app.py {shlex.quote(challenge_dir)}/self_eval_fastapi_app.py; "
            f"{static_command}"
            f"mkdir -p {shlex.quote(challenge_dir)}/static; "
            f"cp -rn {shlex.quote(remote_tmp)}/static/. {shlex.quote(challenge_dir)}/static/; "
            f"rm -rf {shlex.quote(remote_tmp)}",
            check=True,
        )


def run_cli(default_config: Path = DEFAULT_CONFIG) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(default_config))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--cleanup-after-build",
        action="store_true",
        help="Cleanup Docker resources after each build",
    )
    args = parser.parse_args()

    config_path = Path(args.config).resolve()
    cfg = load_config(config_path)
    target = BuildTarget(cfg)
    docker_hub_cfg = cfg["docker_hub"]
    repository = docker_hub_cfg["repository"]
    push = bool(docker_hub_cfg.get("push", False))
    login_credentials = docker_login_credentials(docker_hub_cfg)
    build_cfg = cfg.get("build", {})
    verify_cfg = cfg.get("verify", {})
    out_cfg = cfg.get("output", {})
    challenges = cfg.get("challenges")
    if not isinstance(challenges, list) or not challenges:
        raise RuntimeError("config must include non-empty challenges[]")

    if "sync_entry_template" in build_cfg:
        sync_template = str(build_cfg.get("sync_entry_template") or "always")
    elif build_cfg.get("sync_entry_template_if_missing"):
        sync_template = "if_missing"
    else:
        sync_template = "always"
    create_missing = bool(build_cfg.get("create_missing_challenge_dir", False))
    overwrite_existing = bool(build_cfg.get("overwrite_existing_challenge_dir", False))
    no_cache = bool(build_cfg.get("no_cache", False))
    pull_base = bool(build_cfg.get("pull_base_image", False))
    cleanup_after_build = bool(build_cfg.get("cleanup_after_build", False))

    if push and login_credentials:
        username, password, registry = login_credentials
        if args.dry_run:
            registry_info = f" {registry}" if registry else ""
            print(f"== docker login {username}{registry_info} ==")
        else:
            target.docker_login(username, password, registry)

    manifest = []
    for item in challenges:
        n = int(item["n"])
        challenge_id = item["challenge_id"]
        challenge_dir_name = item.get("dir") or challenge_id
        challenge_dir = target.path(challenge_dir_name)
        metadata_path = (
            str(Path(challenge_dir) / "metadata.json")
            if target.mode == "local"
            else f"{challenge_dir}/metadata.json"
        )
        base_image = item.get("base_image")
        if not base_image:
            raise RuntimeError(
                f"challenges[] item {challenge_id} must include base_image"
            )
        tag = item.get("tag")
        if not tag:
            raise RuntimeError(f"challenges[] item {challenge_id} must include tag")

        exists = target.exists(challenge_dir)
        virtual_dir = False
        if not exists:
            if not create_missing:
                raise RuntimeError(
                    f"{challenge_dir} does not exist; set build.create_missing_challenge_dir=true "
                    f"and provide challenge metadata"
                )
            create_challenge_dir(
                target,
                challenge_dir,
                item,
                base_image,
                config_dir=config_path.parent,
                sync_template=sync_template,
                overwrite=False,
                dry_run=args.dry_run,
            )
            virtual_dir = args.dry_run
        elif overwrite_existing:
            create_challenge_dir(
                target,
                challenge_dir,
                item,
                base_image,
                config_dir=config_path.parent,
                sync_template=sync_template,
                overwrite=True,
                dry_run=args.dry_run,
            )
            virtual_dir = args.dry_run

        if virtual_dir:
            meta = build_metadata(item, base_image)
            write_challenge_materials(
                target,
                challenge_dir,
                item,
                base_image,
                config_path.parent,
                dry_run=True,
            )
        else:
            target.ensure_dir(challenge_dir)
            sync_entry_template(
                target, challenge_dir, sync_template, dry_run=args.dry_run
            )
            meta = write_challenge_materials(
                target,
                challenge_dir,
                item,
                base_image,
                config_path.parent,
                args.dry_run,
            )
            if not args.dry_run:
                meta = target.read_json(metadata_path)
        if (
            verify_cfg.get("verify_metadata_challenge_id", True)
            and meta.get("challenge_id") != challenge_id
        ):
            raise RuntimeError(
                f"{metadata_path} challenge_id={meta.get('challenge_id')!r}, expected {challenge_id!r}"
            )

        image = f"{repository}:{tag}"

        build_parts = ["docker", "build"]
        if no_cache:
            build_parts.append("--no-cache")
        if pull_base:
            build_parts.append("--pull")
        build_parts += ["--build-arg", f"BASE_IMAGE={base_image}", "-t", image, "."]
        build_command = " ".join(shlex.quote(x) for x in build_parts)
        build_cmd = (
            f"cd {shlex.quote(challenge_dir)} && {build_command}"
            if target.mode == "ssh"
            else f"cd {challenge_dir} && {build_command}"
        )

        print(f"== build {challenge_id} -> {image} ==")
        print(build_cmd)
        if not args.dry_run:
            target.run_args(build_parts, cwd=challenge_dir, check=True, stream=True)

        if verify_cfg.get("inspect_image", True):
            inspect_parts = ["docker", "image", "inspect", image]
            inspect_cmd = (
                f"docker image inspect {shlex.quote(image)} >/dev/null"
                if target.mode == "ssh"
                else " ".join(inspect_parts)
            )
            print(f"== inspect {image} ==")
            if not args.dry_run:
                target.run_args(inspect_parts, check=True)

        pushed = False
        if push:
            push_parts = ["docker", "push", image]
            push_cmd = (
                f"docker push {shlex.quote(image)}"
                if target.mode == "ssh"
                else " ".join(push_parts)
            )
            print(f"== push {image} ==")
            if not args.dry_run:
                target.run_args(push_parts, check=True, stream=True)
                pushed = True

        if (args.cleanup_after_build or cleanup_after_build) and not args.dry_run:
            print(f"== cleanup {image} ==")
            target.run_shell("docker rmi -f " + shlex.quote(image), check=False)
            target.run_shell("docker system prune -f", check=False)

        manifest.append(
            {
                "n": n,
                "challenge_id": meta.get("challenge_id"),
                "challenge_dir": challenge_dir,
                "base_image": base_image,
                "image": image,
                "push_planned": push,
                "pushed": pushed,
            }
        )

    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2)
    print(manifest_text)
    manifest_file = out_cfg.get("manifest_file")
    if manifest_file and not args.dry_run:
        manifest_path = Path(manifest_file)
        if not manifest_path.is_absolute():
            manifest_path = config_path.parent / manifest_path
        manifest_path.write_text(manifest_text + "\n", encoding="utf-8")
        print(f"Wrote {manifest_path}")
    return 0


def main() -> int:
    return run_cli(DEFAULT_CONFIG)


def main_remote() -> int:
    return run_cli(DEFAULT_CONFIG)


def main_local() -> int:
    return run_cli(DEFAULT_LOCAL_CONFIG)


if __name__ == "__main__":
    sys.exit(main())
