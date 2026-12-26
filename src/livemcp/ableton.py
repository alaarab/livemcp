"""macOS Ableton Live app lifecycle helpers."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

EDITION_PRIORITY = {
    "Suite": 5,
    "Standard": 4,
    "Intro": 3,
    "Lite": 2,
    "Trial": 1,
}
PROCESS_NAME = "Live"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877
RECV_SIZE = 8192
MESSAGE_TERMINATOR = b"\n"
RECOVERY_FILES = [
    "CrashRecoveryInfo.cfg",
    "CrashDetection.cfg",
    "Undo.lock",
]
QUIT_DIALOG_BUTTONS = ["Don't Save", "Don’t Save", "Discard"]
STARTUP_DIALOG_BUTTONS = ["Reopen", "Restore", "Recover"]
FORCE_QUIT_TIMEOUT = 5.0


def _ensure_macos() -> None:
    if platform.system() != "Darwin":
        raise RuntimeError("Ableton app lifecycle helpers are macOS-only")


def _sync_install_if_needed() -> dict | None:
    """Install the latest remote script into Ableton when the current install is stale."""
    from .installer import get_install_status, install

    try:
        status = get_install_status()
    except Exception:
        return None

    if not status.get("ableton_found") or not status.get("source_found"):
        return status
    if not status.get("needs_install"):
        return status

    install_mode = status.get("install_mode")
    use_symlink = install_mode == "symlink"
    print(
        "LiveMCP remote script is {0}; installing the latest Ableton-side code before restart.".format(
            "missing" if not status.get("installed") else "out of sync"
        )
    )
    install(use_symlink=use_symlink)
    return get_install_status()


def _parse_ableton_label(label: str) -> tuple[tuple[int, ...], int, str]:
    match = re.search(r"Live (\d+(?:\.\d+)*) (.+)", label)
    if not match:
        return (0,), 0, label

    version = tuple(int(part) for part in match.group(1).split("."))
    edition = match.group(2).strip()
    return version, EDITION_PRIORITY.get(edition, 0), label


def find_ableton_app() -> str:
    """Return the preferred Ableton app name installed in /Applications."""
    _ensure_macos()
    applications_dir = Path("/Applications")
    app_paths = [app_path for app_path in applications_dir.glob("Ableton Live*.app") if app_path.is_dir()]
    if app_paths:
        return max(app_paths, key=lambda path: _parse_ableton_label(path.stem)).stem

    raise RuntimeError("Could not find an Ableton Live app in /Applications")


def _find_remote_script_dir(
    repo_root: Path | None = None,
    package_dir: Path | None = None,
) -> Path | None:
    candidates = []
    base_package_dir = package_dir or Path(__file__).resolve().parent
    candidates.append(base_package_dir / "remote_script")
    candidates.append(base_package_dir.parents[2] / "remote_script")
    if repo_root is not None:
        candidates.append(Path(repo_root) / "remote_script")

    seen = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_dir():
            return candidate
    return None


def clear_remote_script_pycache(repo_root: Path | None = None) -> None:
    """Clear remote script __pycache__ directories so Ableton loads fresh code."""
    remote_script_dir = _find_remote_script_dir(repo_root=repo_root)
    if remote_script_dir is None:
        return

    for cache_dir in remote_script_dir.rglob("__pycache__"):
        shutil.rmtree(cache_dir, ignore_errors=True)


def _version_key(path: Path) -> tuple[int, ...]:
    match = re.search(r"Live (\d+(?:\.\d+)*)", path.name)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _version_prefix_matches(version: tuple[int, ...], prefix: tuple[int, ...]) -> bool:
    return version[: len(prefix)] == prefix


def _version_from_app_name(app_name: str) -> tuple[int, ...]:
    return _parse_ableton_label(app_name.removeprefix("Ableton "))[0]


def find_ableton_preferences_dir(
    app_name: str | None = None,
    prefs_root: Path | None = None,
) -> Path | None:
    """Return the newest Ableton preferences directory, optionally scoped to an app version."""
    prefs_root = prefs_root or Path.home() / "Library" / "Preferences" / "Ableton"
    if not prefs_root.is_dir():
        return None

    candidates = [path for path in prefs_root.iterdir() if path.is_dir() and path.name.startswith("Live ")]
    if not candidates:
        return None

    if app_name is not None:
        requested_version = _version_from_app_name(app_name)
        version_matches = [
            path for path in candidates if _version_prefix_matches(_version_key(path), requested_version)
        ]
        if not version_matches:
            return None
        candidates = version_matches

    return max(candidates, key=_version_key)


def clear_recovery_state(app_name: str | None = None) -> None:
    """Remove recovery markers so Live starts without restore prompts."""
    prefs_dir = find_ableton_preferences_dir(app_name=app_name)
    if prefs_dir is None:
        return

    for file_name in RECOVERY_FILES:
        file_path = prefs_dir / file_name
        if file_path.exists():
            file_path.unlink()

    crash_dir = prefs_dir / "Crash"
    if crash_dir.is_dir():
        for child in crash_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


def _run_osascript(script: str) -> subprocess.CompletedProcess[str]:
    command = ["osascript", "-e", script]
    try:
        return subprocess.run(command, check=False, capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        # Callers poll, so a busy Live must not abort the whole quit or restart.
        return subprocess.CompletedProcess(command, 1, "", "osascript timed out")


def _launch_osascript(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["osascript", "-e", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _quote_applescript_list(values: list[str]) -> str:
    escaped = [value.replace('"', '\\"') for value in values]
    return "{" + ", ".join(f'"{value}"' for value in escaped) + "}"


def _click_dialog_button(button_names: list[str], pid: int | None = None) -> tuple[bool, str]:
    process = f"first process whose unix id is {pid}" if pid else f'process "{PROCESS_NAME}"'
    button_list = _quote_applescript_list(button_names)
    script = f"""
