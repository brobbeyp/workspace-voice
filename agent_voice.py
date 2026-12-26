"""Reads one Herdr agent's replies aloud: which agent is on, its waiting replies, and the text to speak.

Command line, used by the button in Herdr:
    agent_voice.py toggle <terminal> <name>
"""

import contextlib
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap
import time
from uuid import uuid4

from settings import APP_DATA


FOLDER = APP_DATA / "agent-voice"
APP = Path(__file__).resolve().with_name("app.py")
KEEP_AGENT = "--keep-agent"  # Tells the app that it was opened for the agent in agent.json
MUTEX = os.getenv("WORKSPACE_VOICE_MUTEX", r"Local\WorkspaceVoice")  # speak.ps1 looks for the same name
TERMINAL = re.compile(r"t[0-9a-z]{1,15}")  # Terminals on other machines look like "vps/t7"
LOCK_TIMEOUT = 5000  # Milliseconds
SPEECH_LIMIT = 1500
EARLIEST_CUT = 1000  # A long reply with no sentence end after this is cut between words instead
PIECE_LIMIT = 150  # Characters; keeps the audio for one under 1 MiB, the largest message the connection accepts
REST_ON_SCREEN = "The rest is on screen."

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel.CreateMutexW.restype = wintypes.HANDLE
kernel.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel.OpenMutexW.restype = wintypes.HANDLE
kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel.WaitForSingleObject.restype = wintypes.DWORD
kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel.CloseHandle.argtypes = [wintypes.HANDLE]
SYNCHRONIZE = 0x100000
OWNED = (0x0, 0x80)  # Signaled, or abandoned by a program that crashed

app_mutex = None  # Held while this program is the running app


# One window

def own_mutex(name, timeout=0):
    """Take a named mutex for this thread. Returns its handle, or None if another program keeps it."""
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if kernel.WaitForSingleObject(handle, timeout) in OWNED:
        return handle
    kernel.CloseHandle(handle)
    return None


def free_mutex(handle):
    kernel.ReleaseMutex(handle)
    kernel.CloseHandle(handle)


@contextlib.contextmanager
def state_lock():
    """Keep opening, closing, on and off from overlapping. A stuck holder only delays the others.
    The thread holding it can take it again."""
    handle = own_mutex(MUTEX + "-state", LOCK_TIMEOUT)
    try:
        yield
    finally:
        if handle:
            free_mutex(handle)


def app_running():
    # Owning the mutex is what counts: the hook opens it for a moment to see whether it exists
    handle = kernel.OpenMutexW(SYNCHRONIZE, False, MUTEX)
    if not handle:
        return False
    if kernel.WaitForSingleObject(handle, 0) in OWNED:
        free_mutex(handle)
        return False
    kernel.CloseHandle(handle)
    return True


def open_app(keep_agent):
    """Become the one running app, starting off unless opened for an agent. Returns False if one is already open."""
    global app_mutex
    with state_lock():
        app_mutex = own_mutex(MUTEX)
        if app_mutex is None:
            return False
        if not keep_agent:
            clear()
        return True


def close_app():
    global app_mutex
    with state_lock():
        clear()
        if app_mutex is not None:
            free_mutex(app_mutex)
            app_mutex = None


def show_window(timeout=5):
    """Bring the open window forward, waiting for it if it is still starting."""
    user = ctypes.WinDLL("user32")
    user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowW.restype = wintypes.HWND
    for function in (user.IsIconic, user.SetForegroundWindow):
        function.argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    deadline = time.monotonic() + timeout
    while not (window := user.FindWindowW("TkTopLevel", "Workspace Voice")):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    if user.IsIconic(window):
        user.ShowWindow(window, 9)  # SW_RESTORE
    user.SetForegroundWindow(window)
    return True


# Which agent is on, and its replies

def patiently(change):
    """Retry a file change that fails because another program is reading the file at that moment."""
    for _ in range(20):
        try:
            return change()
        except PermissionError:
            time.sleep(0.02)
    return change()


def clear():
    """Turn off and drop waiting replies."""
    for path in [FOLDER / "agent.json", *FOLDER.glob("agent-*.tmp"), *FOLDER.glob("reply-*")]:
        with contextlib.suppress(OSError):
            patiently(lambda: path.unlink(missing_ok=True))


def read_agent():
    """Return the agent that is on as {"terminal", "name"}, or None. Raises OSError if it can't be read now."""
    try:
        agent = json.loads((FOLDER / "agent.json").read_bytes())
        if TERMINAL.fullmatch(agent["terminal"]) and isinstance(agent["name"], str):
            return {"terminal": agent["terminal"], "name": agent["name"]}
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        pass
    return None


