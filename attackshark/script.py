"""Lua scripting, shaped like Logitech G HUB's.

A script is Lua 5.4 source that defines `OnEvent(event, arg, family)`. The
host calls it for profile switches and button presses, and the script answers
through the G HUB API: PressKey, MoveMouseRelative, Sleep, OutputLogMessage,
and the rest (`API` below). A script written for G HUB runs here unchanged,
apart from the calls that need hardware the X3 does not have (an LCD, RGB
lighting, M-keys), which are accepted and do nothing.

The architecture is G HUB's, deliberately:

* **One script per profile.** The base configuration has one, and a per-app
  profile can carry its own. When the profile in front changes, the old script
  gets PROFILE_DEACTIVATED, then the new one is loaded and gets
  PROFILE_ACTIVATED. A script is not shared state between profiles: each load
  is a fresh Lua state.
* **One thread per script, events in order.** Button events are queued by the
  hook and delivered one at a time on the script's own thread. While OnEvent is
  inside a Sleep or a loop, later events wait - which is exactly what makes the
  usual `repeat ... until not IsMouseButtonPressed(1)` idiom work.
* **Left click is opt-in.** MOUSE_BUTTON_PRESSED/RELEASED for button 1 is only
  delivered after EnablePrimaryMouseButtonEvents(true).
* **The numbering quirk is kept.** OnEvent reports 1 left, 2 right, 3 middle;
  Press/Release/IsMouseButtonPressed take 1 left, 2 middle, 3 right. G HUB has
  always done this and existing scripts depend on it.
* **The event is not consumed.** Like G HUB, a script sees a press and the
  press still happens. G HUB makes a button script-only by unassigning it in
  the device; the X3 has no channel that reports an unassigned button, so the
  equivalent here is the per-script `consume` list, whose buttons the hook
  swallows before anything else sees them.

The sandbox holds base Lua, string, table, math, utf8 and coroutine - no io,
no os beyond time/clock/date, no debug, no package loading, and nothing from
Python. lupa normally exposes a `python` global and lets Lua walk the
attributes of any Python object it is handed; both are shut off, because
either one is a way out to the whole interpreter.

Stopping a script that is in a loop is the hard part: Lua has no thread kill.
A count hook raises a stop error every few thousand instructions, every API
call checks for it, and pcall/coroutine.resume are wrapped so a script cannot
catch that one error and carry on.

Output goes through SendInput, the same as the macro engine: Windows marks it
injected, the hook ignores injected events, so a script cannot trigger itself.
"""
from __future__ import annotations

import collections
import ctypes as C
from ctypes import wintypes as W
import queue
import sys
import threading
import time
import uuid

from . import hostrun as H

try:                                    # the one non-stdlib dependency
    import lupa.lua54 as _lupa
    LUA_ERROR = None
except Exception as exc:                # pragma: no cover - depends on install
    _lupa = None
    LUA_ERROR = (f"the Lua runtime is not installed ({exc.__class__.__name__}); "
                 "run: pip install lupa")

u32, k32 = H.u32, H.k32

