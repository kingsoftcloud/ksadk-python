"""Terminal background detection and message surface styling."""

from __future__ import annotations

import time

_TERMINAL_BG_PROBED = False
_TERMINAL_BG: tuple[int, int, int] | None = None


def _parse_terminal_rgb(response: str) -> tuple[int, int, int] | None:
    """Parse OSC 11 ``rgb:rrrr/gggg/bbbb`` or ``#rrggbb`` responses."""
    import re

    match = re.search(r"(?:rgb:)([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", response)
    if match:
        channels: list[int] = []
        for value in match.groups():
            maximum = (16 ** len(value)) - 1
            channels.append(int(int(value, 16) / maximum * 255) if maximum else 0)
        return channels[0], channels[1], channels[2]
    match = re.search(r"#([0-9a-fA-F]{6})", response)
    if match:
        value = match.group(1)
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    return None


def _terminal_background() -> tuple[int, int, int] | None:
    """Query the terminal default background using OSC 11."""
    global _TERMINAL_BG, _TERMINAL_BG_PROBED
    if _TERMINAL_BG_PROBED:
        return _TERMINAL_BG
    _TERMINAL_BG_PROBED = True

    try:
        import fcntl
        import os
        import select
        import sys
        import termios
        import tty

        if os.name != "posix" or os.getenv("TERM", "") == "dumb":
            return None
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            return None
        fd = sys.stdin.fileno()
        previous_termios = termios.tcgetattr(fd)
        previous_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        data = bytearray()
        try:
            tty.setcbreak(fd)
            fcntl.fcntl(fd, fcntl.F_SETFL, previous_flags | os.O_NONBLOCK)
            sys.stdout.write("\x1b]11;?\x1b\\")
            sys.stdout.flush()
            deadline = time.monotonic() + 0.12
            while time.monotonic() < deadline:
                readable, _, _ = select.select([fd], [], [], deadline - time.monotonic())
                if not readable:
                    break
                try:
                    chunk = os.read(fd, 128)
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                data.extend(chunk)
                if b"\x07" in data or b"\x1b\\" in data:
                    break
        finally:
            fcntl.fcntl(fd, fcntl.F_SETFL, previous_flags)
            termios.tcsetattr(fd, termios.TCSADRAIN, previous_termios)
        _TERMINAL_BG = _parse_terminal_rgb(data.decode("ascii", errors="ignore"))
    except Exception:
        _TERMINAL_BG = None
    return _TERMINAL_BG


def _message_surface_rgb(
    background: tuple[int, int, int] | None,
    *,
    composer: bool = False,
) -> tuple[int, int, int] | None:
    """Blend message/composer surface blend for light and dark terminals."""
    if background is None:
        return None
    r, g, b = background
    is_light = (0.299 * r + 0.587 * g + 0.114 * b) > 128.0
    top = (0, 0, 0) if is_light else (255, 255, 255)
    # Keep Codex's 4% user-message blend. The composer spans the whole width,
    # so 4% black on a light terminal is visually imperceptible; 8% gives the
    # input surface a stable edge without introducing a border.
    alpha = 0.08 if is_light and composer else 0.04 if is_light else 0.12
    return (
        int(top[0] * alpha + background[0] * (1.0 - alpha)),
        int(top[1] * alpha + background[1] * (1.0 - alpha)),
        int(top[2] * alpha + background[2] * (1.0 - alpha)),
    )


def _message_surface_style(background: tuple[int, int, int] | None) -> str:
    blended = _message_surface_rgb(background, composer=True)
    if blended is None:
        return ""
    return f"bg:#{blended[0]:02x}{blended[1]:02x}{blended[2]:02x}"


def _terminal_clear_sequence() -> str:
    """Reset the inline viewport and purge terminal scrollback, like Codex ``/clear``."""
    return "\x1b[r\x1b[0m\x1b[H\x1b[2J\x1b[3J\x1b[H"
