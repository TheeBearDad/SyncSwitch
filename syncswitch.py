"""
SyncSwitch
==========

A small Windows tray app that turns NVIDIA G-SYNC on and off with a global
hotkey (default Ctrl+Alt+G). The hotkey can be changed from the tray menu.

How it works
------------
NVIDIA keeps the "Enable G-SYNC" switch in its driver settings database (the
same place NVIDIA Control Panel and NVIDIA Profile Inspector write to). This
app talks to that database through NVAPI, NVIDIA's own driver API, which ships
with every GeForce driver as nvapi64.dll. Nothing is patched or injected.

Settings it changes (names as shown in NVIDIA Profile Inspector):
    0x1194F158  GSYNC - Application Mode   0 off, 1 fullscreen, 2 fullscreen + windowed
    0x1094F1F7  GSYNC - Global Mode        same values

Where they are written: the base (global) profile, plus the active global
preset if it has its own copy. Recording NVIDIA Control Panel's "Set up G-SYNC"
page confirmed it writes the two mode settings there and nowhere else.
Programs (Control Panel included) read them when they start, so restart them
to see a change.

The on-screen G-SYNC indicator can't be changed that way: Control Panel switches
it through a private driver call. SyncSwitch instead picks Display > G-SYNC
Indicator from Control Panel's own menu (see ControlPanelIndicator).

Command line (handy for scripts / Stream Deck etc.):
    SyncSwitch.exe --toggle | --on | --off | --status
    SyncSwitch.exe --on --mode windowed
    SyncSwitch.exe --indicator on|off|toggle   (via NVIDIA Control Panel)
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import (
    CFUNCTYPE, POINTER, Structure, Union, byref, c_char, c_int, c_long,
    c_size_t, c_ssize_t, c_uint, c_uint8, c_uint16, c_uint32, c_uint64,
    c_void_p, c_wchar_p, sizeof,
)
from xml.sax.saxutils import escape as xml_escape

APP_NAME = "SyncSwitch"
APP_TITLE = "SyncSwitch"
APP_VERSION = "1.5"
IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# G-SYNC modes
# ---------------------------------------------------------------------------
MODE_OFF = 0
MODE_FULLSCREEN = 1
MODE_FULLSCREEN_WINDOWED = 2
MODE_NAMES = {
    MODE_OFF: "off",
    MODE_FULLSCREEN: "fullscreen only",
    MODE_FULLSCREEN_WINDOWED: "fullscreen and windowed",
}

# ---------------------------------------------------------------------------
# NVAPI definitions (verified against NVIDIA's public nvapi.h /
# nvapi_interface.h / NvApiDriverSettings.h)
# ---------------------------------------------------------------------------
NVAPI_OK = 0
NVAPI_NVIDIA_DEVICE_NOT_FOUND = -6
NVAPI_INVALID_USER_PRIVILEGE = -137
NVAPI_SETTING_NOT_FOUND = -160

# G-SYNC settings (IDs as listed by NVIDIA Profile Inspector / NvApiDriverSettings.h)
APP_MODE_ID = 0x1194F158        # GSYNC - Application Mode  (VRR_MODE)
GLOBAL_MODE_ID = 0x1094F1F7     # GSYNC - Global Mode       (VRRREQUESTSTATE)
MODE_IDS = (APP_MODE_ID, GLOBAL_MODE_ID)

NVDRS_DWORD_TYPE = 0
NVDRS_CURRENT_PROFILE_LOCATION = 0

_FUNC_IDS = {
    "Initialize": 0x0150E828,
    "Unload": 0xD22BDD7E,
    "GetErrorMessage": 0x6C2D048C,
    "DRS_CreateSession": 0x0694D52E,
    "DRS_DestroySession": 0xDAD9CFF8,
    "DRS_LoadSettings": 0x375DBD6B,
    "DRS_SaveSettings": 0xFCBC7E14,
    "DRS_GetBaseProfile": 0xDA8466A0,
    "DRS_GetCurrentGlobalProfile": 0x617BFF9F,
    "DRS_GetSetting": 0x73BF8338,
    "DRS_SetSetting": 0x577DD202,
}

NVAPI_UNICODE_STRING_MAX = 2048
NVAPI_BINARY_DATA_MAX = 4096


class NVDRS_BINARY_SETTING(Structure):
    _pack_ = 4
    _fields_ = [
        ("valueLength", c_uint32),
        ("valueData", c_uint8 * NVAPI_BINARY_DATA_MAX),
    ]


class _NVDRS_VALUE(Union):
    _pack_ = 4
    _fields_ = [
        ("u32", c_uint32),
        ("binary", NVDRS_BINARY_SETTING),
        ("wsz", c_uint16 * NVAPI_UNICODE_STRING_MAX),
        ("u64", c_uint64),
    ]


class NVDRS_SETTING(Structure):
    """NVDRS_SETTING_V1 (#pragma pack(4) in nvapi.h)."""
    _pack_ = 4
    _fields_ = [
        ("version", c_uint32),
        ("settingName", c_uint16 * NVAPI_UNICODE_STRING_MAX),
        ("settingId", c_uint32),
        ("settingType", c_int),
        ("settingLocation", c_int),
        ("isCurrentPredefined", c_uint32),
        ("isPredefinedValid", c_uint32),
        ("predefined", _NVDRS_VALUE),
        ("current", _NVDRS_VALUE),
    ]


# MAKE_NVAPI_VERSION(NVDRS_SETTING_V1, 1)
NVDRS_SETTING_VER1 = sizeof(NVDRS_SETTING) | (1 << 16)


class NvApiError(Exception):
    def __init__(self, func: str, status: int | None, text: str):
        self.func = func
        self.status = status
        super().__init__(f"{func} failed: {text}" + (f" ({status})" if status is not None else ""))


class NeedsAdminError(NvApiError):
    pass


class NvApi:
    """Minimal ctypes binding for the NVAPI driver-settings (DRS) functions."""

    def __init__(self) -> None:
        if not IS_WINDOWS:
            raise NvApiError("NVAPI", None, "only available on Windows")
        dll_name = "nvapi64.dll" if sizeof(c_void_p) == 8 else "nvapi.dll"
        try:
            dll = ctypes.CDLL(dll_name)
        except OSError:
            raise NvApiError("NVAPI", None,
                             f"{dll_name} not found - is an NVIDIA driver installed?")
        qi = dll.nvapi_QueryInterface
        qi.restype = c_void_p
        qi.argtypes = [c_uint32]

        def bind(name: str, *argtypes):
            ptr = qi(_FUNC_IDS[name])
            if not ptr:
                raise NvApiError(f"NvAPI_{name}", None, "not supported by this driver")
            return CFUNCTYPE(c_int, *argtypes)(ptr)

        H = c_void_p
        self._initialize = bind("Initialize")
        self._get_error_message = bind("GetErrorMessage", c_int, POINTER(c_char * 64))
        self._create_session = bind("DRS_CreateSession", POINTER(H))
        self._destroy_session = bind("DRS_DestroySession", H)
        self._load_settings = bind("DRS_LoadSettings", H)
        self._save_settings = bind("DRS_SaveSettings", H)
        self._get_base_profile = bind("DRS_GetBaseProfile", H, POINTER(H))
        self._get_global_profile = bind("DRS_GetCurrentGlobalProfile", H, POINTER(H))
        self._get_setting = bind("DRS_GetSetting", H, H, c_uint32, POINTER(NVDRS_SETTING))
        self._set_setting = bind("DRS_SetSetting", H, H, POINTER(NVDRS_SETTING))
        self.check("NvAPI_Initialize", self._initialize())

    # -- helpers ------------------------------------------------------------
    def error_text(self, status: int) -> str:
        buf = (c_char * 64)()
        if self._get_error_message(status, byref(buf)) == NVAPI_OK:
            return buf.value.decode("ascii", "replace")
        return "unknown error"

    def check(self, func: str, status: int) -> None:
        if status == NVAPI_OK:
            return
        if status == NVAPI_INVALID_USER_PRIVILEGE:
            raise NeedsAdminError(func, status, "administrator rights are required")
        if status == NVAPI_NVIDIA_DEVICE_NOT_FOUND:
            raise NvApiError(func, status, "no NVIDIA GPU driving a display was found")
        raise NvApiError(func, status, self.error_text(status))

    @contextlib.contextmanager
    def session(self):
        h = c_void_p()
        self.check("NvAPI_DRS_CreateSession", self._create_session(byref(h)))
        try:
            self.check("NvAPI_DRS_LoadSettings", self._load_settings(h))
            yield h
        finally:
            self._destroy_session(h)

    def base_profile(self, session) -> c_void_p:
        p = c_void_p()
        self.check("NvAPI_DRS_GetBaseProfile", self._get_base_profile(session, byref(p)))
        return p

    def global_profile(self, session) -> c_void_p | None:
        p = c_void_p()
        if self._get_global_profile(session, byref(p)) != NVAPI_OK or not p.value:
            return None
        return p

    def same_profile(self, a, b) -> bool:
        return a is not None and b is not None and a.value == b.value

    def get_dword(self, session, profile, setting_id: int) -> tuple[int, int] | None:
        """Returns (value, location) or None if the setting isn't set anywhere."""
        s = NVDRS_SETTING()
        s.version = NVDRS_SETTING_VER1
        status = self._get_setting(session, profile, setting_id, byref(s))
        if status == NVAPI_SETTING_NOT_FOUND:
            return None
        self.check("NvAPI_DRS_GetSetting", status)
        return s.current.u32, s.settingLocation

    def set_dword(self, session, profile, setting_id: int, value: int) -> None:
        s = NVDRS_SETTING()
        s.version = NVDRS_SETTING_VER1
        s.settingId = setting_id
        s.settingType = NVDRS_DWORD_TYPE
        s.current.u32 = value
        self.check(f"NvAPI_DRS_SetSetting(0x{setting_id:08X})",
                   self._set_setting(session, profile, byref(s)))

    def save(self, session) -> None:
        self.check("NvAPI_DRS_SaveSettings", self._save_settings(session))


class GSyncController:
    """Reads and writes the global G-SYNC settings.

    `api` is an NvApi; tests pass a stand-in with the same methods.
    """

    def __init__(self, api=None) -> None:
        self.api = api if api is not None else NvApi()

    # -- where settings live --------------------------------------------------
    def _own_value(self, s, profile, setting_id: int) -> int | None:
        """The value stored in this exact profile (not inherited), or None."""
        found = self.api.get_dword(s, profile, setting_id)
        if found and found[1] == NVDRS_CURRENT_PROFILE_LOCATION:
            return found[0]
        return None

    def _global_profiles(self, s, setting_id: int) -> list:
        """The base profile, plus the active global preset if it has its own copy."""
        base = self.api.base_profile(s)
        profiles = [base]
        preset = self.api.global_profile(s)
        if preset is not None and not self.api.same_profile(preset, base):
            if self._own_value(s, preset, setting_id) is not None:
                profiles.append(preset)
        return profiles

    def _effective_global(self, s, setting_id: int) -> int | None:
        """Value from the active global preset if it overrides, else the base profile."""
        base = self.api.base_profile(s)
        preset = self.api.global_profile(s)
        if preset is not None and not self.api.same_profile(preset, base):
            own = self._own_value(s, preset, setting_id)
            if own is not None:
                return own
        found = self.api.get_dword(s, base, setting_id)
        return found[0] if found else None

    # -- G-SYNC mode ------------------------------------------------------------
    def read_mode(self) -> int:
        with self.api.session() as s:
            app = self._effective_global(s, APP_MODE_ID)
            if app is None:
                app = self._effective_global(s, GLOBAL_MODE_ID)
            if app is None or app not in MODE_NAMES:
                app = MODE_FULLSCREEN  # driver default
            return app

    def _try_set(self, s, profile, setting_id: int, value: int) -> bool:
        """Write one setting. Returns False if this driver doesn't know the
        setting (NVAPI_SETTING_NOT_FOUND), so callers can skip it; any other
        failure is raised."""
        try:
            self.api.set_dword(s, profile, setting_id, value)
            return True
        except NeedsAdminError:
            raise
        except NvApiError as e:
            if e.status == NVAPI_SETTING_NOT_FOUND:
                return False
            raise

    def _write_global(self, s, setting_ids, value: int, label: str) -> None:
        """Write each setting to the global profiles, skipping settings this
        driver doesn't support. Fails only if none of them could be written."""
        written = False
        for setting_id in setting_ids:
            for profile in self._global_profiles(s, setting_id):
                written = self._try_set(s, profile, setting_id, value) or written
        if not written:
            ids = ", ".join(f"0x{i:08X}" for i in setting_ids)
            raise NvApiError(label, NVAPI_SETTING_NOT_FOUND,
                             f"this NVIDIA driver doesn't support the setting ({ids})")

    def write_mode(self, mode: int) -> None:
        if mode not in MODE_NAMES:
            raise ValueError(f"invalid G-SYNC mode {mode}")
        # Recorded on a real system: Control Panel's "Set up G-SYNC" page writes
        # exactly these two settings to the base profile, and nothing else.
        with self.api.session() as s:
            self._write_global(s, MODE_IDS, mode, "G-SYNC mode")
            self.api.save(s)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
DEFAULT_HOTKEY = {"modifiers": MOD_CONTROL | MOD_ALT, "vk": ord("G")}


def config_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP_NAME)


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def default_config() -> dict:
    return {"hotkey": dict(DEFAULT_HOTKEY), "on_mode": MODE_FULLSCREEN, "notifications": True}