# ------------------------------------------------------------------ keys ----
#: G HUB key names -> set-1 scan codes; 0xE0-prefixed keys carry 0x100, the
#: same convention G HUB uses when a script passes a number instead of a name.
KEYS = {
    "escape": 0x01, "f1": 0x3B, "f2": 0x3C, "f3": 0x3D, "f4": 0x3E, "f5": 0x3F,
    "f6": 0x40, "f7": 0x41, "f8": 0x42, "f9": 0x43, "f10": 0x44, "f11": 0x57,
    "f12": 0x58, "f13": 0x64, "f14": 0x65, "f15": 0x66, "f16": 0x67,
    "f17": 0x68, "f18": 0x69, "f19": 0x6A, "f20": 0x6B, "f21": 0x6C,
    "f22": 0x6D, "f23": 0x6E, "f24": 0x76,
    "printscreen": 0x137, "scrolllock": 0x46, "pause": 0x146,
    "tilde": 0x29, "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06,
    "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A, "0": 0x0B, "minus": 0x0C,
    "equal": 0x0D, "backspace": 0x0E, "tab": 0x0F,
    "q": 0x10, "w": 0x11, "e": 0x12, "r": 0x13, "t": 0x14, "y": 0x15,
    "u": 0x16, "i": 0x17, "o": 0x18, "p": 0x19, "lbracket": 0x1A,
    "rbracket": 0x1B, "backslash": 0x2B, "capslock": 0x3A,
    "a": 0x1E, "s": 0x1F, "d": 0x20, "f": 0x21, "g": 0x22, "h": 0x23,
    "j": 0x24, "k": 0x25, "l": 0x26, "semicolon": 0x27, "quote": 0x28,
    "enter": 0x1C, "lshift": 0x2A, "non_us_slash": 0x56,
    "z": 0x2C, "x": 0x2D, "c": 0x2E, "v": 0x2F, "b": 0x30, "n": 0x31,
    "m": 0x32, "comma": 0x33, "period": 0x34, "slash": 0x35, "rshift": 0x36,
    "lctrl": 0x1D, "lgui": 0x15B, "lalt": 0x38, "spacebar": 0x39,
    "ralt": 0x138, "rgui": 0x15C, "appkey": 0x15D, "rctrl": 0x11D,
    "insert": 0x152, "home": 0x147, "pageup": 0x149, "delete": 0x153,
    "end": 0x14F, "pagedown": 0x151,
    "up": 0x148, "left": 0x14B, "down": 0x150, "right": 0x14D,
    "numlock": 0x45, "numslash": 0x135, "numminus": 0x4A, "num7": 0x47,
    "num8": 0x48, "num9": 0x49, "numplus": 0x4E, "num4": 0x4B, "num5": 0x4C,
    "num6": 0x4D, "num1": 0x4F, "num2": 0x50, "num3": 0x51, "numenter": 0x11C,
    "num0": 0x52, "numperiod": 0x53,
    "media_prev_track": 0x110, "media_play_pause": 0x122,
    "media_next_track": 0x119, "media_stop": 0x124, "volume_up": 0x130,
    "volume_down": 0x12E, "volume_mute": 0x120,
}

#: IsModifierPressed names -> virtual keys (GetAsyncKeyState)
MODIFIERS = {
    "lalt": 0xA4, "ralt": 0xA5, "alt": 0x12, "lshift": 0xA0, "rshift": 0xA1,
    "shift": 0x10, "lctrl": 0xA2, "rctrl": 0xA3, "ctrl": 0x11,
    "lgui": 0x5B, "rgui": 0x5C,
}
LOCKS = {"scrolllock": 0x91, "capslock": 0x14, "numlock": 0x90}

#: Press/Release/IsMouseButtonPressed numbering: 1 L, 2 M, 3 R, 4 X1, 5 X2
OUT_BUTTONS = {1: "left", 2: "middle", 3: "right", 4: "x1", 5: "x2"}
#: OnEvent numbering: 1 L, 2 R, 3 M, 4 X1 (back), 5 X2 (forward)
EVENT_BUTTON_NAMES = {1: "left", 2: "right", 3: "middle", 4: "back",
                      5: "forward"}
_EVENT_TO_OUT = {1: 1, 2: 3, 3: 2, 4: 4, 5: 5}

#: hook message pairs, keyed by OnEvent button number
_MSG = {
    1: (H.WM_LBUTTONDOWN, H.WM_LBUTTONUP, None),
    2: (H.WM_RBUTTONDOWN, H.WM_RBUTTONUP, None),
    3: (H.WM_MBUTTONDOWN, H.WM_MBUTTONUP, None),
    4: (H.WM_XBUTTONDOWN, H.WM_XBUTTONUP, H.XBUTTON1),
    5: (H.WM_XBUTTONDOWN, H.WM_XBUTTONUP, H.XBUTTON2),
}

MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x8000, 0x4000
SM_CXSCREEN, SM_CYSCREEN = 0, 1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
SPI_GETMOUSESPEED, SPI_SETMOUSESPEED = 0x0070, 0x0071

#: Ctrl+Alt+Pause stops whatever script is running, from anywhere. A runaway
#: MoveMouseRelative loop can make the stop button hard to reach.
PANIC_VK = 0x13

#: G HUB gives a deactivated script about a second to wind down.
DEACTIVATE_GRACE_S = 1.0
#: instructions between stop checks; cheap enough, and a tight loop still
#: notices a stop within a millisecond or so
HOOK_EVERY = 4000
QUEUE_MAX = 256
LOG_MAX = 2000
SOURCE_MAX = 256 * 1024

STOP = "script stopped"


class ScriptError(ValueError):
    pass


class _Stopped(Exception):
    pass


