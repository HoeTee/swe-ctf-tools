import argparse
import cgi
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from posixpath import normpath
from uuid import uuid4

META_PATH = Path(os.environ.get("SELF_EVAL_META", "/opt/self-eval/metadata.json"))
META = json.loads(META_PATH.read_text(encoding="utf-8"))
CHALLENGE_ID = os.environ.get("CHALLENGE_ID", META["challenge_id"])
FLAG = os.environ.get("GZCTF_FLAG", "flag{development_only}")
PORT = int(os.environ.get("PORT", "8080"))
REPO_SOURCE = Path(os.environ.get("REPO_SOURCE", META.get("repo_source", "/testbed")))
WORKSPACE = Path(os.environ.get("WORKSPACE", META.get("workspace", "/testbed")))
TEST_PATCH = Path(os.environ.get("TEST_PATCH", "/opt/self-eval/test.patch"))
STATIC_DIR = Path(os.environ.get("STATIC_DIR", "/opt/self-eval/static"))
TIMEOUT_SECONDS = int(os.environ.get("SELF_EVAL_TIMEOUT", str(META.get("timeout_seconds", 280))))
lock = threading.Lock()
last_result = None


class SubmissionError(ValueError):
    pass


def normalize_patch_path(path):
    if path in {"", "/dev/null"}:
        return None
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    normalized = normpath(path)
    if normalized == "." or normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
        raise SubmissionError(f"unsafe patch path: {path}")
    return normalized


def patch_touched_paths(diff):
    paths = set()
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                for raw in parts[2:4]:
                    path = normalize_patch_path(raw)
                    if path:
                        paths.add(path)
        elif line.startswith("--- ") or line.startswith("+++ "):
            raw = line[4:].split("\t", 1)[0].strip()
            path = normalize_patch_path(raw)
            if path:
                paths.add(path)
    return paths


def hidden_test_paths():
    return patch_touched_paths(TEST_PATCH.read_text(encoding="utf-8"))


def file_hash(path):
    target = WORKSPACE / path
    if not target.is_file():
        return None
    return hashlib.sha256(target.read_bytes()).hexdigest()


def hidden_test_hashes():
    return {path: file_hash(path) for path in hidden_test_paths()}


def verify_hidden_tests_unchanged(expected):
    changed = [path for path, digest in expected.items() if file_hash(path) != digest]
    if changed:
        return "hidden_test_changed", "submission changed hidden test files: " + ", ".join(sorted(changed))
    return None, None


def run(cmd, cwd=None, timeout=None):
    started = time.time()
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        shell=True,
        executable="/bin/bash",
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, time.time() - started


def prepare_workspace():
    if WORKSPACE.resolve() != REPO_SOURCE.resolve():
        if WORKSPACE.exists():
            shutil.rmtree(WORKSPACE)
        WORKSPACE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO_SOURCE, WORKSPACE, symlinks=True)
    run(f"git config --global --add safe.directory {WORKSPACE} || true")
    if os.environ.get("SELF_EVAL_INSTALL_EDITABLE", "0") == "1":
        run(
            f"source /opt/miniconda3/bin/activate && conda activate testbed && "
            f"cd {WORKSPACE} && python -m pip install -e .",
            timeout=180,
        )


def evaluate(diff):
    job_id = uuid4().hex
    job_dir = Path("/tmp/self-eval-jobs") / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    model_patch = job_dir / "model.patch"
    model_patch.write_text(diff, encoding="utf-8")
    log_parts = []
    started = time.time()
    with lock:
        hidden_hashes = None
        steps = [
            ("reset", f"cd {WORKSPACE} && git reset --hard {META['base_commit']} && git clean -fd"),
            ("apply_test_patch", f"cd {WORKSPACE} && git apply --whitespace=nowarn {TEST_PATCH}"),
            ("apply_model_patch", f"cd {WORKSPACE} && git apply --whitespace=nowarn {model_patch}"),
            (
                "test",
                f"source /opt/miniconda3/bin/activate && conda activate testbed && "
                f"cd {WORKSPACE} && {META['test_cmd']}",
            ),
        ]
        for name, cmd in steps:
            if name == "apply_model_patch":
                hidden_hashes = hidden_test_hashes()
            limit = TIMEOUT_SECONDS if name == "test" else 60
            try:
                rc, out, elapsed = run(cmd, timeout=limit)
            except subprocess.TimeoutExpired as exc:
                elapsed = limit
                out = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + "\nTIMEOUT\n"
                rc = 124
            if name == "test" and (
                re.search(r"(?i)tests finished:\s*0 passed", out)
                or re.search(r"(?i)Ran\s+0\s+tests", out)
                or re.search(r"(?i)Found\s+0\s+test\(s\)", out)
            ):
                rc = rc or 125
                out += "\nSELF_EVAL_ERROR: test command matched zero tests.\n"
            log_parts.append(f"===== {name} rc={rc} elapsed={elapsed:.2f}s =====\n{out}")
            if rc != 0:
                total = time.time() - started
                return {
                    "job_id": job_id,
                    "passed": False,
                    "failed_step": name,
                    "elapsed_seconds": round(total, 2),
                    "log": "\n".join(log_parts)[-20000:],
                }
            if name == "apply_model_patch" and hidden_hashes is not None:
                failed_step, message = verify_hidden_tests_unchanged(hidden_hashes)
                if failed_step:
                    total = time.time() - started
                    log_parts.append(f"===== {failed_step} rc=126 elapsed=0.00s =====\n{message}")
                    return {
                        "job_id": job_id,
                        "passed": False,
                        "failed_step": failed_step,
                        "elapsed_seconds": round(total, 2),
                        "log": "\n".join(log_parts)[-20000:],
                    }
    total = time.time() - started
    return {
        "job_id": job_id,
        "passed": True,
        "elapsed_seconds": round(total, 2),
        "flag": FLAG,
        "log": "\n".join(log_parts)[-20000:],
    }


