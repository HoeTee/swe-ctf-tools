import argparse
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
from datetime import datetime, timezone
from pathlib import Path
from posixpath import normpath
from typing import Any, Literal
from uuid import uuid4

import uvicorn
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field


META_PATH = Path(os.environ.get("SELF_EVAL_META", "/opt/self-eval/metadata.json"))
META = json.loads(META_PATH.read_text(encoding="utf-8-sig"))
CHALLENGE_ID = os.environ.get("CHALLENGE_ID", META["challenge_id"])
FLAG = os.environ.get("GZCTF_FLAG", "flag{development_only}")
PORT = int(os.environ.get("PORT", "8080"))
REPO_SOURCE = Path(os.environ.get("REPO_SOURCE", META.get("repo_source", "/testbed")))
WORKSPACE = Path(os.environ.get("WORKSPACE", META.get("workspace", "/testbed")))
TEST_PATCH = Path(os.environ.get("TEST_PATCH", "/opt/self-eval/test.patch"))
STATIC_DIR = Path(os.environ.get("STATIC_DIR", "/opt/self-eval/static"))
TIMEOUT_SECONDS = int(os.environ.get("SELF_EVAL_TIMEOUT", str(META.get("timeout_seconds", 280))))
AUDIT_LOG_DIR = Path(os.environ.get("AUDIT_LOG_DIR", "/opt/self-eval/audit"))
AUDIT_EVENTS_FILE = AUDIT_LOG_DIR / "container-events.jsonl"
AUDIT_API_TOKEN = os.environ.get("AUDIT_API_TOKEN", "")
AUDIT_SESSION_COOKIE = os.environ.get("AUDIT_SESSION_COOKIE", "swe_ctf_audit_session")
AUDIT_HEARTBEAT_SECONDS = int(os.environ.get("AUDIT_HEARTBEAT_SECONDS", "30"))
AUDIT_MAX_LOG_LINES = int(os.environ.get("AUDIT_MAX_LOG_LINES", "1000"))

app = FastAPI(title="SWE CTF Challenge Container Runtime API", version="0.1.0")
eval_lock = threading.Lock()
audit_lock = threading.Lock()
session_lock = threading.Lock()
sessions: dict[str, dict[str, Any]] = {}
last_result: dict[str, Any] | None = None
container_started_at = datetime.now(timezone.utc)


class SubmissionError(ValueError):
    pass


class Submission(BaseModel):
    challenge_id: str
    diff: str


class PageOpenedRequest(BaseModel):
    client_time: str | None = None
    user_agent: str | None = None


class PageOpenedResponse(BaseModel):
    session_id: str
    challenge_id: str
    page_opened_at: str
    heartbeat_seconds: int


class HeartbeatRequest(BaseModel):
    session_id: str | None = None
    client_time: str | None = None
    page_visible: bool | None = None


class HeartbeatResponse(BaseModel):
    session_id: str
    page_last_seen_at: str
    solve_duration_seconds: float | None = None


class ControlCloseRequest(BaseModel):
    reason: str | None = None


class CancelRequest(BaseModel):
    job_id: str


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def seconds_between(start: str | None, end: str | None) -> float | None:
    start_dt = parse_iso(start)
    end_dt = parse_iso(end)
    if not start_dt or not end_dt:
        return None
    return round(max(0.0, (end_dt - start_dt).total_seconds()), 3)


def normalize_patch_path(path: str) -> str | None:
    if path in {"", "/dev/null"}:
        return None
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    normalized = normpath(path)
    if normalized == "." or normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
        raise SubmissionError(f"unsafe patch path: {path}")
    return normalized


def patch_touched_paths(diff: str) -> set[str]:
    paths: set[str] = set()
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


def hidden_test_paths() -> set[str]:
    return patch_touched_paths(TEST_PATCH.read_text(encoding="utf-8"))


def file_hash(path: str) -> str | None:
    target = WORKSPACE / path
    if not target.is_file():
        return None
    return hashlib.sha256(target.read_bytes()).hexdigest()


def hidden_test_hashes() -> dict[str, str | None]:
    return {path: file_hash(path) for path in hidden_test_paths()}