def load_config(path: str | None = None) -> dict:
    path = path or config_path()
    cfg = default_config()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return cfg
    hk = data.get("hotkey")
    if (isinstance(hk, dict) and isinstance(hk.get("vk"), int) and 0 < hk["vk"] < 256
            and isinstance(hk.get("modifiers"), int)):
        cfg["hotkey"] = {"modifiers": hk["modifiers"] & 0xF, "vk": hk["vk"]}
    if data.get("on_mode") in (MODE_FULLSCREEN, MODE_FULLSCREEN_WINDOWED):
        cfg["on_mode"] = data["on_mode"]
    if isinstance(data.get("notifications"), bool):
        cfg["notifications"] = data["notifications"]
    return cfg


def save_config(cfg: dict, path: str | None = None) -> None:
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Hotkey naming
# ---------------------------------------------------------------------------
VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN = 0x10, 0x11, 0x12, 0x5B, 0x5C
VK_ESCAPE = 0x1B
MODIFIER_VKS = {VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN,
                0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}

_VK_NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "Caps Lock",
    0x1B: "Esc", 0x20: "Space", 0x21: "Page Up", 0x22: "Page Down", 0x23: "End",
    0x24: "Home", 0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down",
    0x2C: "Print Screen", 0x2D: "Insert", 0x2E: "Delete", 0x5D: "Menu",
    0x6A: "Num *", 0x6B: "Num +", 0x6D: "Num -", 0x6E: "Num .", 0x6F: "Num /",
    0x90: "Num Lock", 0x91: "Scroll Lock",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
    0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}