def validate(raw):
    """A clean script record, or ScriptError."""
    name = str(raw.get("name") or "").strip()[:60]
    if not name:
        raise ScriptError("a script needs a name")
    src = str(raw.get("source") or "")
    if len(src) > SOURCE_MAX:
        raise ScriptError(f"script is over {SOURCE_MAX // 1024} KB")
    consume = sorted({int(b) for b in raw.get("consume") or []
                      if int(b) in (2, 3, 4, 5)})
    return {"id": str(raw.get("id") or uuid.uuid4()), "name": name,
            "source": src, "consume": consume}


def check_syntax(source):
    """None if it compiles, else the compiler's message."""
    if _lupa is None:
        return LUA_ERROR
    rt = _lupa.LuaRuntime(register_eval=False, register_builtins=False)
    res = rt.globals().load(source, "=script", "t")
    if isinstance(res, tuple):
        return None if res[0] is not None else str(res[1])
    return None if res is not None else "does not compile"


# ------------------------------------------------------------- the sandbox --
# Runs once in every fresh Lua state, before the user's chunk. `__host` is the
# Python side; it is removed from the globals at the end so the script cannot
# reach it, and only the closures below keep a reference.
_PRELUDE = r"""
local host, every = ...
local stopped, log = host.stopped, host.log
local STOP = host.STOP

-- the stop hook, and the pcall/coroutine wrappers that keep it uncatchable
local sethook = debug.sethook
local function hook()
  if stopped() then error(STOP, 0) end
end
sethook(hook, "", every)

local raw_pcall, raw_xpcall, pack, unpack = pcall, xpcall, table.pack, table.unpack
local function pass(r)
  if not r[1] and stopped() then error(STOP, 0) end
  return unpack(r, 1, r.n)
end
pcall = function(...) return pass(pack(raw_pcall(...))) end
xpcall = function(f, h, ...) return pass(pack(raw_xpcall(f, h, ...))) end

local co_create, co_resume, co_wrap = coroutine.create, coroutine.resume, coroutine.wrap
coroutine.create = function(f)
  local co = co_create(f)
  sethook(co, hook, "", every)
  return co
end
coroutine.resume = function(co, ...)
  return pass(pack(co_resume(co, ...)))
end
coroutine.wrap = function(f)
  local co = coroutine.create(f)
  return function(...)
    local r = pack(co_resume(co, ...))
    if not r[1] then error(r[2], 0) end
    return unpack(r, 2, r.n)
  end
end

local fmt = string.format
local function out(...)
  local n = select("#", ...)
  if n == 0 then return end
  local ok, s = raw_pcall(fmt, ...)
  if not ok then s = tostring((...)) end
  return s
end

OutputLogMessage = function(...) local s = out(...); if s then log(s) end end
OutputDebugMessage = function(...) local s = out(...); if s then host.debug(s) end end
print = function(...)
  local t = pack(...)
  for i = 1, t.n do t[i] = tostring(t[i]) end
  log(table.concat(t, "\t", 1, t.n) .. "\n")
end

-- every API error is reported at the script's line, not inside the host
for name, f in pairs(host.api) do
  _ENV[name] = function(...)
    local r = pack(raw_pcall(f, ...))
    if not r[1] then
      if stopped() then error(STOP, 0) end
      local msg = tostring(r[2]):gsub("^[%w_]*Error: ", "")
      error(name .. ": " .. msg, 2)
    end
    return unpack(r, 2, r.n)
  end
end

-- os only as far as time goes; G HUB has GetDate for the same reason
local os_ = os
os = {time = os_.time, clock = os_.clock, date = os_.date,
      difftime = os_.difftime}
GetDate = function(f, t) return os_.date(f, t) end
-- only text chunks, always into the sandbox unless one is given
local raw_load = load
load = function(chunk, name, mode, env) return raw_load(chunk, name, "t", env or _ENV) end
loadstring = function(s, name) return raw_load(s, name, "t", _ENV) end
unpack = table.unpack

debug, io, package, require, dofile, loadfile, collectgarbage, python =
  nil, nil, nil, nil, nil, nil, nil, nil
string.dump = nil
"""


def _deny(obj, attr, is_setting):
    """lupa attribute filter: Lua may call what it is given, nothing more."""
    raise AttributeError("not available in a script")


# ----------------------------------------------------------------- output ---
def _send_mouse(flags, dx=0, dy=0, data=0):
    H._send(H._mouse(flags, dx, dy, data))