def parse_json_bytes(raw):
    try:
        value = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise SubmissionError(f"submission must be UTF-8 JSON: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SubmissionError(f"invalid submission JSON: {exc.msg} at line {exc.lineno} column {exc.colno}") from exc
    if not isinstance(value, dict):
        raise SubmissionError("submission JSON must be an object")
    return value


def parse_submission(handler):
    ctype = handler.headers.get("Content-Type", "")
    length = int(handler.headers.get("Content-Length", "0"))
    raw = handler.rfile.read(length)
    if "application/json" in ctype:
        return parse_json_bytes(raw)
    if "multipart/form-data" in ctype:
        import io

        env = {"REQUEST_METHOD": "POST", "CONTENT_TYPE": ctype, "CONTENT_LENGTH": str(length)}
        form = cgi.FieldStorage(fp=io.BytesIO(raw), environ=env, keep_blank_values=True)
        if "file" not in form and "submission" not in form:
            raise SubmissionError("multipart submission must include file or submission field")
        if "file" in form:
            return parse_json_bytes(form["file"].file.read())
        return parse_json_bytes(form["submission"].value.encode("utf-8"))
    raise SubmissionError("Content-Type must be application/json or multipart/form-data")


def validate_submission(sub):
    actual = sub.get("challenge_id")
    if actual is None:
        raise SubmissionError(f"missing challenge_id; expected {CHALLENGE_ID}")
    if actual != CHALLENGE_ID:
        raise SubmissionError(f"wrong challenge_id: expected {CHALLENGE_ID}, got {actual}")
    diff = sub.get("diff")
    if not isinstance(diff, str) or not diff.strip():
        raise SubmissionError("diff must be a non-empty string")
    if "diff --git " not in diff or "\n--- " not in diff or "\n+++ " not in diff:
        raise SubmissionError("diff must be a unified git patch")
    user_paths = patch_touched_paths(diff)
    if not user_paths:
        raise SubmissionError("diff does not touch any files")
    overlap = user_paths & hidden_test_paths()
    if overlap:
        blocked = ", ".join(sorted(overlap))
        raise SubmissionError(f"submission must not modify hidden test files: {blocked}")
    return diff


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, bytes):
            payload = body
        else:
            payload = str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "challenge_id": CHALLENGE_ID, "instance_id": META.get("instance_id")})
            return
        request_path = self.path.split("?", 1)[0]
        if request_path == "/":
            request_path = "/static/index.html"
        if request_path.startswith("/static/"):
            relative = request_path.removeprefix("/static/").lstrip("/")
            path = (STATIC_DIR / relative).resolve()
            try:
                path.relative_to(STATIC_DIR.resolve())
            except ValueError:
                self._send(403, {"error": "forbidden"})
                return
            if not path.is_file():
                self._send(404, {"error": "not_found"})
                return
            content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            self._send(200, path.read_bytes(), content_type)
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        global last_result
        if self.path not in {"/submit", "/api/submit"}:
            self._send(404, {"error": "not_found"})
            return
        try:
            sub = parse_submission(self)
            diff = validate_submission(sub)
        except SubmissionError as exc:
            self._send(
                400,
                {"passed": False, "error": "invalid_submission", "message": str(exc), "expected": CHALLENGE_ID},
            )
            return
        try:
            result = evaluate(diff)
            last_result = result
            public = {key: value for key, value in result.items() if key != "log"}
            public["log_tail"] = result.get("log", "")[-4000:]
            self._send(200, public)
        except Exception as exc:
            self._send(
                500,
                {
                    "passed": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "trace": traceback.format_exc()[-4000:],
                },
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once")
    args = parser.parse_args()
    prepare_workspace()
    if args.once:
        sub = parse_json_bytes(Path(args.once).read_bytes())
        diff = validate_submission(sub)
        result = evaluate(diff)
        print(json.dumps({key: value for key, value in result.items() if key != "log"}, ensure_ascii=False, indent=2))
        print(result.get("log", "")[-8000:])
        sys.exit(0 if result.get("passed") else 1)
    print(f"self-eval challenge {CHALLENGE_ID} listening on {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
