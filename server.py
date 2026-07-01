#!/usr/bin/env python3
"""
QLab MCP Server — 即時連接 QLab 的 Model Context Protocol 伺服器

透過 OSC 協定與 QLab 通訊，提供以下功能：
- 查詢 workspace 狀態
- 列出/搜尋 Cue
- 播放/停止/暫停 Cue
- 建立新 Cue
- 修改 Cue 屬性
- 送任意 OSC 指令
"""

import json
import os
import threading
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from pythonosc import udp_client, dispatcher, osc_server

# --- Configuration ---
QLAB_HOST = os.environ.get("QLAB_HOST", "127.0.0.1")
QLAB_SEND_PORT = int(os.environ.get("QLAB_SEND_PORT", "53000"))
QLAB_RECV_PORT = int(os.environ.get("QLAB_RECV_PORT", "53001"))
QLAB_PASSCODE = os.environ.get("QLAB_PASSCODE", "")

# --- OSC Reply Store ---
_replies: dict[str, Any] = {}
_reply_event = threading.Event()


def _handle_reply(address: str, *args):
    """Handle incoming OSC replies from QLab."""
    try:
        # QLab sends JSON replies
        if args and isinstance(args[0], str):
            try:
                data = json.loads(args[0])
                _replies[data.get("address", address)] = data
            except json.JSONDecodeError:
                _replies[address] = {"address": address, "data": args[0]}
        else:
            _replies[address] = {"address": address, "data": args}
    except Exception:
        _replies[address] = {"address": address, "data": str(args)}
    _reply_event.set()