on click_first_matching_button(target_buttons)
    tell application "System Events"
        if not (exists ({process})) then
            return "process_missing"
        end if

        tell ({process})
            set ui_containers to {{}}

            repeat with current_window in windows
                set end of ui_containers to current_window
                try
                    repeat with current_sheet in sheets of current_window
                        set end of ui_containers to current_sheet
                    end repeat
                end try
            end repeat

            repeat with target_button in target_buttons
                repeat with current_container in ui_containers
                    try
                        if exists button (contents of target_button) of current_container then
                            click button (contents of target_button) of current_container
                            return contents of target_button
                        end if
                    end try
                end repeat
            end repeat
        end tell
    end tell

    return "none"
end click_first_matching_button

click_first_matching_button({button_list})
"""
    result = _run_osascript(script)
    output = (result.stdout or result.stderr or "").strip()
    return result.returncode == 0 and output not in {"", "none", "process_missing"}, output


def _raise_for_accessibility_error(message: str) -> None:
    if "assistive access" in message.lower():
        raise RuntimeError(
            "UI scripting could not inspect Ableton dialogs. Grant Accessibility access "
            "to your terminal/Codex app in System Settings > Privacy & Security > Accessibility."
        )


def wait_for_dialog(
    button_names: list[str], timeout: float, poll_interval: float = 1.0, *, pid: int | None = None
) -> str | None:
    """Poll for dialog buttons and click the first matching button."""
    deadline = time.time() + timeout
    last_error = ""

    while time.time() < deadline:
        clicked, result = _click_dialog_button(button_names, pid)
        if clicked:
            return result

        last_error = result
        time.sleep(poll_interval)

    _raise_for_accessibility_error(last_error)

    return None


def _dismiss_quit_dialog_via_livemcp(pid: int) -> bool:
    """Use the bridge only to detect a prompt. Button indices can change before dispatch."""
    try:
        dialog = _send_quick_command("get_application_dialog", {}, timeout=0.5)
    except (OSError, RuntimeError, ValueError):
        return False
    if dialog.get("open_dialog_count"):
        return _click_dialog_button(QUIT_DIALOG_BUTTONS, pid)[0]
    return False


def _live_pid(app_name: str) -> int | None:
    """Only target a single process running the selected app's executable."""
    executable = f"/Applications/{app_name}.app/Contents/MacOS/{PROCESS_NAME}"
    result = subprocess.run(
        ["ps", "-axwwo", "pid=,comm="], check=True, capture_output=True, text=True, timeout=3
    )
    matches = []
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) == 2 and fields[1] == executable:
            matches.append(int(fields[0]))
    if len(matches) > 1:
        raise RuntimeError(f"Multiple instances of {app_name} are running. Quit Live manually.")
    return matches[0] if matches else None


def is_process_running(app_name: str | None = None, pid: int | None = None) -> bool:
    """Return whether the selected Ableton instance is still running."""
    current = _live_pid(app_name or find_ableton_app())
    return current is not None and (pid is None or current == pid)


def _send_quick_command(
    command_type: str, params: dict, timeout: float = 2.0,
    *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
) -> dict:
    """Send a one-off LiveMCP command with a short timeout.

    This avoids blocking the shared long-timeout connection while Live is quitting.
    """
    request_id = 1
    payload = json.dumps({"id": request_id, "type": command_type, "params": params}).encode("utf-8")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        deadline = time.monotonic() + timeout
        sock.settimeout(timeout)
        sock.connect((host, port))
        sock.sendall(payload + MESSAGE_TERMINATOR)

        buffer = b""
        while MESSAGE_TERMINATOR not in buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for LiveMCP")
            sock.settimeout(remaining)
            chunk = sock.recv(RECV_SIZE)
            if not chunk:
                raise ConnectionError("Remote script closed the connection")
            buffer += chunk

    message, _, _ = buffer.partition(MESSAGE_TERMINATOR)
    if not message:
        raise ConnectionError("Remote script returned an empty response")
    response = json.loads(message.decode("utf-8"))
    if not isinstance(response, dict) or response.get("status") not in ("success", "error"):
        raise ConnectionError("Invalid LiveMCP response")
    if response.get("id") is not None and response.get("id") != request_id:
        raise ConnectionError(
            "Mismatched response id: expected {0}, got {1}".format(request_id, response.get("id"))
        )

    if response.get("status") == "error":
        error_msg = response.get("error") or response.get("message", "Unknown error")
        raise RuntimeError(error_msg)

    result = response.get("result")
    if not isinstance(result, dict):
        raise ConnectionError("Invalid LiveMCP result")
    return result


