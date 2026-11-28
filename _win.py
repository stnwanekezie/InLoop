"""Windows-only calls for the native window: DPI, single instance, sound, theme, title bar.

Why: these need ``ctypes``/``winsound`` and must never break an import on Linux, so they are
imported inside the functions (Windows-only; viewmodel must import on Linux) and every function
degrades to a harmless no-op elsewhere. Stdlib only.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ERROR_ALREADY_EXISTS = 183
ASFW_ANY = 0xFFFFFFFF  # AllowSetForegroundWindow(ASFW_ANY): any process may take the foreground
SOUND_ALIAS = "SystemAsterisk"
PERSONALIZE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
DWMWA_USE_IMMERSIVE_DARK_MODE = 20  # 19 on Windows 10 builds before 20H1
DWMWA_DARK_MODE_OLD = 19
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = (
    76,
    77,
    78,
    79,
)

_mutex_handle: int | None = None  # kept alive for the life of the process


def is_windows() -> bool:
    """Return True on Windows."""
    return sys.platform == "win32"


def enable_dpi_awareness() -> None:
    """Make the process system-DPI aware (1, not 2: Tk 8.6 ignores WM_DPICHANGED)."""
    if not is_windows():
        return
    import ctypes  # Windows-only; viewmodel must import on Linux

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass  # already set, or an old Windows: the window is merely blurry


def mutex_name(data_dir: Path) -> str:
    """Return a per-data-dir ``Local\\`` mutex name (a fixture window must not block the real one)."""
    digest = hashlib.sha256(
        str(data_dir).lower().encode("utf-8", "replace")
    ).hexdigest()
    return f"Local\\attention-board-tk-{digest[:16]}"


def acquire_single_instance(data_dir: Path) -> bool:
    """Return True when this is the only instance; the handle is kept alive on success."""
    global _mutex_handle
    if not is_windows():
        return True
    import ctypes  # Windows-only; viewmodel must import on Linux
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, mutex_name(data_dir))
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return False
    _mutex_handle = handle
    return True


def allow_foreground() -> None:
    """Let the first instance take the foreground (called by the second one before exiting)."""
    if not is_windows():
        return
    import ctypes  # Windows-only; viewmodel must import on Linux

    try:
        ctypes.WinDLL("user32").AllowSetForegroundWindow(ASFW_ANY)
    except (OSError, AttributeError):
        pass


def play_chime(bell: object) -> None:
    """Play the system alias asynchronously; fall back to ``bell`` (a Tk ``bell`` callable)."""
    if is_windows():
        import winsound  # Windows-only; viewmodel must import on Linux

        try:
            winsound.PlaySound(SOUND_ALIAS, winsound.SND_ALIAS | winsound.SND_ASYNC)
            return
        except (RuntimeError, OSError):
            pass
    if callable(bell):
        bell()


def message_box(text: str, title: str = "InLoop") -> None:
    """Show a modal message (pythonw has no console to print to)."""
    if not is_windows():
        return
    import ctypes  # Windows-only; viewmodel must import on Linux

    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except (OSError, AttributeError):
        pass


def system_prefers_dark() -> bool:
    """Return True when Windows apps use the dark theme (``AppsUseLightTheme`` is 0)."""
    if not is_windows():
        return False
    import winreg  # Windows-only; viewmodel must import on Linux

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        return False  # key absent (old Windows): light is the safe default
    return value == 0


def set_dark_titlebar(child_hwnd: int, dark: bool) -> None:
    """Tint the native title bar dark or light; the Tk toplevel's frame is the parent of its HWND."""
    if not is_windows():
        return
    import ctypes  # Windows-only; viewmodel must import on Linux

    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetParent.restype = ctypes.c_void_p
        user32.GetParent.argtypes = [ctypes.c_void_p]
        hwnd = user32.GetParent(child_hwnd) or child_hwnd
        flag = ctypes.c_int(1 if dark else 0)
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_DARK_MODE_OLD):
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(flag), 4) == 0:
                return
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
        pass  # cosmetic only: the title bar just stays as Windows draws it


def virtual_screen() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) of the whole multi-monitor desktop, or None."""
    if not is_windows():
        return None
    import ctypes  # Windows-only; viewmodel must import on Linux

    try:
        metrics = ctypes.windll.user32.GetSystemMetrics
        left, top = metrics(SM_XVIRTUALSCREEN), metrics(SM_YVIRTUALSCREEN)
        width, height = metrics(SM_CXVIRTUALSCREEN), metrics(SM_CYVIRTUALSCREEN)
    except (OSError, AttributeError):
        return None
    if width <= 0 or height <= 0:
        return None
    return left, top, left + width, top + height