def _start_listener():
    """Start the OSC reply listener in a background thread."""
    disp = dispatcher.Dispatcher()
    disp.set_default_handler(_handle_reply)
    try:
        server = osc_server.ThreadingOSCUDPServer(
            ("0.0.0.0", QLAB_RECV_PORT), disp
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server
    except OSError:
        # Port already in use — listener may already be running
        return None


def _send_and_wait(client: udp_client.SimpleUDPClient, address: str,
                   args=None, timeout: float = 2.0) -> dict | None:
    """Send an OSC message and wait for a reply."""
    _reply_event.clear()
    _replies.clear()

    if args is not None:
        if isinstance(args, list):
            client.send_message(address, args)
        else:
            client.send_message(address, args)
    else:
        client.send_message(address, None)

    _reply_event.wait(timeout=timeout)
    time.sleep(0.05)  # Brief pause for all reply data

    # Find matching reply
    for key, val in _replies.items():
        if address.rstrip("?") in key or "reply" in key:
            return val

    # Return whatever we got
    if _replies:
        return list(_replies.values())[0]
    return None


def _get_client() -> udp_client.SimpleUDPClient:
    """Create an OSC client for QLab."""
    client = udp_client.SimpleUDPClient(QLAB_HOST, QLAB_SEND_PORT)
    if QLAB_PASSCODE:
        client.send_message("/connect", QLAB_PASSCODE)
        time.sleep(0.1)
    return client


# --- Start listener on import ---
_listener = _start_listener()

# --- MCP Server ---
mcp = FastMCP(
    "qlab",
    instructions=(
        "QLab Show Control MCP Server. "
        "Connect to QLab via OSC to control cues, query workspace state, "
        "and manage live show playback. "
        "QLab must be running with OSC enabled (Settings → OSC)."
    ),
)


# ============================
# Workspace Tools
# ============================

@mcp.tool()
def workspace_info() -> str:
    """Get current QLab workspace information: name, running cues, and status."""
    client = _get_client()
    results = {}

    # Workspace name
    reply = _send_and_wait(client, "/workspace/name")
    if reply:
        results["name"] = reply.get("data", "unknown")

    # Running cues
    reply = _send_and_wait(client, "/workspace/runningOrPausedCues")
    if reply:
        results["running_or_paused"] = reply.get("data", [])

    if not results:
        return "無法連接 QLab。請確認 QLab 已開啟且 OSC 已啟用 (Settings → OSC, port 53000)。"

    return json.dumps(results, ensure_ascii=False, indent=2)


@mcp.tool()
def list_cues(cue_list_number: str = "") -> str:
    """
    List all cues in the current workspace or a specific cue list.

    Args:
        cue_list_number: Optional cue list number. Empty for all cue lists.
    """
    client = _get_client()

    if cue_list_number:
        reply = _send_and_wait(client, f"/cue/{cue_list_number}/children")
    else:
        reply = _send_and_wait(client, "/cueLists")

    if reply and reply.get("data"):
        return json.dumps(reply["data"], ensure_ascii=False, indent=2)
    return "無法取得 Cue 列表。"


@mcp.tool()
def search_cues(query: str) -> str:
    """
    Search for cues by name or number.

    Args:
        query: Search text to match against cue names and numbers.
    """
    client = _get_client()

    # Get all cue lists first
    reply = _send_and_wait(client, "/cueLists")
    if not reply or not reply.get("data"):
        return "無法取得 Cue 列表。"

    # QLab doesn't have a native search OSC command,
    # so we search through the cue list data
    data = reply.get("data", [])
    results = []

    def search_recursive(cues, query_lower):
        if not isinstance(cues, list):
            return
        for cue in cues:
            if not isinstance(cue, dict):
                continue
            name = cue.get("listName", cue.get("name", ""))
            number = cue.get("number", "")
            if query_lower in name.lower() or query_lower in number.lower():
                results.append({
                    "number": number,
                    "name": name,
                    "type": cue.get("type", ""),
                    "uniqueID": cue.get("uniqueID", ""),
                    "armed": cue.get("armed", True),
                    "colorName": cue.get("colorName", ""),
                })
            # Search children
            if "cues" in cue:
                search_recursive(cue["cues"], query_lower)

    search_recursive(data, query.lower())

    if results:
        return json.dumps(results, ensure_ascii=False, indent=2)
    return f"找不到符合 '{query}' 的 Cue。"


# ============================
# Cue Query Tools
# ============================

@mcp.tool()
def get_cue_info(cue_number: str) -> str:
    """
    Get detailed information about a specific cue.

    Args:
        cue_number: The cue number (e.g., "1-1", "MA2-CUE1").
    """
    client = _get_client()
    info = {}

    properties = [
        "name", "number", "type", "colorName", "armed",
        "duration", "preWait", "postWait", "continueMode",
        "isRunning", "isPaused", "isBroken", "isLoaded",
        "notes", "flagged",
    ]

    for prop in properties:
        reply = _send_and_wait(client, f"/cue/{cue_number}/{prop}", timeout=0.5)
        if reply and "data" in reply:
            info[prop] = reply["data"]

    if not info:
        return f"找不到 Cue '{cue_number}'。"

    return json.dumps(info, ensure_ascii=False, indent=2)


@mcp.tool()
def get_running_cues() -> str:
    """Get all currently running or paused cues."""
    client = _get_client()
    reply = _send_and_wait(client, "/workspace/runningOrPausedCues")
    if reply and reply.get("data"):
        return json.dumps(reply["data"], ensure_ascii=False, indent=2)
    return "目前沒有正在播放或暫停的 Cue。"


@mcp.tool()
def get_playback_position() -> str:
    """Get the current playback position (which cue is next)."""
    client = _get_client()
    reply = _send_and_wait(client, "/playbackPosition")
    if reply and reply.get("data"):
        return json.dumps(reply["data"], ensure_ascii=False, indent=2)
    return "無法取得播放位置。"


# ============================
# Playback Control Tools
# ============================

@mcp.tool()
def go() -> str:
    """Trigger GO — execute the cue at the current playback position."""
    client = _get_client()
    client.send_message("/go", None)
    return "GO 已觸發。"


@mcp.tool()
def start_cue(cue_number: str) -> str:
    """
    Start (play) a specific cue.

    Args:
        cue_number: The cue number to start (e.g., "1-1").
    """
    client = _get_client()
    client.send_message(f"/cue/{cue_number}/start", None)
    return f"Cue '{cue_number}' 已觸發播放。"


@mcp.tool()
def stop_cue(cue_number: str = "") -> str:
    """
    Stop a specific cue, or stop all cues if no number given.

    Args:
        cue_number: The cue number to stop. Empty to stop all.
    """
    client = _get_client()
    if cue_number:
        client.send_message(f"/cue/{cue_number}/stop", None)
        return f"Cue '{cue_number}' 已停止。"
    else:
        client.send_message("/stop", None)
        return "所有 Cue 已停止。"


@mcp.tool()
def pause_cue(cue_number: str = "") -> str:
    """
    Pause a specific cue, or pause all cues if no number given.

    Args:
        cue_number: The cue number to pause. Empty to pause all.
    """
    client = _get_client()
    if cue_number:
        client.send_message(f"/cue/{cue_number}/pause", None)
        return f"Cue '{cue_number}' 已暫停。"
    else:
        client.send_message("/pause", None)
        return "所有 Cue 已暫停。"


@mcp.tool()
def resume_cue(cue_number: str = "") -> str:
    """
    Resume a specific cue, or resume all cues if no number given.

    Args:
        cue_number: The cue number to resume. Empty to resume all.
    """
    client = _get_client()
    if cue_number:
        client.send_message(f"/cue/{cue_number}/resume", None)
        return f"Cue '{cue_number}' 已繼續播放。"
    else:
        client.send_message("/resume", None)
        return "所有 Cue 已繼續播放。"


@mcp.tool()
def panic() -> str:
    """PANIC — hard stop all cues and reset. Use in emergencies."""
    client = _get_client()
    client.send_message("/panic", None)
    return "⚠️ PANIC 已觸發 — 所有 Cue 已強制停止並重設。"


@mcp.tool()
def reset_cue(cue_number: str = "") -> str:
    """
    Reset a specific cue, or reset all cues if no number given.

    Args:
        cue_number: The cue number to reset. Empty to reset all.
    """
    client = _get_client()
    if cue_number:
        client.send_message(f"/cue/{cue_number}/reset", None)
        return f"Cue '{cue_number}' 已重設。"
    else:
        client.send_message("/reset", None)
        return "所有 Cue 已重設。"


# ============================
# Cue Creation Tools
# ============================

@mcp.tool()
def create_cue(
    cue_type: str,
    name: str = "",
    number: str = "",
    color: str = "",
    pre_wait: float = -1,
    post_wait: float = -1,
    continue_mode: int = -1,
) -> str:
    """
    Create a new cue in QLab.

    Args:
        cue_type: Type of cue: audio, video, fade, group, script, memo, network, midi, start, stop, wait, light, text, timecode.
        name: Display name for the cue.
        number: Cue number (e.g., "1-1", "MA2-CUE1").
        color: Color: none, red, orange, green, blue, purple.
        pre_wait: Pre-wait time in seconds (-1 to skip).
        post_wait: Post-wait time in seconds (-1 to skip).
        continue_mode: 0=don't continue, 1=auto_continue, 2=auto_follow (-1 to skip).
    """
    client = _get_client()

    # Create the cue
    client.send_message("/new", cue_type)
    time.sleep(0.1)

    # Set properties on the selected (newly created) cue
    if number:
        client.send_message("/cue/selected/number", number)
        time.sleep(0.05)
    if name:
        client.send_message("/cue/selected/name", name)
        time.sleep(0.05)
    if color:
        client.send_message("/cue/selected/colorName", color)
        time.sleep(0.05)
    if pre_wait >= 0:
        client.send_message("/cue/selected/preWait", float(pre_wait))
        time.sleep(0.05)
    if post_wait >= 0:
        client.send_message("/cue/selected/postWait", float(post_wait))
        time.sleep(0.05)
    if continue_mode >= 0:
        client.send_message("/cue/selected/continueMode", int(continue_mode))
        time.sleep(0.05)

    parts = [f"已建立 {cue_type} Cue"]
    if number:
        parts.append(f"編號: {number}")
    if name:
        parts.append(f"名稱: {name}")

    return "，".join(parts) + "。"


# ============================
# Cue Property Modification
# ============================

@mcp.tool()
def set_cue_property(cue_number: str, property_name: str, value: str) -> str:
    """
    Set a property on an existing cue.

    Args:
        cue_number: The cue number to modify.
        property_name: Property name: name, number, colorName, armed, preWait, postWait, duration, continueMode, notes, flagged, rate, infiniteLoop, opacity, layer, fullScreen, patch, sliderLevel.
        value: The value to set. For numeric properties, provide a number string. For boolean, use "true"/"false" or "1"/"0".
    """
    client = _get_client()

    # Convert value to appropriate type
    float_props = {"preWait", "postWait", "duration", "rate", "opacity"}
    int_props = {"continueMode", "layer", "patch", "surface"}
    bool_props = {"armed", "flagged", "infiniteLoop", "fullScreen"}

    if property_name in float_props:
        converted = float(value)
    elif property_name in int_props:
        converted = int(value)
    elif property_name in bool_props:
        converted = 1 if value.lower() in ("true", "1", "yes") else 0
    elif property_name == "sliderLevel":
        # Expect "index dB" format, e.g., "0 -6.0"
        parts = value.split()
        client.send_message(
            f"/cue/{cue_number}/sliderLevel",
            [int(parts[0]), float(parts[1])]
        )
        return f"Cue '{cue_number}' sliderLevel 已設定。"
    else:
        converted = value

    client.send_message(f"/cue/{cue_number}/{property_name}", converted)
    return f"Cue '{cue_number}' 的 {property_name} 已設為 {value}。"


@mcp.tool()
def arm_cue(cue_number: str, armed: bool = True) -> str:
    """
    Arm or disarm a cue.

    Args:
        cue_number: The cue number.
        armed: True to arm, False to disarm.
    """
    client = _get_client()
    client.send_message(f"/cue/{cue_number}/armed", 1 if armed else 0)
    status = "armed" if armed else "disarmed"
    return f"Cue '{cue_number}' 已 {status}。"


# ============================
# Navigation
# ============================

@mcp.tool()
def move_playback(direction: str) -> str:
    """
    Move the playback position.

    Args:
        direction: "next" to move forward, "previous" to move backward.
    """
    client = _get_client()
    if direction.lower() in ("next", "forward", "下一個"):
        client.send_message("/playbackPosition/next", None)
        return "Playback position 已移到下一個 Cue。"
    elif direction.lower() in ("previous", "prev", "back", "上一個"):
        client.send_message("/playbackPosition/previous", None)
        return "Playback position 已移到上一個 Cue。"
    else:
        return f"未知方向: {direction}。請用 'next' 或 'previous'。"


# ============================
# Raw OSC Tool
# ============================

@mcp.tool()
def send_osc(address: str, args: str = "") -> str:
    """
    Send a raw OSC message to QLab. For advanced use.

    Args:
        address: OSC address path (e.g., "/cue/1-1/start").
        args: Optional arguments, space-separated. Prefix with f: for float, i: for int, s: for string. Example: "f:0.5" or "i:1" or "hello".
    """
    client = _get_client()

    if not args:
        client.send_message(address, None)
    else:
        parsed = []
        for arg in args.split():
            if arg.startswith("f:"):
                parsed.append(float(arg[2:]))
            elif arg.startswith("i:"):
                parsed.append(int(arg[2:]))
            elif arg.startswith("s:"):
                parsed.append(arg[2:])
            else:
                # Auto-detect
                try:
                    parsed.append(float(arg))
                except ValueError:
                    parsed.append(arg)

        if len(parsed) == 1:
            client.send_message(address, parsed[0])
        else:
            client.send_message(address, parsed)

    # Try to get a reply
    reply = _send_and_wait(client, address, timeout=0.5)
    if reply:
        return json.dumps(reply, ensure_ascii=False, indent=2)
    return f"已送出 OSC: {address} {args}"


# ============================
# AppleScript Execution
# ============================

@mcp.tool()
def run_applescript(script: str) -> str:
    """
    Execute an AppleScript command targeting QLab. The script is automatically
    wrapped in 'tell application "QLab" / tell front workspace'.

    Args:
        script: The AppleScript body to execute inside the QLab tell block.
              Example: 'start cue "1-1"' or 'set q name of cue "1-1" to "New Name"'
    """
    import subprocess

    full_script = f'''
tell application "QLab"
    tell front workspace
        {script}
    end tell
end tell
'''

    result = subprocess.run(
        ["osascript", "-e", full_script],
        capture_output=True, text=True, timeout=10
    )

    if result.returncode == 0:
        output = result.stdout.strip()
        return output if output else "AppleScript 執行成功。"
    else:
        return f"AppleScript 錯誤: {result.stderr.strip()}"


# ============================
# Entry Point
# ============================

if __name__ == "__main__":
    mcp.run()