def turn_on(terminal, name):
    """Choose the agent to read, opening the app if needed."""
    if not TERMINAL.fullmatch(terminal):
        raise ValueError("Not a terminal on this computer")
    name = " ".join(name.split())[:80] or terminal
    with state_lock():
        clear()
        FOLDER.mkdir(parents=True, exist_ok=True)
        pending = FOLDER / f"agent-{uuid4().hex}.tmp"
        try:
            pending.write_text(json.dumps({"terminal": terminal, "name": name}), encoding="utf-8")
            patiently(lambda: pending.replace(FOLDER / "agent.json"))
        finally:
            pending.unlink(missing_ok=True)
        if not app_running():
            try:
                start_app()
            except OSError:
                clear()
                raise


def turn_off(terminal=None):
    """Turn off, or only if this terminal is still the one that is on. Returns whether it did."""
    with state_lock():
        if terminal is not None and (patiently(read_agent) or {}).get("terminal") != terminal:
            return False
        patiently(lambda: (FOLDER / "agent.json").unlink(missing_ok=True))
        clear()
        return True


def toggle(terminal, name):
    """Turn this agent off if it is being read now, or else on. The button in Herdr can show an older state."""
    with state_lock():
        if not (app_running() and turn_off(terminal)):
            turn_on(terminal, name)


def take_replies(terminal):
    """Delete every waiting reply and return the newest text from this terminal, or None."""
    waiting = []
    for path in FOLDER.glob("reply-*.json"):
        with contextlib.suppress(OSError):
            waiting.append((path.stat().st_mtime_ns, path))
    newest = None
    for _, path in sorted(waiting):
        try:
            data = path.read_bytes()
            path.unlink()  # Before use, so a reply that can't be deleted yet is never read twice
        except OSError:
            continue
        try:
            reply = json.loads(data)
            if reply["terminal"] == terminal and isinstance(reply["text"], str):
                newest = reply["text"]
        except (KeyError, TypeError, ValueError):
            pass
    return newest


# Starting the app

def app_command():
    """Return the command and environment that open the app, choosing Python as its launcher does."""
    environment = dict(os.environ)
    python = APP_DATA / "venv/Scripts/pythonw.exe"
    if not python.is_file():
        python = Path("C:/Python313/pythonw.exe")
        packages = next((folder for parent in APP.parents
                         if ((folder := parent / "Agents/.snapshot/workspace-voice-test-deps") / "sounddevice.py").is_file()),
                        None)
        if packages is None or not python.is_file():
            raise FileNotFoundError("Workspace Voice needs Python and its audio dependencies")
        environment["PYTHONPATH"] = str(packages)
    return [str(python), "-B", str(APP), KEEP_AGENT], environment


def start_app():
    command, environment = app_command()
    options = dict(env=environment, cwd=APP.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, close_fds=True)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # Herdr may end everything in the job it ran this command in
        subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except PermissionError:  # The job doesn't allow leaving it
        subprocess.Popen(command, creationflags=flags, **options)


# Checking on the agent

def list_terminals():
    """Return what hc ls prints."""
    program = shutil.which("hc") or Path(os.environ["LOCALAPPDATA"]) / "Programs/herdr-core/hc.exe"
    return subprocess.run([str(program), "ls"], stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=True,
                          creationflags=subprocess.CREATE_NO_WINDOW).stdout


def agent_gone(terminal):
    """True only if Herdr answers and the terminal no longer runs Claude Code. Blocks, so call it off the main thread."""
    try:
        terminals = {item["address"]: item for item in json.loads(list_terminals())["terminals"]}
        found = terminals.get(terminal)
        return found is None or found["agent"] != "claude-code" or found["state"] != "live"
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return False


# Text to speak

FENCE = re.compile(r"\s*(?:>\s?)*(?:[-*+]\s+|\d+[.)]\s+)?(`{3,}(?=[^`]*$)|~{3,})")
TABLE_RULE = re.compile(r"\s*(?:\|\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?|:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?)\s*")
RULE = re.compile(r"\s*(?:([-*_])(?:\s*\1){2,}|=+|-+)\s*")
REFERENCE_LINK = re.compile(r"\s*\[[^\]]+\]:\s*\S+.*")
HEADING = re.compile(r"\s*#{1,6}\s+(.*?)(?:\s+#+)?\s*")
BULLET = re.compile(r"\s*(?:[-*+]|(\d+)[.)])\s+(?:\[[ xX]\]\s+)?(.*)")
TARGET = r"\((?:[^()]|\([^()]*\))*\)"
WEB_ADDRESS = re.compile(r"<?\b(?:https?://|www\.)[^\s<>]*[^\s<>.,;:!?)\]'\"*]>?", re.IGNORECASE)
LIST_NUMBER = re.compile(r"\d+\.\s")
ABBREVIATIONS = ("Dr", "Mr", "Mrs", "Ms", "Prof", "St", "No", "vs", "approx", r"[Ee]\.g", r"[Ii]\.e")
SENTENCE_END = re.compile("".join(rf"(?<!\b{word}(?=\.))" for word in ABBREVIATIONS) + r"[.!?…][\"')\]”’]*(?=\s|$)")