def is_function_key(vk: int) -> bool:
    return 0x70 <= vk <= 0x87  # F1-F24


def vk_name(vk: int) -> str:
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if is_function_key(vk):
        return f"F{vk - 0x6F}"
    if 0x60 <= vk <= 0x69:
        return f"Num {vk - 0x60}"
    if vk in _VK_NAMES:
        return _VK_NAMES[vk]
    if IS_WINDOWS:
        try:
            user32 = ctypes.WinDLL("user32")
            scan = user32.MapVirtualKeyW(vk, 0)
            buf = ctypes.create_unicode_buffer(64)
            if scan and user32.GetKeyNameTextW(scan << 16, buf, 64):
                return buf.value
        except OSError:
            pass
    return f"Key 0x{vk:02X}"


def format_hotkey(modifiers: int, vk: int) -> str:
    parts = []
    if modifiers & MOD_CONTROL:
        parts.append("Ctrl")
    if modifiers & MOD_ALT:
        parts.append("Alt")
    if modifiers & MOD_SHIFT:
        parts.append("Shift")
    if modifiers & MOD_WIN:
        parts.append("Win")
    parts.append(vk_name(vk))
    return "+".join(parts)


def hotkey_is_valid(modifiers: int, vk: int) -> tuple[bool, str]:
    if vk in MODIFIER_VKS:
        return False, "Finish with a regular key, not just a modifier."
    if not modifiers and not is_function_key(vk):
        return False, "Add Ctrl, Alt, Shift or Win (F-keys may be used alone)."
    return True, ""


# ---------------------------------------------------------------------------
# Global hotkey listener (Win32 RegisterHotKey - no keyboard hooks)
# ---------------------------------------------------------------------------
class MSG(Structure):
    _fields_ = [
        ("hwnd", c_void_p), ("message", c_uint), ("wParam", c_size_t),
        ("lParam", c_ssize_t), ("time", c_uint32), ("pt_x", c_long),
        ("pt_y", c_long), ("lPrivate", c_uint32),
    ]


class HotkeyListener(threading.Thread):
    WM_HOTKEY = 0x0312
    WM_APP_REBIND = 0x8001
    WM_APP_UNBIND = 0x8002
    WM_APP_QUIT = 0x8003
    HOTKEY_ID = 1

    def __init__(self, on_hotkey) -> None:
        super().__init__(name="hotkeys", daemon=True)
        self.on_hotkey = on_hotkey
        self._ready = threading.Event()
        self._replies: queue.Queue = queue.Queue()
        self._call_lock = threading.Lock()
        self._pending = (0, 0)
        self._thread_id = 0
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.RegisterHotKey.argtypes = [c_void_p, c_int, c_uint, c_uint]
        u.UnregisterHotKey.argtypes = [c_void_p, c_int]
        u.GetMessageW.argtypes = [POINTER(MSG), c_void_p, c_uint, c_uint]
        u.GetMessageW.restype = c_int
        u.PeekMessageW.argtypes = [POINTER(MSG), c_void_p, c_uint, c_uint, c_uint]
        u.PostThreadMessageW.argtypes = [c_uint32, c_uint, c_size_t, c_ssize_t]
        self.user32 = u
        self.kernel32 = ctypes.WinDLL("kernel32")

    def run(self) -> None:
        msg = MSG()
        self._thread_id = self.kernel32.GetCurrentThreadId()
        self.user32.PeekMessageW(byref(msg), None, 0, 0, 0)  # create the queue
        self._ready.set()
        registered = False
        while self.user32.GetMessageW(byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                threading.Thread(target=self.on_hotkey, daemon=True).start()
            elif msg.message == self.WM_APP_REBIND:
                if registered:
                    self.user32.UnregisterHotKey(None, self.HOTKEY_ID)
                mods, vk = self._pending
                ok = bool(self.user32.RegisterHotKey(None, self.HOTKEY_ID,
                                                     mods | MOD_NOREPEAT, vk))
                registered = ok
                self._replies.put(ok)
            elif msg.message == self.WM_APP_UNBIND:
                if registered:
                    self.user32.UnregisterHotKey(None, self.HOTKEY_ID)
                registered = False
                self._replies.put(True)
            elif msg.message == self.WM_APP_QUIT:
                break
        if registered:
            self.user32.UnregisterHotKey(None, self.HOTKEY_ID)

    def _call(self, message: int) -> bool:
        self._ready.wait(5)
        while not self._replies.empty():
            self._replies.get_nowait()
        if not self.user32.PostThreadMessageW(self._thread_id, message, 0, 0):
            return False
        try:
            return self._replies.get(timeout=3)
        except queue.Empty:
            return False

    def register(self, modifiers: int, vk: int) -> bool:
        with self._call_lock:
            self._pending = (modifiers, vk)
            return self._call(self.WM_APP_REBIND)

    def unregister(self) -> None:
        with self._call_lock:
            self._call(self.WM_APP_UNBIND)

    def stop(self) -> None:
        if self._thread_id:
            self.user32.PostThreadMessageW(self._thread_id, self.WM_APP_QUIT, 0, 0)


# ---------------------------------------------------------------------------
# Windows helpers: admin, single instance, start with Windows
# ---------------------------------------------------------------------------
CREATE_NO_WINDOW = 0x08000000


# Finds the installed NVIDIA Control Panel app (Microsoft Store version, used by
# all current drivers) and starts it by its real app ID. Exit code 1 = not found.
_LAUNCH_NVCP_PS = (
    "$p = Get-AppxPackage -Name 'NVIDIACorp.NVIDIAControlPanel' | Select-Object -First 1;"
    "if (-not $p) { exit 1 };"
    "$app = (Get-AppxPackageManifest $p).Package.Applications.Application | Select-Object -First 1;"
    "Start-Process ('shell:AppsFolder\\' + $p.PackageFamilyName + '!' + $app.Id);"
    "exit 0"
)


def open_nvidia_control_panel() -> bool:
    """Start NVIDIA Control Panel. Blocks for about a second; call off the UI thread.

    Never falls back to a guessed app ID: Explorer opens Documents when it
    doesn't recognise one, which is worse than a clear message.
    """
    classic = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                           "NVIDIA Corporation", "Control Panel Client", "nvcplui.exe")
    if os.path.exists(classic):
        try:
            subprocess.Popen([classic], creationflags=CREATE_NO_WINDOW)
            return True
        except OSError:
            pass
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _LAUNCH_NVCP_PS],
            capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---------------------------------------------------------------------------
