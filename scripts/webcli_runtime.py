"""Unified Windows-safe WebCLI runtime layer (sync + async).

Replaces ad-hoc `o2 launch webcli`, `.cmd` shim calls, and hardcoded machine
paths with a single portable resolver that:
1. Invokes `node.exe` + `@jd/webcli` JS entry directly (avoiding `cmd.exe`
   metacharacter corruption of JS `||` / `=>` / `()` on Windows).
2. Optionally attaches the verified `webcli-browser-runtime` preload hook when
   available (fixing WebCLI 1.1.3 30s abort / 4x redispatch and scoped args).
3. Enforces `WEBCLI_WINDOW=background`, strips `NODE_OPTIONS`, and isolates
   browser sessions per target domain so concurrent lanes never collide.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path


class WebcliUnavailableError(RuntimeError):
    """Raised when no usable local WebCLI executable/entry can be resolved."""


class WebcliExecutionError(RuntimeError):
    """Raised when a WebCLI command fails or returns malformed output."""


def build_webcli_env(extra_env=None):
    env = os.environ.copy()
    env["WEBCLI_WINDOW"] = "background"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NODE_OPTIONS", None)
    if extra_env:
        env.update(extra_env)
    return env


def domain_session(job_id, lane):
    """Return a deterministic ASCII session name isolated by job and domain lane."""
    safe_lane = re.sub(r"[^a-z0-9_-]+", "-", str(lane or "default").lower()).strip("-") or "default"
    safe_lane = safe_lane[:16]
    digest = hashlib.sha1(f"{job_id}:{safe_lane}".encode("utf-8")).hexdigest()[:10]
    return f"zs-{safe_lane}-{digest}"


def discover_preload_mjs():
    """Locate an optional verified webcli-browser-runtime preload script."""
    explicit = os.environ.get("WEBCLI_PRELOAD_MJS", "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate.resolve() if candidate.is_file() else None
    home = Path.home()
    candidates = [
        home / ".gemini" / "config" / "plugins" / "migrated-settings" / "skills" / "webcli-browser-runtime" / "scripts" / "webcli-preload.mjs",
        home / ".agents" / "skills" / "webcli-browser-runtime" / "scripts" / "webcli-preload.mjs",
        home / ".codex" / "skills" / "webcli-browser-runtime" / "scripts" / "webcli-preload.mjs",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _preload_flags(use_preload):
    if not use_preload:
        return []
    preload = discover_preload_mjs()
    if not preload:
        return []
    return ["--import", preload.as_uri()]


def _resolve_windows_webcli_entry(launcher_path):
    package = Path(launcher_path).resolve().parent / "node_modules" / "@jd" / "webcli"
    manifest_path = package / "package.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if manifest.get("name") != "@jd/webcli":
        return None
    entry_name = manifest.get("bin", {}).get("webcli", "")
    if not entry_name:
        return None
    entry = (package / entry_name).resolve()
    if not entry.is_file() or not entry.is_relative_to(package.resolve()):
        return None
    return entry


def resolve_webcli_command(allow_o2_fallback=False, use_preload=True):
    """Resolve the shell-free command prefix for invoking WebCLI."""
    override = os.environ.get("WEBCLI_MAIN_JS", "").strip()
    node_exe = shutil.which("node")
    if override:
        if override.lower().endswith((".js", ".mjs", ".cjs")) and node_exe:
            return [node_exe, *_preload_flags(use_preload), override]
        return [override]

    launcher = shutil.which("webcli")
    if launcher:
        if os.name != "nt":
            return [launcher]
        entry = _resolve_windows_webcli_entry(launcher)
        if entry and node_exe:
            return [node_exe, *_preload_flags(use_preload), str(entry)]

    if allow_o2_fallback:
        return ["o2", "launch", "webcli"]
    raise WebcliUnavailableError("WEBCLI_UNAVAILABLE")


def unwrap_payload(raw_stdout):
    text = (raw_stdout or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(payload, dict) and "data" in payload and "session" in payload:
        return payload["data"]
    return payload


def run_webcli(arguments, timeout=130, allow_o2_fallback=True, use_preload=True, extra_env=None):
    cmd = [*resolve_webcli_command(allow_o2_fallback=allow_o2_fallback, use_preload=use_preload), *arguments]
    env = build_webcli_env(extra_env=extra_env)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"WEBCLI_TIMEOUT:{timeout}s") from exc
    if completed.returncode != 0:
        message = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
        raise WebcliExecutionError(message[:500] or "WEBCLI_COMMAND_FAILED")
    return unwrap_payload(completed.stdout)


async def arun_webcli(arguments, timeout=130, allow_o2_fallback=True, use_preload=True, extra_env=None):
    cmd = [*resolve_webcli_command(allow_o2_fallback=allow_o2_fallback, use_preload=use_preload), *arguments]
    env = build_webcli_env(extra_env=extra_env)
    kwargs = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **kwargs,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise TimeoutError(f"WEBCLI_TIMEOUT:{timeout}s") from exc
    stdout_text = stdout_b.decode("utf-8", errors="replace")
    stderr_text = stderr_b.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        message = (stdout_text + "\n" + stderr_text).strip()
        raise WebcliExecutionError(message[:500] or "WEBCLI_COMMAND_FAILED")
    return unwrap_payload(stdout_text)


def browser_open(session, url, timeout=90, allow_o2_fallback=True):
    return run_webcli(["browser", session, "open", url], timeout=timeout, allow_o2_fallback=allow_o2_fallback)


def browser_eval(session, script, timeout=90, allow_o2_fallback=True):
    return run_webcli(["browser", session, "eval", script], timeout=timeout, allow_o2_fallback=allow_o2_fallback)


async def abrowser_open(session, url, timeout=90, allow_o2_fallback=True):
    return await arun_webcli(["browser", session, "open", url], timeout=timeout, allow_o2_fallback=allow_o2_fallback)


async def abrowser_eval(session, script, timeout=90, allow_o2_fallback=True):
    return await arun_webcli(["browser", session, "eval", script], timeout=timeout, allow_o2_fallback=allow_o2_fallback)