def speech_text(markdown):
    """Turn a Markdown reply into text to read aloud, or "" if nothing in it can be read."""
    parts = []
    length = 0
    for block in text_blocks(markdown):
        text = plain_text(block)
        if not any(character.isalnum() for character in text):
            continue
        if not re.search(r"[.!?:…][\"')\]”’]*$", text):
            text = text.rstrip(",;") + "."
        parts.append(text)
        length += len(text) + 1
        if length > SPEECH_LIMIT + 1:
            return shorten(parts)
    return " ".join(parts)


def shorten(parts):
    text = " ".join(parts)
    cut = start = 0
    for part in parts:
        number = LIST_NUMBER.match(part)
        for match in SENTENCE_END.finditer(part, number.end() if number else 0):
            if start + match.end() <= SPEECH_LIMIT:
                cut = start + match.end()
        start += len(part) + 1
    if cut >= EARLIEST_CUT:
        return f"{text[:cut]} {REST_ON_SCREEN}"
    return f"{text[:SPEECH_LIMIT].rsplit(None, 1)[0].rstrip('.,;:')}. {REST_ON_SCREEN}"


def speech_pieces(text):
    """Split text to speak into sentences, and long ones between words, each ending in a space."""
    start = 0
    for end in [*(match.end() for match in SENTENCE_END.finditer(text)), len(text)]:
        for piece in textwrap.wrap(text[start:end].strip(), PIECE_LIMIT, break_on_hyphens=False):
            yield piece + " "
        start = end


def text_blocks(markdown):
    """Yield each heading, list item and paragraph on one line, without code blocks or tables."""
    lines = markdown.splitlines()
    block = []
    fence = None
    table = False
    for index, line in enumerate(lines):
        if fence:
            closing = line.strip().lstrip("> ")
            if len(closing) >= len(fence) and not closing.strip(fence[0]):
                fence = None
            continue
        opening = FENCE.match(line)
        line = re.sub(r"^\s*(?:>\s?)+", "", line)
        table = "|" in line and (table or line.lstrip().startswith("|") and line.rstrip().endswith("|")
                                 or index + 1 < len(lines) and "|" in lines[index + 1]
                                 and TABLE_RULE.fullmatch(lines[index + 1].lstrip("> ")) is not None)
        heading = HEADING.fullmatch(line)
        bullet = BULLET.fullmatch(line)
        skipped = (opening or table or not line.strip() or RULE.fullmatch(line) or REFERENCE_LINK.fullmatch(line))
        if block and (skipped or heading or bullet):
            yield " ".join(block)
            block = []
        if opening:
            fence = opening[1]
        elif skipped:
            continue
        elif heading:
            yield heading[1]
        elif bullet:
            block = [f"{bullet[1]}. {bullet[2]}" if bullet[1] else bullet[2]]
        else:
            block.append(line.strip())
    if block:
        yield " ".join(block)


def plain_text(text):
    """Remove Markdown marks and web addresses, keeping the text of links and inline code."""
    text = text[:SPEECH_LIMIT * 4].replace("\0", "")
    kept = []

    def keep(match):
        kept.append(match[match.lastindex].strip())
        return f"\0{len(kept) - 1}\0"

    text = re.sub(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)|\\([!-/:-@\[-`{-~])", keep, text)
    text = re.sub(r"!?\[([^\[\]]*)\](?:" + TARGET + r"|\[[^\[\]]*\])", r"\1", text)
    text = re.sub(r"\[\[(?:[^\[\]|]*\|)?([^\[\]|]+)\]\]", r"\1", text)
    text = WEB_ADDRESS.sub("", text)
    for _ in range(2):  # Again for marks inside marks
        text = re.sub(r"(\*{1,3}|~~)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
        text = re.sub(r"(?<!\w)(_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", text)
    text = re.sub("\0(\\d+)\0", lambda match: kept[int(match[1])], text)
    text = WEB_ADDRESS.sub("", text)
    text = re.sub(r"\(\s*\)|<\s*>", "", text)
    text = re.sub(r"\s+([.,;:!?])(?=\s|$)", r"\1", text)
    return " ".join(text.split())


def main(arguments):
    try:
        if len(arguments) != 3 or arguments[0] != "toggle":
            raise ValueError("Use: agent_voice.py toggle <terminal> <name>")
        toggle(arguments[1], arguments[2])
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