# G-SYNC indicator via NVIDIA Control Panel's own menu
# ---------------------------------------------------------------------------
# Control Panel turns the indicator on and off through a private driver call
# that isn't stored in any driver profile or registry setting other apps can change.
# So SyncSwitch asks Control Panel to do it: it finds the "G-SYNC Indicator"
# item in Control Panel's standard Windows menu, reads its tick, and sends the
# same command a click would. No mouse movement, and the window can stay hidden.
NVCP_EXE = "nvcplui.exe"
INDICATOR_MENU_RE = re.compile(r"G-?SYNC", re.IGNORECASE)


class IndicatorError(Exception):
    pass


def clean_menu_text(text: str) -> str:
    """'&Display' -> 'Display', 'G-SYNC Indicator\\tCtrl+X' -> 'G-SYNC Indicator'."""
    return text.split("\t", 1)[0].replace("&&", "\0").replace("&", "").replace("\0", "&").strip()


def pick_indicator_item(items: list[tuple[str, str]]) -> int | None:
    """Given (top menu, item text) pairs, return the index of the G-SYNC
    indicator item. Prefers an item that says 'indicator' and sits in the
    Display menu; falls back to any G-SYNC item (other languages)."""
    def score(entry):
        top, text = entry
        if not INDICATOR_MENU_RE.search(text):
            return -1
        s = 1
        if "indicator" in text.lower():
            s += 2
        if "display" in top.lower():
            s += 1
        return s

    best, best_score = None, 0
    for i, entry in enumerate(items):
        sc = score(entry)
        if sc > best_score:
            best, best_score = i, sc
    return best