def verify_hidden_tests_unchanged(expected: dict[str, str | None]) -> tuple[str | None, str | None]:
    changed = [path for path, digest in expected.items() if file_hash(path) != digest]
    if changed:
        return "hidden_test_changed", "submission changed hidden test files: " + ", ".join(sorted(changed))
    return None, None


def run(cmd: str, cwd: Path | None = None, timeout: int | None = None) -> tuple[int, str, float]:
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


def prepare_workspace() -> None:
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


def validate_submission(sub: Submission) -> str:
    if sub.challenge_id != CHALLENGE_ID:
        raise SubmissionError(f"wrong challenge_id: expected {CHALLENGE_ID}, got {sub.challenge_id}")
    diff = sub.diff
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


def append_audit(event_type: str, **fields: Any) -> dict[str, Any]:
    record = {
        "event_id": uuid4().hex,
        "event_type": event_type,
        "recorded_at": iso(),
        "challenge_id": CHALLENGE_ID,
        **fields,
    }
    AUDIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with audit_lock:
        with AUDIT_EVENTS_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return record


def read_events() -> list[dict[str, Any]]:
    if not AUDIT_EVENTS_FILE.exists():
        return []
    events: list[dict[str, Any]] = []
    with AUDIT_EVENTS_FILE.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                events.append(value)
    return events


def get_or_create_session(request: Request, response: Response | None = None, requested_session_id: str | None = None) -> dict[str, Any]:
    session_id = requested_session_id or request.cookies.get(AUDIT_SESSION_COOKIE) or uuid4().hex
    now = iso()
    with session_lock:
        session = sessions.get(session_id)
        if session is None:
            session = {
                "session_id": session_id,
                "challenge_id": CHALLENGE_ID,
                "page_opened_at": now,
                "page_last_seen_at": now,
                "submission_count": 0,
                "last_passed": None,
            }
            sessions[session_id] = session
        else:
            session["page_last_seen_at"] = now
    if response is not None:
        response.set_cookie(
            AUDIT_SESSION_COOKIE,
            session_id,
            httponly=True,
            samesite="lax",
            max_age=24 * 60 * 60,
        )
    return dict(session)


def update_session(session_id: str | None, **fields: Any) -> dict[str, Any] | None:
    if not session_id:
        return None
    with session_lock:
        session = sessions.get(session_id)
        if session is None:
            return None
        session.update({key: value for key, value in fields.items() if value is not None})
        return dict(session)