def wait_for_process_exit(timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not is_process_running():
            return True
        time.sleep(1)
    return not is_process_running()


def force_kill(pid: int) -> None:
    os.kill(pid, signal.SIGKILL)


def launch_ableton(app_name: str | None = None) -> str:
    """Launch the detected Ableton app."""
    app_name = app_name or find_ableton_app()
    subprocess.run(["open", "-a", app_name], check=True, timeout=15)
    return app_name


def quit_ableton(force: bool = False, app_name: str | None = None) -> None:
    """Request a normal quit. Only explicit force permits discarding unsaved work."""
    app_name = app_name or find_ableton_app()
    pid = _live_pid(app_name)
    if pid is None:
        return
    _launch_osascript(f'tell application "{app_name}" to quit')
    time.sleep(0.5)

    exit_timeout = FORCE_QUIT_TIMEOUT if force else 15
    deadline = time.time() + exit_timeout
    last_ui_error = ""
    while time.time() < deadline:
        if not is_process_running(app_name, pid):
            return
        if not force:
            time.sleep(0.25)
            continue

        if _dismiss_quit_dialog_via_livemcp(pid):
            time.sleep(0.25)
            continue

        try:
            if wait_for_dialog(QUIT_DIALOG_BUTTONS, timeout=0.5, poll_interval=0.1, pid=pid):
                time.sleep(0.25)
                continue
        except RuntimeError as exc:
            last_ui_error = str(exc)

        time.sleep(0.1)

    if not is_process_running(app_name, pid):
        return

    if force:
        force_kill(pid)
        time.sleep(2)
        if not is_process_running(app_name, pid):
            return

    if last_ui_error:
        raise RuntimeError(last_ui_error)

    raise RuntimeError(
        "Ableton did not exit after the quit request. "
        "A save dialog may still be open or UI scripting may be unavailable."
    )


def _verify_listener(app_name: str, port: int, timeout: float) -> None:
    """Match the IPv4 listener to the exact app executable, including its version."""
    pid = _live_pid(app_name)
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", f"-i4TCP:{port}", "-sTCP:LISTEN", "-Fp"],
            capture_output=True, text=True, timeout=timeout, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not verify the LiveMCP listener on port {port}.") from exc
    owners = {line[1:] for line in result.stdout.splitlines() if line.startswith("p")}
    if pid is None or owners != {str(pid)}:
        raise RuntimeError(
            f"Port {port} is not owned by {app_name}. Quit other Live instances and retry."
        )


def wait_for_livemcp_socket(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 120,
    poll_interval: float = 2,
    dialog_button_names: list[str] | None = None,
    app_name: str | None = None,
) -> bool:
    """Wait for a LiveMCP reply and verify the selected app owns the listener."""
    deadline = time.time() + timeout
    last_dialog_error = ""

    while time.time() < deadline:
        if dialog_button_names:
            pid = _live_pid(app_name) if app_name else None
            if pid is not None or app_name is None:
                _, last_dialog_error = _click_dialog_button(dialog_button_names, pid)

        ready = False
        try:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                info = _send_quick_command(
                    "get_livemcp_info", {}, timeout=min(6.0, remaining), host=host, port=port
                )
                version = info.get("protocol_version")
                if info.get("transport") == "tcp-json-lines" and type(version) is int and version > 0:
                    ready = True
            except RuntimeError as exc:
                # Version 1 predates capability negotiation.
                remaining = deadline - time.time()
                if "Unknown command: get_livemcp_info" in str(exc) and remaining > 0:
                    session = _send_quick_command(
                        "get_session_info", {}, timeout=min(2.0, remaining), host=host, port=port
                    )
                    if {"tempo", "track_count", "is_playing"} <= session.keys():
                        ready = True
        except (OSError, RuntimeError, ValueError):
            pass
        if ready:
            if app_name is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                _verify_listener(app_name, port, min(3.0, remaining))
            return True
        time.sleep(min(poll_interval, max(0, deadline - time.time())))

    _raise_for_accessibility_error(last_dialog_error)
    return False


def restart_ableton(*, force: bool = False) -> str:
    """Restart Ableton with fresh remote-script bytecode and wait for LiveMCP."""
    app_name = find_ableton_app()
    if is_process_running(app_name):
        quit_ableton(force=force, app_name=app_name)

    _sync_install_if_needed()
    clear_remote_script_pycache()
    launch_ableton(app_name=app_name)
    if not wait_for_livemcp_socket(dialog_button_names=STARTUP_DIALOG_BUTTONS, app_name=app_name):
        raise RuntimeError(
            f"LiveMCP socket {DEFAULT_HOST}:{DEFAULT_PORT} did not become ready after restart"
        )
    return app_name