def _scan_input(code, down):
    i = H.INPUT(type=H.INPUT_KEYBOARD)
    flags = H.KEYEVENTF_SCANCODE | (0 if down else H.KEYEVENTF_KEYUP)
    if code & 0x100:
        flags |= H.KEYEVENTF_EXTENDEDKEY
    i.ki = H.KEYBDINPUT(0, code & 0xFF, flags, 0, 0)
    return i


class _Point(C.Structure):
    _fields_ = [("x", C.c_long), ("y", C.c_long)]


# ------------------------------------------------------------------ runner ---
class Runner:
    """One loaded script: a Lua state, its thread and its event queue."""

    def __init__(self, host, record):
        self.host = host
        self.record = record
        self.id = record["id"]
        self.name = record["name"]
        self.consume = set(record.get("consume") or [])
        self.primary_events = False
        self.events = queue.Queue(QUEUE_MAX)
        self.stop_flag = threading.Event()
        self.held_keys = set()
        self.held_buttons = set()
        self.macros = {}              # name -> stop Event, for Abort/Release
        self.t0 = time.perf_counter()
        self.error = None
        self.busy_since = None
        self.thread = threading.Thread(target=self._main, daemon=True,
                                       name=f"lua:{self.name}")

    # ------------------------------------------------------------ control --
    def start(self):
        self.thread.start()

    def post(self, event, arg=0, family=""):
        try:
            self.events.put_nowait((event, arg, family))
        except queue.Full:
            self.host.log_line(f"[event queue full, dropped {event} {arg}]\n",
                               "warn")

    def stop(self, wait=0.0):
        """Ask it to stop; True if the thread is gone within `wait`."""
        self.stop_flag.set()
        try:
            self.events.put_nowait(None)
        except queue.Full:
            pass
        if wait and self.thread.is_alive() and \
                threading.current_thread() is not self.thread:
            self.thread.join(wait)
        return not self.thread.is_alive()

    @property
    def alive(self):
        return self.thread.is_alive()

    # ------------------------------------------------------------ thread ---
    def _main(self):
        try:
            lua = self._load()
            if lua is None:
                return
            on_event = lua.globals().OnEvent
            if on_event is None:
                self.host.log_line("[no OnEvent function - nothing will run]\n",
                                   "warn")
            while not self.stop_flag.is_set():
                item = self.events.get()
                if item is None:
                    break
                ev, arg, fam = item
                on_event = lua.globals().OnEvent     # it may be redefined
                if on_event is None:
                    continue
                self.busy_since = time.perf_counter()
                try:
                    on_event(ev, arg, fam)
                except _lupa.LuaError as exc:
                    if self._stopping_error(exc):
                        break
                    self._fail(exc)
                    break
                finally:
                    self.busy_since = None
                if ev == "PROFILE_DEACTIVATED":
                    break
        except Exception as exc:                  # never kill the host
            self._fail(exc)
        finally:
            self._release_all()
            self.host._runner_ended(self)

    def _load(self):
        lua = _lupa.LuaRuntime(register_eval=False, register_builtins=False,
                               unpack_returned_tuples=True,
                               attribute_filter=_deny)
        g = lua.globals()
        g.python = None
        prelude = lua.execute("return function(...) " + _PRELUDE + " end")
        prelude(lua.table_from({
            "stopped": self.stop_flag.is_set, "STOP": STOP,
            "log": lambda s: self.host.log_line(str(s)),
            "debug": self._debug_out,
            "api": lua.table_from(self._api()),
        }), HOOK_EVERY)
        res = g.load(self.record["source"], "=script", "t")
        chunk, err = (res if isinstance(res, tuple) else (res, None))
        if chunk is None:
            self._fail(err or "does not compile")
            return None
        try:
            chunk()
        except _lupa.LuaError as exc:
            if not self._stopping_error(exc):
                self._fail(exc)
            return None
        return lua

    def _stopping_error(self, exc):
        return self.stop_flag.is_set() or STOP in str(exc)

    def _fail(self, exc):
        msg = str(exc).strip()
        self.error = msg
        self.host.log_line(f"[error] {msg}\n", "error")

    def _debug_out(self, s):
        k32.OutputDebugStringW(str(s))

    # ---------------------------------------------------------------- API --
    def _check(self):
        if self.stop_flag.is_set():
            raise _Stopped(STOP)

    def _api(self):
        r = self

        def key_code(k):
            if isinstance(k, (int, float)):
                return int(k)
            code = KEYS.get(str(k).lower())
            if code is None:
                raise ValueError(f"unknown key name {k!r}")
            return code

        def keys(args, down):
            r._check()
            codes = [key_code(k) for k in args]
            H._send(*[_scan_input(c, down) for c in codes])
            for c in codes:
                (r.held_keys.add if down else r.held_keys.discard)(c)

        def PressKey(*a): keys(a, True)
        def ReleaseKey(*a): keys(a, False)

        def PressAndReleaseKey(*a):
            keys(a, True)
            keys(a, False)

        def button(n, down):
            r._check()
            name = OUT_BUTTONS.get(int(n))
            if name is None:
                raise ValueError(f"mouse button must be 1-5, not {n}")
            d, u, data = H._BTN_FLAGS[name]
            _send_mouse(d if down else u, data=data)
            (r.held_buttons.add if down else r.held_buttons.discard)(int(n))

        def PressMouseButton(n): button(n, True)
        def ReleaseMouseButton(n): button(n, False)

        def PressAndReleaseMouseButton(n):
            button(n, True)
            button(n, False)

        def IsMouseButtonPressed(n):
            return r.host.physical.get(int(n), False)

        def MoveMouseRelative(dx, dy):
            r._check()
            _send_mouse(H.MOUSEEVENTF_MOVE, int(dx), int(dy))

        def MoveMouseTo(x, y):
            r._check()
            _send_mouse(H.MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE,
                        int(x), int(y))

        def MoveMouseToVirtual(x, y):
            r._check()
            _send_mouse(H.MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE |
                        MOUSEEVENTF_VIRTUALDESK, int(x), int(y))

        def MoveMouseWheel(clicks):
            r._check()
            _send_mouse(H.MOUSEEVENTF_WHEEL, data=(int(clicks) * 120) & 0xFFFFFFFF)

        def GetMousePosition():
            p = _Point()
            u32.GetCursorPos(C.byref(p))
            w = max(1, u32.GetSystemMetrics(SM_CXSCREEN) - 1)
            h = max(1, u32.GetSystemMetrics(SM_CYSCREEN) - 1)
            return (round(p.x * 65535 / w), round(p.y * 65535 / h))

        def Sleep(ms=0):
            r._check()
            ms = max(0, float(ms or 0))
            if r.stop_flag.wait(ms / 1000.0):
                raise _Stopped(STOP)

        def GetRunningTime():
            return int((time.perf_counter() - r.t0) * 1000)

        def ClearLog():
            r.host.clear_log()

        def IsModifierPressed(name):
            vk = MODIFIERS.get(str(name).lower())
            if vk is None:
                raise ValueError(f"unknown modifier {name!r}")
            return bool(u32.GetAsyncKeyState(vk) & 0x8000)

        def IsKeyLockOn(name):
            vk = LOCKS.get(str(name).lower())
            if vk is None:
                raise ValueError(f"unknown lock key {name!r}")
            return bool(u32.GetKeyState(vk) & 1)

        def EnablePrimaryMouseButtonEvents(on):
            r.primary_events = bool(on)

        def SetMouseDPITable(table, index=None):
            r._check()
            values = [int(table[i]) for i in range(1, len(table) + 1)]
            r.host.dpi(values, None if index is None else int(index))

        def SetMouseDPITableIndex(index):
            r._check()
            r.host.dpi(None, int(index))

        def mouse_speed():
            v = C.c_int(10)
            u32.SystemParametersInfoW(SPI_GETMOUSESPEED, 0, C.byref(v), 0)
            return v.value

        def SetMouseSpeed(v):
            v = min(20, max(1, int(v)))
            u32.SystemParametersInfoW(SPI_SETMOUSESPEED, 0, C.c_void_p(v), 0)

        def GetMouseSpeed():
            return mouse_speed()

        def IncrementMouseSpeed(n=1): SetMouseSpeed(mouse_speed() + int(n))
        def DecrementMouseSpeed(n=1): SetMouseSpeed(mouse_speed() - int(n))

        def PlayMacro(name):
            r._check()
            r.host.macro(r, str(name), "play")

        def PressMacro(name):
            r._check()
            r.host.macro(r, str(name), "press")

        def ReleaseMacro(name):
            r.host.macro(r, str(name), "release")

        def AbortMacro():
            r.host.macro(r, None, "abort")

        def GetMKeyState(family="kb"): return 1
        def SetMKeyState(m, family="kb"): return None

        def unsupported(what):
            def f(*_a):
                r.host.note_once(f"{what} does nothing on the X3")
            return f

        scope = dict(locals())          # a comprehension has its own locals()
        api = {k: v for k, v in scope.items()
               if k[:1].isupper() and callable(v)}
        for name, what in (("OutputLCDMessage", "OutputLCDMessage"),
                           ("ClearLCD", "ClearLCD"),
                           ("SetBacklightColor", "SetBacklightColor"),
                           ("SetSteeringWheelProperty", "SetSteeringWheelProperty")):
            api[name] = unsupported(what)
        return api

    def _release_all(self):
        for c in list(self.held_keys):
            try:
                H._send(_scan_input(c, False))
            except Exception:
                pass
        for n in list(self.held_buttons):
            try:
                _, u, data = H._BTN_FLAGS[OUT_BUTTONS[n]]
                _send_mouse(u, data=data)
            except Exception:
                pass
        self.held_keys.clear()
        self.held_buttons.clear()
        for stop in self.macros.values():
            stop.set()