class Win32Menus:
    """The Win32 calls needed to drive another app's menu.

    Reading menus (GetMenu, GetMenuString, GetMenuState) is passive: it never
    sends the other app a message. The only messages SyncSwitch sends are one
    WM_COMMAND (the "click"), harmless WM_NULL pings, and WM_CLOSE.
    """

    WM_NULL, WM_CLOSE, WM_COMMAND = 0x0000, 0x0010, 0x0111
    MF_BYPOSITION, MF_CHECKED = 0x0400, 0x0008
    GW_OWNER, SMTO_ABORTIFHUNG = 4, 0x0002
    SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION = 0x00100000, 0x1000
    WAIT_OBJECT_0 = 0

    def __init__(self) -> None:
        from ctypes import WINFUNCTYPE, c_bool
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        H = c_void_p
        u.EnumWindows.argtypes = [c_void_p, c_ssize_t]
        u.GetWindowThreadProcessId.argtypes = [H, POINTER(c_uint32)]
        u.IsWindowVisible.argtypes = [H]
        u.GetWindow.argtypes = [H, c_uint]
        u.GetWindow.restype = H
        u.GetMenu.argtypes = [H]
        u.GetMenu.restype = H
        u.GetSubMenu.argtypes = [H, c_int]
        u.GetSubMenu.restype = H
        u.GetMenuItemCount.argtypes = [H]
        u.GetMenuStringW.argtypes = [H, c_uint, c_wchar_p, c_int, c_uint]
        u.GetMenuItemID.argtypes = [H, c_int]
        u.GetMenuItemID.restype = c_uint
        u.GetMenuState.argtypes = [H, c_uint, c_uint]
        u.GetMenuState.restype = c_uint
        u.SendMessageTimeoutW.argtypes = [H, c_uint, c_size_t, c_ssize_t, c_uint, c_uint,
                                          POINTER(c_size_t)]
        u.SendMessageTimeoutW.restype = c_ssize_t
        u.PostMessageW.argtypes = [H, c_uint, c_size_t, c_ssize_t]
        u.IsWindow.argtypes = [H]
        u.WaitForInputIdle.argtypes = [H, c_uint32]
        u.WaitForInputIdle.restype = c_uint32
        k.OpenProcess.argtypes = [c_uint32, c_int, c_uint32]
        k.OpenProcess.restype = H
        k.QueryFullProcessImageNameW.argtypes = [H, c_uint32, c_wchar_p, POINTER(c_uint32)]
        k.CloseHandle.argtypes = [H]
        self.u, self.k = u, k
        self._enum_proc_type = WINFUNCTYPE(c_bool, c_void_p, c_ssize_t)

    def _open_process(self, hwnd, access: int):
        pid = c_uint32()
        self.u.GetWindowThreadProcessId(hwnd, byref(pid))
        return self.k.OpenProcess(access, 0, pid.value)

    def _exe_name(self, hwnd) -> str:
        h = self._open_process(hwnd, self.PROCESS_QUERY_LIMITED_INFORMATION)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = c_uint32(1024)
            if not self.k.QueryFullProcessImageNameW(h, 0, buf, byref(size)):
                return ""
            return os.path.basename(buf.value).lower()
        finally:
            self.k.CloseHandle(h)

    def find_windows(self, exe: str) -> list:
        """Visible top-level windows belonging to a program, by exe name."""
        found = []

        def callback(hwnd, _):
            if (self.u.IsWindowVisible(hwnd) and not self.u.GetWindow(hwnd, self.GW_OWNER)
                    and self._exe_name(hwnd) == exe):
                found.append(hwnd)
            return True

        self.u.EnumWindows(self._enum_proc_type(callback), 0)
        return found

    def menu_bar(self, hwnd):
        return self.u.GetMenu(hwnd)

    def items(self, hmenu) -> int:
        return max(self.u.GetMenuItemCount(hmenu), 0)

    def text(self, hmenu, index: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self.u.GetMenuStringW(hmenu, index, buf, 256, self.MF_BYPOSITION)
        return clean_menu_text(buf.value)

    def submenu(self, hmenu, index: int):
        return self.u.GetSubMenu(hmenu, index)

    def command_id(self, hmenu, index: int) -> int:
        return self.u.GetMenuItemID(hmenu, index)

    def checked(self, hmenu, index: int) -> bool:
        return bool(self.u.GetMenuState(hmenu, index, self.MF_BYPOSITION) & self.MF_CHECKED)

    def wait_idle(self, hwnd, timeout_ms: int) -> bool:
        """Wait until the app has finished starting and is waiting for input."""
        h = self._open_process(hwnd, self.SYNCHRONIZE | self.PROCESS_QUERY_LIMITED_INFORMATION)
        if not h:
            return False
        try:
            return self.u.WaitForInputIdle(h, timeout_ms) == self.WAIT_OBJECT_0
        finally:
            self.k.CloseHandle(h)

    def responsive(self, hwnd, timeout_ms: int) -> bool:
        """True once the window has processed everything sent to it so far."""
        result = c_size_t()
        return bool(self.u.SendMessageTimeoutW(hwnd, self.WM_NULL, 0, 0, self.SMTO_ABORTIFHUNG,
                                               timeout_ms, byref(result)))

    def send_command(self, hwnd, command_id: int) -> bool:
        return bool(self.u.PostMessageW(hwnd, self.WM_COMMAND, command_id, 0))

    def close(self, hwnd) -> None:
        self.u.PostMessageW(hwnd, self.WM_CLOSE, 0, 0)

    def alive(self, hwnd) -> bool:
        return bool(self.u.IsWindow(hwnd))


class ControlPanelIndicator:
    """Toggles Control Panel's Display > G-SYNC Indicator for you, gently:
    wait until Control Panel has fully started, send one command, wait until
    it has finished handling it, then close it (only if SyncSwitch opened it).

    `menus` is a Win32Menus (tests pass a fake), `launch` starts Control Panel.
    """

    LAUNCH_TIMEOUT = 30.0   # seconds for the window and menu to appear
    IDLE_TIMEOUT_MS = 20000  # for Control Panel to finish starting
    SETTLE = 2.0            # extra pause after it reports ready
    RESPONSIVE_MS = 10000   # max wait for it to finish handling a message
    AFTER_COMMAND = 1.0     # pause before reading the result / closing
    POLL = 0.5

    def __init__(self, menus=None, launch=None, sleep=time.sleep, clock=time.monotonic):
        self.menus = menus if menus is not None else Win32Menus()
        self.launch = launch if launch is not None else open_nvidia_control_panel
        self.sleep = sleep
        self.clock = clock
        self.left_open = False  # set if Control Panel was too busy to close

    # -- finding the menu item (read-only) ---------------------------------------
    def _locate(self, hwnd):
        """(submenu, item index) of the G-SYNC indicator item, or None."""
        m = self.menus
        bar = m.menu_bar(hwnd)
        if not bar:
            return None
        candidates = []  # (submenu, index, top title, item text)
        for top in range(m.items(bar)):
            sub = m.submenu(bar, top)
            if not sub:
                continue
            title = m.text(bar, top)
            for i in range(m.items(sub)):
                candidates.append((sub, i, title, m.text(sub, i)))
        pick = pick_indicator_item([(c[2], c[3]) for c in candidates])
        if pick is None:
            return None
        sub, index, _, _ = candidates[pick]
        return sub, index

    def _menu_summary(self, hwnd) -> str:
        """'Display: Rotate display, G-SYNC Indicator; Help: About' for error messages."""
        m = self.menus
        bar = m.menu_bar(hwnd)
        if not bar:
            return "no menu bar"
        parts = []
        for top in range(m.items(bar)):
            sub = m.submenu(bar, top)
            names = [m.text(sub, i) for i in range(m.items(sub))] if sub else []
            parts.append(f"{m.text(bar, top)}: {', '.join(n for n in names if n) or '-'}")
        return "; ".join(parts) or "empty menu bar"

    def _wait_for_window(self):
        """Wait for Control Panel's window and menu; returns (hwnd, location)."""
        deadline = self.clock() + self.LAUNCH_TIMEOUT
        while self.clock() < deadline:
            for hwnd in self.menus.find_windows(NVCP_EXE):
                location = self._locate(hwnd)
                if location is not None:
                    return hwnd, location
            self.sleep(self.POLL)
        return None, None

    def _close_when_done(self, hwnd) -> bool:
        """Close Control Panel once it's idle. Returns False if it's stuck."""
        m = self.menus
        if not m.alive(hwnd):
            return True
        if not m.responsive(hwnd, self.RESPONSIVE_MS):
            return False
        m.close(hwnd)
        return True

    # -- public ----------------------------------------------------------------
    def set(self, enabled: bool | None) -> bool | None:
        """Turn the indicator on (True), off (False) or toggle it (None).

        Returns the new state, or None if the command was sent but Control
        Panel's menu didn't show a change (the switch may still have worked).
        Raises IndicatorError with a readable message.
        """
        m = self.menus
        opened_by_us = False
        hwnd, location = None, None
        for existing in m.find_windows(NVCP_EXE):
            location = self._locate(existing)
            if location is not None:
                hwnd = existing
                break

        if hwnd is None:
            if not self.launch():
                raise IndicatorError("Couldn't start NVIDIA Control Panel. Is it installed?")
            opened_by_us = True
            hwnd, location = self._wait_for_window()
            if hwnd is None:
                windows = m.find_windows(NVCP_EXE)
                seen = self._menu_summary(windows[0]) if windows else "no window found"
                for w in windows:
                    m.wait_idle(w, self.IDLE_TIMEOUT_MS)  # never poke it mid-startup
                    self._close_when_done(w)
                raise IndicatorError("NVIDIA Control Panel opened, but its G-SYNC Indicator "
                                     "menu item wasn't found. Does your monitor support "
                                     f"G-SYNC? (Menus seen: {seen})")
            # Let Control Panel finish loading before touching it.
            m.wait_idle(hwnd, self.IDLE_TIMEOUT_MS)
            self.sleep(self.SETTLE)

        self.left_open = False
        try:
            return self._switch(hwnd, location, enabled)
        finally:
            if opened_by_us and not self._close_when_done(hwnd):
                self.left_open = True  # caller tells the user; never hide the real result

    def _switch(self, hwnd, location, enabled: bool | None) -> bool | None:
        m = self.menus
        if not m.responsive(hwnd, self.RESPONSIVE_MS):
            raise IndicatorError("NVIDIA Control Panel isn't responding, so SyncSwitch "
                                 "left it alone. Try again once it has finished loading.")
        sub, index = location
        before = m.checked(sub, index)
        if enabled is not None and enabled == before:
            return before
        if not m.send_command(hwnd, m.command_id(sub, index)):
            raise IndicatorError(
                "Windows blocked SyncSwitch from using Control Panel's menu. If "
                "Control Panel is running as administrator, run SyncSwitch as "
                "administrator too.")
        self.sleep(self.AFTER_COMMAND)
        m.responsive(hwnd, self.RESPONSIVE_MS)  # wait until it has handled the click
        after = m.checked(sub, index)
        return after if after != before else None


def indicator_result_text(shown: bool | None) -> str:
    if shown is None:
        return ("Sent the switch to NVIDIA Control Panel. Its menu didn't confirm the new "
                "state, so check the overlay in a game.")
    return f"G-SYNC indicator turned {'on' if shown else 'off'}."


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def launch_command() -> tuple[str, str]:
    """(program, arguments) that start this app without a console."""
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pythonw):
        exe = pythonw
    return exe, f'"{os.path.abspath(__file__)}"'