def filter_events(
    events: list[dict[str, Any]],
    event_type: str | None = None,
    session_id: str | None = None,
    challenge_id: str | None = None,
    passed: bool | None = None,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    since_dt = parse_iso(since)
    until_dt = parse_iso(until)
    output: list[dict[str, Any]] = []
    for event in events:
        recorded_at = parse_iso(event.get("recorded_at"))
        if event_type and event.get("event_type") != event_type:
            continue
        if session_id and event.get("session_id") != session_id:
            continue
        if challenge_id and event.get("challenge_id") != challenge_id:
            continue
        if passed is not None and event.get("passed") is not passed:
            continue
        if since_dt and recorded_at and recorded_at < since_dt:
            continue
        if until_dt and recorded_at and recorded_at > until_dt:
            continue
        output.append(event)
    return output


def page(events: list[dict[str, Any]], limit: int, offset: int) -> dict[str, Any]:
    bounded_limit = min(max(limit, 1), AUDIT_MAX_LOG_LINES)
    bounded_offset = max(offset, 0)
    return {
        "items": events[bounded_offset : bounded_offset + bounded_limit],
        "total": len(events),
        "limit": bounded_limit,
        "offset": bounded_offset,
    }


def require_admin(authorization: str | None = Header(default=None)) -> None:
    if not AUDIT_API_TOKEN:
        raise HTTPException(status_code=503, detail="AUDIT_API_TOKEN is not configured")
    expected = f"Bearer {AUDIT_API_TOKEN}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="invalid audit token")


def evaluate(
    diff: str,
    submission: Submission,
    session_id: str | None = None,
    submitted_at: str | None = None,
) -> dict[str, Any]:
    job_id = uuid4().hex
    job_dir = Path("/tmp/self-eval-jobs") / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    model_patch = job_dir / "model.patch"
    model_patch.write_text(diff, encoding="utf-8")
    log_parts: list[str] = []
    eval_started_at = iso()
    started = time.time()
    append_audit(
        "evaluation_started",
        session_id=session_id,
        job_id=job_id,
        submitted_challenge_id=submission.challenge_id,
        submission=submission.model_dump(),
        submitted_at=submitted_at,
        eval_started_at=eval_started_at,
    )
    with eval_lock:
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
                return finish_evaluation(
                    job_id=job_id,
                    session_id=session_id,
                    submission=submission,
                    submitted_at=submitted_at,
                    eval_started_at=eval_started_at,
                    started=started,
                    passed=False,
                    failed_step=name,
                    log="\n".join(log_parts),
                )
            if name == "apply_model_patch" and hidden_hashes is not None:
                failed_step, message = verify_hidden_tests_unchanged(hidden_hashes)
                if failed_step:
                    log_parts.append(f"===== {failed_step} rc=126 elapsed=0.00s =====\n{message}")
                    return finish_evaluation(
                        job_id=job_id,
                        session_id=session_id,
                        submission=submission,
                        submitted_at=submitted_at,
                        eval_started_at=eval_started_at,
                        started=started,
                        passed=False,
                        failed_step=failed_step,
                        log="\n".join(log_parts),
                    )
    return finish_evaluation(
        job_id=job_id,
        session_id=session_id,
        submission=submission,
        submitted_at=submitted_at,
        eval_started_at=eval_started_at,
        started=started,
        passed=True,
        failed_step=None,
        log="\n".join(log_parts),
    )


def finish_evaluation(
    job_id: str,
    session_id: str | None,
    submission: Submission,
    submitted_at: str | None,
    eval_started_at: str,
    started: float,
    passed: bool,
    failed_step: str | None,
    log: str,
) -> dict[str, Any]:
    eval_finished_at = iso()
    eval_duration_seconds = round(time.time() - started, 3)
    session = update_session(
        session_id,
        page_last_seen_at=eval_finished_at,
        submission_count=(sessions.get(session_id, {}).get("submission_count", 0) + 1) if session_id else None,
        last_passed=passed,
    )
    page_opened_at = session.get("page_opened_at") if session else None
    page_last_seen_at = session.get("page_last_seen_at") if session else eval_finished_at
    result = {
        "job_id": job_id,
        "passed": passed,
        "challenge_id": CHALLENGE_ID,
        "submitted_challenge_id": submission.challenge_id,
        "submitted_at": submitted_at,
        "elapsed_seconds": round(eval_duration_seconds, 2),
        "eval_started_at": eval_started_at,
        "eval_finished_at": eval_finished_at,
        "eval_duration_seconds": eval_duration_seconds,
        "page_opened_at": page_opened_at,
        "page_last_seen_at": page_last_seen_at,
        "solve_duration_seconds": seconds_between(page_opened_at, page_last_seen_at),
        "failed_step": failed_step,
        "log": log[-20000:],
        "flag": FLAG if passed else None,
    }
    append_audit(
        "evaluation_finished",
        session_id=session_id,
        job_id=job_id,
        submitted_challenge_id=submission.challenge_id,
        submission=submission.model_dump(),
        page_opened_at=result["page_opened_at"],
        page_last_seen_at=result["page_last_seen_at"],
        submitted_at=submitted_at,
        eval_started_at=eval_started_at,
        eval_finished_at=eval_finished_at,
        eval_duration_seconds=eval_duration_seconds,
        solve_duration_seconds=result["solve_duration_seconds"],
        passed=passed,
        flag=FLAG if passed else None,
        failed_step=failed_step,
        log_tail=log[-4000:],
    )
    return result


def public_result(result: dict[str, Any]) -> dict[str, Any]:
    visible = {key: value for key, value in result.items() if key != "log"}
    visible["log_tail"] = result.get("log", "")[-4000:]
    return visible


async def parse_submission_request(request: Request, file: UploadFile | None) -> Submission:
    if file is not None:
        raw = await file.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise SubmissionError(f"submission must be UTF-8 JSON: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise SubmissionError(f"invalid submission JSON: {exc.msg} at line {exc.lineno} column {exc.colno}") from exc
        return Submission.model_validate(payload)
    try:
        payload = await request.json()
    except json.JSONDecodeError as exc:
        raise SubmissionError(f"invalid submission JSON: {exc.msg}") from exc
    return Submission.model_validate(payload)


@app.on_event("startup")
def startup() -> None:
    prepare_workspace()
    append_audit("container_started", container_started_at=iso(container_started_at))


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"status": "ok", "challenge_id": CHALLENGE_ID, "instance_id": META.get("instance_id")}


@app.get("/api/runtime/info")
def runtime_info() -> dict[str, Any]:
    return {
        "challenge_id": CHALLENGE_ID,
        "display_title": META.get("display_title"),
        "heartbeat_seconds": AUDIT_HEARTBEAT_SECONDS,
        "server_time_utc": iso(),
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")


@app.get("/static/{path:path}")
def static_file(path: str) -> FileResponse:
    target = (STATIC_DIR / path).resolve()
    try:
        target.relative_to(STATIC_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="forbidden") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="not_found")
    content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(target, media_type=content_type)


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard() -> str:
    return """
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CTF 容器审计面板</title>
  <style>
    :root {
      --bg: #f5f7fb;
      --surface: #fff;
      --text: #172033;
      --muted: #637083;
      --border: #dbe3ee;
      --primary: #2563eb;
      --danger: #b42318;
      --success: #137a3a;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
    }
    main {
      width: min(1320px, calc(100% - 32px));
      margin: 0 auto;
      padding: 24px 0 36px;
    }
    header {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(280px, 420px);
      gap: 18px;
      align-items: end;
      margin-bottom: 18px;
    }
    h1 { margin: 0 0 8px; font-size: 28px; line-height: 1.2; }
    p { margin: 0; color: var(--muted); line-height: 1.6; }
    .token-box {
      display: flex;
      gap: 8px;
      padding: 12px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--surface);
    }
    input {
      min-width: 0;
      flex: 1;
      height: 38px;
      padding: 0 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      font: inherit;
    }
    button {
      height: 38px;
      padding: 0 14px;
      border: 1px solid var(--primary);
      border-radius: 6px;
      background: var(--primary);
      color: white;
      font: inherit;
      font-weight: 700;
      cursor: pointer;
    }
    .stats {
      display: grid;
      grid-template-columns: repeat(5, minmax(120px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .stat, section {
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--surface);
    }
    .stat { padding: 14px; }
    .stat span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
    }
    .stat strong {
      display: block;
      margin-top: 6px;
      font-size: 24px;
      line-height: 1.1;
    }
    section {
      margin-top: 14px;
      overflow: hidden;
    }
    section h2 {
      margin: 0;
      padding: 14px 16px;
      border-bottom: 1px solid var(--border);
      font-size: 17px;
    }
    .table-wrap { overflow: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    th, td {
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }
    th {
      color: var(--muted);
      background: #f8fafc;
      font-size: 12px;
      white-space: nowrap;
    }
    code {
      font-family: "Cascadia Mono", Consolas, monospace;
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .ok { color: var(--success); font-weight: 700; }
    .bad { color: var(--danger); font-weight: 700; }
    .empty { padding: 16px; color: var(--muted); }
    @media (max-width: 860px) {
      header, .stats { grid-template-columns: 1fr; }
      main { width: calc(100% - 20px); }
    }
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>CTF 容器审计面板</h1>
        <p>查看当前题目容器内的页面会话、提交记录、评测结果和原始事件。</p>
      </div>
      <div class="token-box">
        <input id="token" type="password" placeholder="AUDIT_API_TOKEN">
        <button id="refresh">刷新</button>
      </div>
    </header>

    <div class="stats">
      <div class="stat"><span>题目</span><strong id="challenge">-</strong></div>
      <div class="stat"><span>会话</span><strong id="sessions">0</strong></div>
      <div class="stat"><span>提交</span><strong id="submissions">0</strong></div>
      <div class="stat"><span>通过</span><strong id="passed">0</strong></div>
      <div class="stat"><span>失败</span><strong id="failed">0</strong></div>
    </div>

    <section>
      <h2>提交与评测</h2>
      <div id="submission-table" class="table-wrap"></div>
    </section>

    <section>
      <h2>页面会话</h2>
      <div id="session-table" class="table-wrap"></div>
    </section>

    <section>
      <h2>事件流</h2>
      <div id="event-table" class="table-wrap"></div>
    </section>
  </main>

  <script>
    const tokenInput = document.getElementById('token');
    tokenInput.value = localStorage.getItem('auditToken') || '';

    function html(value) {
      return String(value ?? '')
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#39;');
    }

    async function api(path) {
      const token = tokenInput.value.trim();
      if (!token) throw new Error('missing token');
      localStorage.setItem('auditToken', token);
      const response = await fetch(path, {
        headers: { Authorization: `Bearer ${token}` },
        cache: 'no-store',
      });
      if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
      return response.json();
    }

    function renderTable(targetId, columns, rows) {
      const target = document.getElementById(targetId);
      if (!rows.length) {
        target.innerHTML = '<div class="empty">暂无数据</div>';
        return;
      }
      const head = columns.map(col => `<th>${html(col.label)}</th>`).join('');
      const body = rows.map(row => {
        return `<tr>${columns.map(col => `<td>${col.render(row)}</td>`).join('')}</tr>`;
      }).join('');
      target.innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
    }

    async function refresh() {
      const [summary, submissions, sessions, events] = await Promise.all([
        api('/api/admin/audit/summary'),
        api('/api/admin/audit/submissions?limit=100'),
        api('/api/admin/audit/sessions?limit=100'),
        api('/api/admin/audit/events?limit=100'),
      ]);

      document.getElementById('challenge').textContent = summary.challenge_id || '-';
      document.getElementById('sessions').textContent = summary.sessions ?? 0;
      document.getElementById('submissions').textContent = summary.submissions ?? 0;
      document.getElementById('passed').textContent = summary.passed ?? 0;
      document.getElementById('failed').textContent = summary.failed ?? 0;

      renderTable('submission-table', [
        { label: '时间', render: r => html(r.submitted_at || r.eval_finished_at || r.recorded_at) },
        { label: '会话', render: r => `<code>${html(r.session_id || '')}</code>` },
        { label: '题目', render: r => html(r.submitted_challenge_id || r.challenge_id) },
        { label: '结果', render: r => r.passed ? '<span class="ok">通过</span>' : '<span class="bad">失败</span>' },
        { label: '耗时', render: r => html(r.eval_duration_seconds ?? r.elapsed_seconds ?? '-') },
        { label: '做题时长', render: r => html(r.solve_duration_seconds ?? '-') },
        { label: 'flag', render: r => `<code>${html(r.flag || '')}</code>` },
        { label: '失败阶段', render: r => html(r.failed_step || '') },
      ], submissions.items || []);

      renderTable('session-table', [
        { label: '会话', render: r => `<code>${html(r.session_id)}</code>` },
        { label: '题目', render: r => html(r.challenge_id) },
        { label: '打开时间', render: r => html(r.page_opened_at) },
        { label: '最后在线', render: r => html(r.page_last_seen_at) },
        { label: '提交次数', render: r => html(r.submission_count ?? 0) },
        { label: '最近结果', render: r => r.last_passed === true ? '<span class="ok">通过</span>' : (r.last_passed === false ? '<span class="bad">失败</span>' : '-') },
      ], sessions.items || []);

      renderTable('event-table', [
        { label: '时间', render: r => html(r.recorded_at) },
        { label: '类型', render: r => html(r.event_type) },
        { label: '会话', render: r => `<code>${html(r.session_id || '')}</code>` },
        { label: '题目', render: r => html(r.submitted_challenge_id || r.challenge_id) },
        { label: '结果', render: r => r.passed === true ? '<span class="ok">通过</span>' : (r.passed === false ? '<span class="bad">失败</span>' : '-') },
        { label: '摘要', render: r => `<code>${html(r.failed_step || r.reason || r.log_tail || '').slice(0, 240)}</code>` },
      ], events.items || []);
    }

    document.getElementById('refresh').addEventListener('click', () => {
      refresh().catch(error => alert(error.message));
    });
  </script>
</body>
</html>
"""


@app.post("/api/audit/page-opened", response_model=PageOpenedResponse)
def page_opened(request: Request, response: Response, payload: PageOpenedRequest | None = None) -> dict[str, Any]:
    session = get_or_create_session(request, response)
    append_audit(
        "page_opened",
        session_id=session["session_id"],
        page_opened_at=session["page_opened_at"],
        page_last_seen_at=session["page_last_seen_at"],
        client_time=payload.client_time if payload else None,
        user_agent=(payload.user_agent if payload and payload.user_agent else request.headers.get("user-agent")),
    )
    return {
        "session_id": session["session_id"],
        "challenge_id": CHALLENGE_ID,
        "page_opened_at": session["page_opened_at"],
        "heartbeat_seconds": AUDIT_HEARTBEAT_SECONDS,
    }


@app.post("/api/audit/heartbeat", response_model=HeartbeatResponse)
def heartbeat(payload: HeartbeatRequest, request: Request, response: Response) -> dict[str, Any]:
    session = get_or_create_session(request, response, payload.session_id)
    now = iso()
    session = update_session(session["session_id"], page_last_seen_at=now) or session
    solve_duration_seconds = seconds_between(session.get("page_opened_at"), session.get("page_last_seen_at"))
    append_audit(
        "heartbeat",
        session_id=session["session_id"],
        page_opened_at=session.get("page_opened_at"),
        page_last_seen_at=session.get("page_last_seen_at"),
        solve_duration_seconds=solve_duration_seconds,
        client_time=payload.client_time,
        page_visible=payload.page_visible,
    )
    return {
        "session_id": session["session_id"],
        "page_last_seen_at": session["page_last_seen_at"],
        "solve_duration_seconds": solve_duration_seconds,
    }


@app.post("/submit")
@app.post("/api/submit")
async def submit(
    request: Request,
    file: UploadFile | None = File(default=None),
    x_audit_session: str | None = Header(default=None),
) -> JSONResponse:
    global last_result
    submitted_at = iso()
    try:
        submission = await parse_submission_request(request, file)
        diff = validate_submission(submission)
    except Exception as exc:
        append_audit(
            "invalid_submission",
            session_id=x_audit_session or request.cookies.get(AUDIT_SESSION_COOKIE),
            submitted_at=submitted_at,
            passed=False,
            failed_step="validate_submission",
            log_tail=str(exc),
        )
        return JSONResponse(
            status_code=400,
            content={
                "passed": False,
                "error": "invalid_submission",
                "message": str(exc),
                "expected": CHALLENGE_ID,
            },
        )
    session_id = x_audit_session or request.cookies.get(AUDIT_SESSION_COOKIE)
    append_audit(
        "submission_received",
        session_id=session_id,
        submitted_challenge_id=submission.challenge_id,
        submission=submission.model_dump(),
        submitted_at=submitted_at,
    )
    try:
        result = evaluate(diff, submission, session_id=session_id, submitted_at=submitted_at)
        last_result = result
        return JSONResponse(content=public_result(result))
    except Exception as exc:
        append_audit(
            "evaluation_error",
            session_id=session_id,
            submitted_challenge_id=submission.challenge_id,
            submission=submission.model_dump(),
            submitted_at=submitted_at,
            passed=False,
            failed_step=type(exc).__name__,
            log_tail=traceback.format_exc()[-4000:],
        )
        return JSONResponse(
            status_code=500,
            content={
                "passed": False,
                "error": type(exc).__name__,
                "message": str(exc),
                "trace": traceback.format_exc()[-4000:],
            },
        )


@app.get("/api/admin/audit/events", dependencies=[Depends(require_admin)])
def audit_events(
    limit: int = Query(default=100, ge=1),
    offset: int = Query(default=0, ge=0),
    event_type: str | None = None,
    session_id: str | None = None,
    challenge_id: str | None = None,
    passed: bool | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    events = filter_events(read_events(), event_type, session_id, challenge_id, passed, since, until)
    return page(events, limit, offset)


@app.get("/api/admin/audit/submissions", dependencies=[Depends(require_admin)])
def audit_submissions(limit: int = Query(default=100, ge=1), offset: int = Query(default=0, ge=0)) -> dict[str, Any]:
    events = [
        event
        for event in read_events()
        if event.get("event_type") in {"evaluation_finished", "invalid_submission", "evaluation_error"}
    ]
    return page(events, limit, offset)


@app.get("/api/admin/audit/sessions", dependencies=[Depends(require_admin)])
def audit_sessions(limit: int = Query(default=100, ge=1), offset: int = Query(default=0, ge=0)) -> dict[str, Any]:
    with session_lock:
        items = list(sessions.values())
    return page(items, limit, offset)


@app.get("/api/admin/audit/export", dependencies=[Depends(require_admin)])
def audit_export(
    format: Literal["jsonl", "json"] = "jsonl",
    since: str | None = None,
    until: str | None = None,
) -> Response:
    events = filter_events(read_events(), since=since, until=until)
    if format == "json":
        return JSONResponse(content={"items": events, "total": len(events)})
    lines = "\n".join(json.dumps(event, ensure_ascii=False, separators=(",", ":")) for event in events)
    if lines:
        lines += "\n"
    return PlainTextResponse(lines, media_type="application/x-ndjson; charset=utf-8")


@app.get("/api/admin/audit/summary", dependencies=[Depends(require_admin)])
def audit_summary() -> dict[str, Any]:
    events = read_events()
    submissions = [event for event in events if event.get("event_type") == "evaluation_finished"]
    passed = [event for event in submissions if event.get("passed") is True]
    failed = [event for event in submissions if event.get("passed") is False]
    with session_lock:
        session_count = len(sessions)
    return {
        "challenge_id": CHALLENGE_ID,
        "sessions": session_count,
        "submissions": len(submissions),
        "passed": len(passed),
        "failed": len(failed),
        "last_event_at": events[-1].get("recorded_at") if events else None,
        "container_started_at": iso(container_started_at),
    }


@app.post("/api/admin/control/close", dependencies=[Depends(require_admin)])
def control_close(payload: ControlCloseRequest) -> dict[str, Any]:
    closed_at = iso()
    append_audit("container_closed", closed_at=closed_at, reason=payload.reason)
    return {"ok": True, "closed_at": closed_at}


@app.post("/api/admin/control/reset-workspace", dependencies=[Depends(require_admin)])
def control_reset_workspace() -> dict[str, Any]:
    with eval_lock:
        rc, out, _elapsed = run(f"cd {WORKSPACE} && git reset --hard {META['base_commit']} && git clean -fd", timeout=60)
    append_audit("workspace_reset", return_code=rc, log_tail=out[-4000:])
    if rc != 0:
        raise HTTPException(status_code=500, detail=out[-4000:])
    return {"ok": True, "challenge_id": CHALLENGE_ID, "base_commit": META["base_commit"]}


@app.post("/api/admin/control/evaluation/cancel", dependencies=[Depends(require_admin)])
def control_cancel(payload: CancelRequest) -> dict[str, Any]:
    append_audit("cancel_requested", job_id=payload.job_id)
    return {"ok": True, "job_id": payload.job_id, "state": "cancel_requested"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    if args.once:
        prepare_workspace()
        payload = json.loads(Path(args.once).read_text(encoding="utf-8"))
        submission = Submission.model_validate(payload)
        diff = validate_submission(submission)
        result = evaluate(diff, submission)
        print(json.dumps(public_result(result), ensure_ascii=False, indent=2))
        print(result.get("log", "")[-8000:])
        sys.exit(0 if result.get("passed") else 1)
    uvicorn.run(app, host=args.host, port=args.port, log_level=os.environ.get("UVICORN_LOG_LEVEL", "info"))


if __name__ == "__main__":
    main()