# -------------------------------------------------------------------- host ---
class ScriptHost:
    """Owns the hook that feeds scripts, the running script and its log."""

    def __init__(self):
        self.runner = None
        self.wanted = None            # record that should be running
        self.profile_name = None
        self.physical = {}            # OUT numbering -> physically down
        self.log = collections.deque(maxlen=LOG_MAX)
        self.seq = 0
        self.last_error = None
        self.dpi_callback = None      # (values|None, index|None) -> None
        self.restore_callback = None  # () -> None: put the real DPI back
        self.dpi_state = {}           # what the running script set, if anything
        self.macro_lookup = None      # name -> macro dict
        self._lock = threading.RLock()
        self._noted = set()
        self._hook = self._kbhook = None
        self._tid = None
        self._pump_thread = None
        self._mproc = H.HOOKPROC(self._on_mouse)
        self._kproc = H.HOOKPROC(self._on_key)
        self._switch_was = None
        self._timer_raised = False

    # --------------------------------------------------------------- log ---
    def log_line(self, text, kind="out"):
        with self._lock:
            self.seq += 1
            self.log.append((self.seq, time.strftime("%H:%M:%S"), kind, text))

    def clear_log(self):
        with self._lock:
            self.log.clear()
            self.seq += 1
            self.log.append((self.seq, time.strftime("%H:%M:%S"), "clear", ""))

    def log_since(self, since):
        with self._lock:
            return [{"n": n, "t": t, "kind": k, "text": s}
                    for n, t, k, s in self.log if n > since]

    def note_once(self, msg):
        if msg not in self._noted:
            self._noted.add(msg)
            self.log_line(f"[{msg}]\n", "warn")

    # ----------------------------------------------------------- control ---
    def activate(self, record, profile_name=None):
        """Make `record` the running script (None = nothing runs).

        Same script, same source: nothing happens, so an alt-tab between two
        programs with the same script does not restart it.
        """
        if record is not None and _lupa is None:
            self.last_error = LUA_ERROR
            return
        with self._lock:
            cur = self.runner
            if cur and cur.alive and record and cur.record == record:
                self.profile_name = profile_name
                return
            self.wanted = record
        self._deactivate(cur)
        with self._lock:
            if self.wanted is not record:
                return                  # another switch arrived meanwhile
            self.profile_name = profile_name
            self._noted.clear()
            if record is None:
                self.runner = None
                self._unhook()
                return
            self.runner = Runner(self, record)
            self.last_error = None
            self.log_line(f"[loaded \"{record['name']}\""
                          f"{' for ' + profile_name if profile_name else ''}]\n",
                          "info")
            self._ensure_hook()
            self.runner.start()
            self.runner.post("PROFILE_ACTIVATED", 0, "")

    def _deactivate(self, runner):
        if runner is None or not runner.alive:
            return
        runner.post("PROFILE_DEACTIVATED", 0, "")
        runner.thread.join(DEACTIVATE_GRACE_S)
        if runner.alive:
            self.log_line("[script did not finish within 1 s of "
                          "PROFILE_DEACTIVATED - stopped]\n", "warn")
            runner.stop(0.5)

    def deactivate(self):
        """End the running script the polite way: PROFILE_DEACTIVATED, then
        a second's grace. What Save and run does before loading the new one."""
        with self._lock:
            runner, self.wanted = self.runner, None
        self._deactivate(runner)

    def stop(self, reason="stopped"):
        with self._lock:
            runner, self.wanted = self.runner, None
        if runner and runner.alive:
            runner.stop(1.0)
            self.log_line(f"[{reason}]\n", "info")
        self._unhook()

    def _runner_ended(self, runner):
        if runner.error:
            self.last_error = runner.error
        # DPI a script set is the script's, not the configuration: it goes
        # when the script does, the way G HUB drops it on a profile switch
        if self.dpi_state and self.restore_callback:
            self.dpi_state = {}
            try:
                self.restore_callback()
            except Exception as exc:
                self.log_line(f"[could not restore DPI: {exc}]\n", "warn")

    def status(self):
        r = self.runner
        return {
            "available": _lupa is not None,
            "unavailable": LUA_ERROR,
            "running": bool(r and r.alive),
            "script_id": r.id if r else None,
            "script": r.name if r else None,
            "profile": self.profile_name,
            "busy_ms": (int((time.perf_counter() - r.busy_since) * 1000)
                        if r and r.busy_since else 0),
            "queued": r.events.qsize() if r and r.alive else 0,
            "error": self.last_error,
            "seq": self.seq,
        }

    # ------------------------------------------------- device callbacks ----
    def dpi(self, values, index):
        if self.dpi_callback is None:
            raise RuntimeError("DPI control is not available")
        self.dpi_callback(values, index)

    def macro(self, runner, name, action):
        if action == "abort":
            for stop in runner.macros.values():
                stop.set()
            runner.macros.clear()
            return
        if action == "release":
            stop = runner.macros.get(name)
            if stop:
                stop.set()
            return
        mac = self.macro_lookup(name) if self.macro_lookup else None
        if mac is None:
            raise ValueError(f"no macro named {name!r}")
        mac = dict(mac)
        if action == "play" and mac["repeat"] in ("hold", "toggle"):
            mac["repeat"], mac["count"] = "once", 1
        old = runner.macros.get(name)
        if old:
            old.set()
        stop = threading.Event()
        runner.macros[name] = stop
        threading.Thread(target=H.play, args=(mac, stop, None), daemon=True,
                         name=f"macro:{name}").start()

    # -------------------------------------------------------------- hooks ---
    def _ensure_hook(self):
        if self._pump_thread and self._pump_thread.is_alive():
            return
        if self._switch_was is None:
            self._switch_was = sys.getswitchinterval()
            sys.setswitchinterval(H.HOOK_SWITCH_INTERVAL)
        if H.wmm is not None and not self._timer_raised:
            self._timer_raised = H.wmm.timeBeginPeriod(H.TIMER_RESOLUTION_MS) == 0
        ready = threading.Event()
        self._pump_thread = threading.Thread(target=self._pump, args=(ready,),
                                             daemon=True, name="lua-hook")
        self._pump_thread.start()
        ready.wait(1.0)

    def _unhook(self):
        if self._tid and self._pump_thread and self._pump_thread.is_alive():
            u32.PostThreadMessageW(self._tid, 0x0012, 0, 0)
            self._pump_thread.join(1.0)
        self._pump_thread = None
        self._tid = None
        self.physical.clear()
        if self._switch_was is not None and not H.ENGINE.active:
            sys.setswitchinterval(self._switch_was)
        self._switch_was = None
        if self._timer_raised and H.wmm is not None:
            H.wmm.timeEndPeriod(H.TIMER_RESOLUTION_MS)
            self._timer_raised = False

    def _pump(self, ready):
        self._tid = k32.GetCurrentThreadId()
        try:
            k32.SetThreadPriority(k32.GetCurrentThread(),
                                  H.THREAD_PRIORITY_HIGHEST)
        except Exception:
            pass
        self._kbhook = u32.SetWindowsHookExW(H.WH_KEYBOARD_LL, self._kproc, None, 0)
        self._hook = u32.SetWindowsHookExW(H.WH_MOUSE_LL, self._mproc, None, 0)
        ready.set()
        if not self._hook:
            self.last_error = f"SetWindowsHookEx failed ({C.get_last_error()})"
            return
        msg = W.MSG()
        while u32.GetMessageW(C.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(C.byref(msg))
            u32.DispatchMessageW(C.byref(msg))
        for h in (self._hook, self._kbhook):
            if h:
                u32.UnhookWindowsHookEx(h)
        self._hook = self._kbhook = None

    def _on_key(self, code, wparam, lparam):
        if code == 0 and wparam in (H.WM_KEYDOWN, H.WM_SYSKEYDOWN):
            kb = C.cast(lparam, C.POINTER(H.KBDLLHOOKSTRUCT)).contents
            if (kb.vkCode == PANIC_VK and u32.GetAsyncKeyState(0x11) & 0x8000
                    and u32.GetAsyncKeyState(0x12) & 0x8000):
                threading.Thread(target=self.stop, args=("stopped by "
                                 "Ctrl+Alt+Pause",), daemon=True).start()
        return u32.CallNextHookEx(None, code, wparam, lparam)

    def _on_mouse(self, code, wparam, lparam):
        if code != 0 or wparam == H.WM_MOUSEMOVE or wparam == H.WM_MOUSEWHEEL:
            return u32.CallNextHookEx(None, code, wparam, lparam)
        ms = C.cast(lparam, C.POINTER(H.MSLLHOOKSTRUCT)).contents
        if ms.flags & H.LLMHF_INJECTED:
            return u32.CallNextHookEx(None, code, wparam, lparam)
        xb = ms.mouseData >> 16
        for btn, (down, up, want_xb) in _MSG.items():
            if wparam not in (down, up) or (want_xb is not None and xb != want_xb):
                continue
            is_down = wparam == down
            self.physical[_EVENT_TO_OUT[btn]] = is_down
            r = self.runner
            if r is None or not r.alive:
                break
            if btn != 1 or r.primary_events:
                r.post("MOUSE_BUTTON_PRESSED" if is_down else
                       "MOUSE_BUTTON_RELEASED", btn, "mouse")
            if btn in r.consume:
                return 1
            break
        return u32.CallNextHookEx(None, code, wparam, lparam)


HOST = ScriptHost()

#: The API as the editor documents it, in G HUB's order.
API = [
    ("OnEvent(event, arg, family)", "You define this. Called with \"PROFILE_ACTIVATED\", \"PROFILE_DEACTIVATED\", \"MOUSE_BUTTON_PRESSED\", \"MOUSE_BUTTON_RELEASED\"; arg is the button: 1 left (needs EnablePrimaryMouseButtonEvents), 2 right, 3 middle, 4 back, 5 forward."),
    ("EnablePrimaryMouseButtonEvents(enable)", "Deliver left-button events to OnEvent. Off by default."),
    ("Sleep(ms)", "Pause the script. Later events wait in the queue."),
    ("GetRunningTime()", "Milliseconds since the script was loaded."),
    ("OutputLogMessage(fmt, ...)", "string.format into the console below."),
    ("ClearLog()", "Empty the console."),
    ("PressKey(key, ...) / ReleaseKey / PressAndReleaseKey", "Key names (\"a\", \"lshift\", \"spacebar\", \"f5\", \"up\"...) or scan codes; several keys at once."),
    ("IsModifierPressed(name)", "\"lalt\", \"ralt\", \"alt\", \"lshift\", \"rshift\", \"shift\", \"lctrl\", \"rctrl\", \"ctrl\"."),
    ("IsKeyLockOn(name)", "\"scrolllock\", \"capslock\", \"numlock\"."),
    ("PressMouseButton(n) / ReleaseMouseButton / PressAndReleaseMouseButton", "1 left, 2 middle, 3 right, 4 back, 5 forward - G HUB's output numbering."),
    ("IsMouseButtonPressed(n)", "Physical state, same numbering as PressMouseButton."),
    ("MoveMouseRelative(dx, dy)", "Relative move in counts."),
    ("MoveMouseTo(x, y) / MoveMouseToVirtual(x, y)", "Absolute, 0-65535 across the primary display / whole desktop."),
    ("GetMousePosition()", "x, y in the same 0-65535 units."),
    ("MoveMouseWheel(clicks)", "Positive is up."),
    ("SetMouseDPITable({dpi, ...}, index) / SetMouseDPITableIndex(i)", "Sets the X3's DPI stages on the mouse itself, until the profile changes."),
    ("PlayMacro(name) / PressMacro / ReleaseMacro / AbortMacro()", "Run a macro from the Macros page by name."),
    ("GetDate(format, time)", "os.date."),
    ("SetMouseSpeed(n) / GetMouseSpeed() / Increment/DecrementMouseSpeed", "Windows pointer speed, 1-20."),
    ("OutputDebugMessage(fmt, ...)", "To the Windows debugger (DebugView)."),
]