def relaunch_as_admin() -> bool:
    program, args = launch_command()
    shell32 = ctypes.WinDLL("shell32")
    shell32.ShellExecuteW.restype = c_void_p
    shell32.ShellExecuteW.argtypes = [c_void_p, c_wchar_p, c_wchar_p, c_wchar_p,
                                      c_wchar_p, c_int]
    rc = shell32.ShellExecuteW(None, "runas", program, (args + " --relaunched").strip(),
                               None, 1)
    return (rc or 0) > 32


def acquire_single_instance(wait_seconds: float = 0):
    """Returns a mutex handle, or None if another instance is already running.
    With wait_seconds, keeps trying (used when restarting as administrator)."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = c_void_p
    k32.CreateMutexW.argtypes = [c_void_p, c_int, c_wchar_p]
    k32.CloseHandle.argtypes = [c_void_p]
    deadline = time.monotonic() + wait_seconds
    while True:
        handle = k32.CreateMutexW(None, False, f"Local\\{APP_NAME}_single_instance")
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return handle
        k32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True,
                          creationflags=CREATE_NO_WINDOW)


def startup_enabled() -> bool:
    return _schtasks("/Query", "/TN", APP_NAME).returncode == 0


def build_task_xml(program: str, args: str, user: str) -> str:
    # A scheduled task (rather than the Run key) lets the app start elevated
    # at sign-in without a UAC prompt. No time limit, runs on battery.
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Starts {APP_TITLE} when you sign in.</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{xml_escape(user)}</UserId><Delay>PT10S</Delay></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{xml_escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{xml_escape(program)}</Command><Arguments>{xml_escape(args)}</Arguments></Exec>
  </Actions>
</Task>
"""


def set_startup(enabled: bool) -> tuple[bool, str]:
    if not enabled:
        r = _schtasks("/Delete", "/TN", APP_NAME, "/F")
        return r.returncode == 0, (r.stderr or r.stdout).strip()
    program, args = launch_command()
    domain = os.environ.get("USERDOMAIN", "")
    user = f"{domain}\\{os.environ.get('USERNAME', '')}" if domain else os.environ.get("USERNAME", "")
    fd, xml_path = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(build_task_xml(program, args, user))
        r = _schtasks("/Create", "/TN", APP_NAME, "/XML", xml_path, "/F")
        return r.returncode == 0, (r.stderr or r.stdout).strip()
    finally:
        with contextlib.suppress(OSError):
            os.remove(xml_path)


# ---------------------------------------------------------------------------
# Tray icon image
# ---------------------------------------------------------------------------
def make_icon_image(state: str):
    from PIL import Image, ImageDraw, ImageFont

    colors = {"on": (118, 185, 0), "off": (110, 110, 110), "error": (200, 60, 50)}
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=colors[state])
    font = None
    for name in ("segoeuib.ttf", "arialbd.ttf", "arial.ttf"):
        with contextlib.suppress(OSError):
            font = ImageFont.truetype(name, 42)
            break
    if font is None:
        try:
            font = ImageFont.load_default(size=42)
        except TypeError:
            font = ImageFont.load_default()
    text = "!" if state == "error" else "G"
    d.text((size / 2, size / 2 + 1), text, font=font, fill="white", anchor="mm")
    if state == "off":  # diagonal strike so on/off reads at a glance
        d.line((12, size - 12, size - 12, 12), fill="white", width=6)
    return img


# ---------------------------------------------------------------------------
# Tray application
# ---------------------------------------------------------------------------
class TrayApp:
    def __init__(self) -> None:
        import pystray

        self.pystray = pystray
        self.config = load_config()
        self.lock = threading.Lock()
        self.dialog_open = False
        self.hotkey_ok = False
        self.error: str | None = None
        self.mode: int | None = None
        self._startup_cached = False
        self.indicator_busy = False
        self.controller: GSyncController | None = None
        try:
            self.controller = GSyncController()
            self.mode = self.controller.read_mode()
        except NvApiError as e:
            self.error = str(e)

        self.hotkeys = HotkeyListener(self.on_hotkey)
        self.icon = pystray.Icon(APP_NAME, make_icon_image(self._icon_state()),
                                 self._tooltip(), menu=self._build_menu())

    # -- state text ---------------------------------------------------------
    def _icon_state(self) -> str:
        if self.error or self.mode is None:
            return "error"
        return "off" if self.mode == MODE_OFF else "on"

    def _status_text(self) -> str:
        if self.error:
            return "G-SYNC: unavailable"
        if self.mode == MODE_OFF:
            return "G-SYNC: OFF"
        return f"G-SYNC: ON ({MODE_NAMES.get(self.mode, '?')})"

    def _hotkey_text(self) -> str:
        hk = self.config["hotkey"]
        return format_hotkey(hk["modifiers"], hk["vk"])

    def _tooltip(self) -> str:
        return f"{self._status_text()}\nHotkey: {self._hotkey_text()}"[:127]

    def refresh_ui(self) -> None:
        self.icon.icon = make_icon_image(self._icon_state())
        self.icon.title = self._tooltip()
        self.icon.update_menu()

    def notify(self, message: str, force: bool = False) -> None:
        if force or self.config.get("notifications", True):
            with contextlib.suppress(Exception):
                self.icon.notify(message, APP_TITLE)

    # -- menu ---------------------------------------------------------------
    def _build_menu(self):
        Menu, Item = self.pystray.Menu, self.pystray.MenuItem
        enabled = lambda item: self.controller is not None  # noqa: E731

        def set_on_mode(mode):
            def handler(icon, item):
                self.config["on_mode"] = mode
                save_config(self.config)
                if self.mode not in (None, MODE_OFF):
                    self.apply_mode(mode)
                else:
                    self.notify(f"G-SYNC will use {MODE_NAMES[mode]} mode "
                                "the next time you turn it on.")
                self.refresh_ui()
            return handler

        return Menu(
            Item(lambda item: self._status_text(), None, enabled=False),
            Item(lambda item: f"Turn G-SYNC {'on' if self.mode == MODE_OFF else 'off'}"
                 f"   ({self._hotkey_text()})",
                 lambda icon, item: self.toggle(), default=True, enabled=enabled),
            Item("When on, use", Menu(
                Item("Fullscreen only", set_on_mode(MODE_FULLSCREEN), radio=True,
                     checked=lambda item: self.config["on_mode"] == MODE_FULLSCREEN),
                Item("Fullscreen and windowed", set_on_mode(MODE_FULLSCREEN_WINDOWED), radio=True,
                     checked=lambda item: self.config["on_mode"] == MODE_FULLSCREEN_WINDOWED),
            ), enabled=enabled),
            Item("Toggle G-SYNC indicator", lambda icon, item: self.toggle_indicator(),
                 enabled=lambda item: not self.indicator_busy),
            Menu.SEPARATOR,
            Item("Change hotkey...", lambda icon, item: self.open_hotkey_dialog()),
            Item("Show notifications", self._toggle_notifications,
                 checked=lambda item: self.config.get("notifications", True)),
            Item("Start with Windows", self._toggle_startup,
                 checked=lambda item: self._startup_cached),
            Item("Restart as administrator", self._restart_admin,
                 visible=lambda item: not is_admin()),
            Item("Refresh status", lambda icon, item: self.refresh_state()),
            Menu.SEPARATOR,
            Item("Exit", self.quit),
        )

    # -- actions ------------------------------------------------------------
    def refresh_state(self) -> None:
        if self.controller is None:
            return
        try:
            self.mode = self.controller.read_mode()
            self.error = None
        except NvApiError as e:
            self.error = str(e)
        self.refresh_ui()

    def toggle_indicator(self) -> None:
        """Flip Display > G-SYNC Indicator through Control Panel's own menu.
        Takes a few seconds, so it runs in the background."""
        if self.indicator_busy:
            return
        self.indicator_busy = True
        self.refresh_ui()
        self.notify("Switching the G-SYNC indicator through NVIDIA Control Panel...")

        def work():
            automation = None
            try:
                automation = ControlPanelIndicator()
                message = indicator_result_text(automation.set(None))
            except IndicatorError as e:
                message = str(e)
            except Exception as e:  # never let a background error kill the tray
                message = f"Couldn't switch the G-SYNC indicator: {e}"
            finally:
                self.indicator_busy = False
            if automation is not None and automation.left_open:
                message += " Control Panel is still busy, so it was left open."
            self.notify(message, force=True)
            self.refresh_ui()

        threading.Thread(target=work, daemon=True).start()

    def apply_mode(self, target: int) -> None:
        if self.controller is None:
            self.notify(self.error or "NVIDIA driver not available.", force=True)
            return
        try:
            with self.lock:
                self.controller.write_mode(target)
                self.mode = self.controller.read_mode()
            self.error = None
            if self.mode == target:
                self.notify(f"{self._status_text()}. Restart open apps and games "
                            "to apply it there.")
            else:
                self.notify("The driver did not accept the change.", force=True)
        except NeedsAdminError:
            self.notify("Changing G-SYNC needs administrator rights. Use "
                        "\"Restart as administrator\" from the tray menu.", force=True)
        except NvApiError as e:
            self.notify(f"Couldn't change G-SYNC: {e}", force=True)
        self.refresh_ui()

    def toggle(self) -> None:
        if self.controller is None:
            self.notify(self.error or "NVIDIA driver not available.", force=True)
            return
        try:
            current = self.controller.read_mode()
        except NvApiError as e:
            self.notify(f"Couldn't read G-SYNC state: {e}", force=True)
            return
        if current == MODE_OFF:
            target = self.config["on_mode"]
        else:
            if current != self.config["on_mode"]:  # remember the mode you were using
                self.config["on_mode"] = current
                save_config(self.config)
            target = MODE_OFF
        self.apply_mode(target)

    def on_hotkey(self) -> None:
        if not self.dialog_open:
            self.toggle()

    def _toggle_notifications(self, icon, item) -> None:
        self.config["notifications"] = not self.config.get("notifications", True)
        save_config(self.config)
        self.refresh_ui()

    def _toggle_startup(self, icon, item) -> None:
        ok, detail = set_startup(not self._startup_cached)
        self._startup_cached = startup_enabled()
        if not ok:
            self.notify(f"Couldn't update Start with Windows: {detail or 'access denied'}",
                        force=True)
        self.refresh_ui()

    def _restart_admin(self, icon, item) -> None:
        if relaunch_as_admin():  # the new copy waits for this one to exit
            self.quit(icon, item)

    def quit(self, icon=None, item=None) -> None:
        self.hotkeys.stop()
        self.icon.stop()

    # -- hotkey -------------------------------------------------------------
    def register_hotkey(self) -> bool:
        hk = self.config["hotkey"]
        self.hotkey_ok = self.hotkeys.register(hk["modifiers"], hk["vk"])
        return self.hotkey_ok

    def open_hotkey_dialog(self) -> None:
        if self.dialog_open:
            return
        self.dialog_open = True
        threading.Thread(target=self._hotkey_dialog, daemon=True).start()

    def _hotkey_dialog(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        user32 = ctypes.WinDLL("user32")
        # Free the current hotkey while capturing, so pressing it is recorded
        # instead of toggling G-SYNC.
        self.hotkeys.unregister()
        old = dict(self.config["hotkey"])
        captured: dict = {}
        saved = False

        root = tk.Tk()
        root.title(f"{APP_TITLE} - change hotkey")
        root.resizable(False, False)
        root.attributes("-topmost", True)
        frm = ttk.Frame(root, padding=18)
        frm.grid()
        ttk.Label(frm, text="Press the new key combination for toggling G-SYNC.",
                  ).grid(column=0, row=0, columnspan=3, sticky="w")
        combo = tk.StringVar(value=format_hotkey(old["modifiers"], old["vk"]))
        ttk.Label(frm, textvariable=combo, font=("Segoe UI", 18, "bold"),
                  padding=(0, 14)).grid(column=0, row=1, columnspan=3)
        status = tk.StringVar(value="Current hotkey shown. Esc cancels.")
        ttk.Label(frm, textvariable=status, foreground="#666",
                  wraplength=360).grid(column=0, row=2, columnspan=3, sticky="w")

        def current_mods() -> int:
            down = lambda vk: bool(user32.GetAsyncKeyState(vk) & 0x8000)  # noqa: E731
            m = 0
            if down(VK_CONTROL):
                m |= MOD_CONTROL
            if down(VK_MENU):
                m |= MOD_ALT
            if down(VK_SHIFT):
                m |= MOD_SHIFT
            if down(VK_LWIN) or down(VK_RWIN):
                m |= MOD_WIN
            return m

        def on_key(event):
            vk = event.keycode  # On Windows, Tk's keycode is the virtual-key code
            mods = current_mods()
            if vk == VK_ESCAPE and not mods:
                close()
                return "break"
            if vk in MODIFIER_VKS:
                prefix = format_hotkey(mods, 0).rsplit("+", 1)[0] if mods else ""
                combo.set((prefix + "+ ...") if prefix else "...")
                return "break"
            ok, why = hotkey_is_valid(mods, vk)
            if not ok:
                status.set(why)
                return "break"
            captured.update(modifiers=mods, vk=vk)
            combo.set(format_hotkey(mods, vk))
            status.set("Click Save to use this hotkey.")
            save_btn.state(["!disabled"])
            return "break"

        def do_save():
            nonlocal saved
            if not captured:
                return
            if self.hotkeys.register(captured["modifiers"], captured["vk"]):
                self.config["hotkey"] = dict(captured)
                save_config(self.config)
                self.hotkey_ok = saved = True
                close()
            else:
                status.set("That combination is reserved by Windows or already used "
                           "by another app. Try a different one.")

        def reset_default():
            captured.update(DEFAULT_HOTKEY)
            combo.set(format_hotkey(DEFAULT_HOTKEY["modifiers"], DEFAULT_HOTKEY["vk"]))
            status.set("Click Save to use the default hotkey.")
            save_btn.state(["!disabled"])

        def close():
            root.destroy()

        btns = ttk.Frame(frm, padding=(0, 14, 0, 0))
        btns.grid(column=0, row=3, columnspan=3, sticky="e")
        ttk.Button(btns, text="Reset to default", command=reset_default,
                   takefocus=False).grid(column=0, row=0, padx=(0, 24))
        save_btn = ttk.Button(btns, text="Save", command=do_save, takefocus=False)
        save_btn.grid(column=1, row=0, padx=4)
        save_btn.state(["disabled"])
        ttk.Button(btns, text="Cancel", command=close, takefocus=False).grid(column=2, row=0)

        root.bind("<KeyPress>", on_key)
        root.protocol("WM_DELETE_WINDOW", close)
        root.after(50, root.focus_force)
        try:
            root.mainloop()
        finally:
            if not saved:  # restore the previous hotkey
                self.hotkey_ok = self.hotkeys.register(old["modifiers"], old["vk"])
            self.dialog_open = False
            self.refresh_ui()
            if saved:
                self.notify(f"Hotkey set to {self._hotkey_text()}", force=True)

    # -- run ----------------------------------------------------------------
    def run(self) -> None:
        self._startup_cached = startup_enabled()
        self.hotkeys.start()

        def setup(icon):
            icon.visible = True
            if not self.register_hotkey():
                self.notify(f"Hotkey {self._hotkey_text()} is already in use. "
                            "Pick another with \"Change hotkey...\".", force=True)
            if self.error:
                self.notify(self.error, force=True)
            else:
                self.notify(f"{self._status_text()}. Press {self._hotkey_text()} to toggle.")
            self.refresh_ui()

        self.icon.run(setup=setup)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def attach_console() -> None:
    """Let the windowed .exe print to the Command Prompt it was started from."""
    if sys.stdout is not None and sys.stdout.isatty():
        return
    with contextlib.suppress(Exception):
        if ctypes.WinDLL("kernel32").AttachConsole(-1):  # ATTACH_PARENT_PROCESS
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            sys.stderr = sys.stdout
            print()  # start below the prompt the shell has already drawn


def run_cli(args) -> int:
    attach_console()

    def out(text: str) -> None:
        if sys.stdout:
            print(text)

    if args.indicator:  # works through Control Panel, not NVAPI
        want = {"on": True, "off": False, "toggle": None}[args.indicator]
        automation = ControlPanelIndicator()
        try:
            out(indicator_result_text(automation.set(want)))
            code = 0
        except IndicatorError as e:
            out(str(e))
            code = 1
        if automation.left_open:
            out("NVIDIA Control Panel is still busy, so it was left open.")
        return code

    try:
        ctrl = GSyncController()
        if args.status:
            out(f"G-SYNC is {MODE_NAMES[ctrl.read_mode()]}")
            return 0
        cfg = load_config()
        on_mode = {"fullscreen": MODE_FULLSCREEN,
                   "windowed": MODE_FULLSCREEN_WINDOWED}.get(args.mode, cfg["on_mode"])
        current = ctrl.read_mode()
        if args.on:
            target = on_mode
        elif args.off:
            target = MODE_OFF
        else:
            target = on_mode if current == MODE_OFF else MODE_OFF
        ctrl.write_mode(target)
        out(f"G-SYNC is now {MODE_NAMES[ctrl.read_mode()]}")
        return 0
    except NeedsAdminError:
        out("Administrator rights are required. Run from an elevated Command Prompt.")
        return 2
    except NvApiError as e:
        out(str(e))
        return 1


def main() -> int:
    p = argparse.ArgumentParser(prog=APP_NAME, description="Toggle NVIDIA G-SYNC.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--toggle", action="store_true", help="toggle G-SYNC and exit")
    g.add_argument("--on", action="store_true", help="turn G-SYNC on and exit")
    g.add_argument("--off", action="store_true", help="turn G-SYNC off and exit")
    g.add_argument("--status", action="store_true", help="print the current state and exit")
    g.add_argument("--indicator", choices=("on", "off", "toggle"),
                   help="switch NVIDIA Control Panel's G-SYNC indicator (opens it briefly)")
    p.add_argument("--mode", choices=("fullscreen", "windowed"),
                   help="mode to use when turning on (default: last used)")
    p.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    p.add_argument("--relaunched", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()

    if not IS_WINDOWS:
        print("SyncSwitch only runs on Windows.")
        return 1

    if args.toggle or args.on or args.off or args.status or args.indicator:
        return run_cli(args)

    with contextlib.suppress(Exception):
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp dialog text
    mutex = acquire_single_instance(wait_seconds=10 if args.relaunched else 0)
    if mutex is None:
        return 0  # already running in the tray
    TrayApp().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
