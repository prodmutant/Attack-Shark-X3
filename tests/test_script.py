"""Lua scripting: the G HUB contract, the sandbox, and stopping a runaway.

Nothing reaches the real mouse or the real input queue: SendInput, the hook
and the device are stubbed, and the state file lives in a temp folder.

    python tests/test_script.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["APPDATA"] = tempfile.mkdtemp(prefix="asx-script-")

from attackshark import hostrun as H  # noqa: E402
from attackshark import script as S  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    if not cond:
        failures.append(name)


if S.LUA_ERROR:
    print("skipped: " + S.LUA_ERROR)
    sys.exit(0)

sent = []
H._send = lambda *inputs: sent.extend(inputs)
S.HOST._ensure_hook = lambda: None
S.HOST._unhook = lambda: None


def run(src, events=(), wait=0.25, consume=()):
    S.HOST.stop()
    S.HOST.log.clear()
    sent.clear()
    S.HOST.activate(S.validate({"name": "t", "source": src, "consume": list(consume)}))
    for e in events:
        S.HOST.runner.post(*e)
    time.sleep(wait)
    return "".join(l["text"] for l in S.HOST.log_since(0) if l["kind"] != "info")


# ------------------------------------------------------------ contract ---
out = run('function OnEvent(e, a, f) OutputLogMessage("%s|%d|%s\\n", e, a, f) end',
          [("MOUSE_BUTTON_PRESSED", 4, "mouse"), ("MOUSE_BUTTON_RELEASED", 4, "mouse")])
check("PROFILE_ACTIVATED comes first, then events in order",
      out == "PROFILE_ACTIVATED|0|\nMOUSE_BUTTON_PRESSED|4|mouse\nMOUSE_BUTTON_RELEASED|4|mouse\n", repr(out))

out = run('function OnEvent(e, a) if e:find("BUTTON") then OutputLogMessage("%d", a) end end')
S.HOST.runner.primary_events = False


def feed(msg, data=0):
    ms = H.MSLLHOOKSTRUCT()
    ms.mouseData, ms.flags = data, 0
    import ctypes as C
    H.u32.CallNextHookEx = lambda *a: 0
    return S.HOST._on_mouse(0, msg, C.addressof(ms))


feed(H.WM_LBUTTONDOWN); feed(H.WM_LBUTTONUP)
feed(H.WM_RBUTTONDOWN); feed(H.WM_XBUTTONDOWN, H.XBUTTON1 << 16)
time.sleep(0.1)
out = "".join(l["text"] for l in S.HOST.log_since(0) if l["kind"] == "out")
check("left click is not delivered until EnablePrimaryMouseButtonEvents", out == "24", repr(out))

run('EnablePrimaryMouseButtonEvents(true) function OnEvent(e, a) if e:find("PRESSED") then OutputLogMessage("%d", a) end end',
    consume=[5])
feed(H.WM_LBUTTONDOWN); feed(H.WM_MBUTTONDOWN)
feed(H.WM_XBUTTONDOWN, H.XBUTTON1 << 16)
swallowed = feed(H.WM_XBUTTONDOWN, H.XBUTTON2 << 16)
time.sleep(0.1)
out = "".join(l["text"] for l in S.HOST.log_since(0) if l["kind"] == "out")
check("OnEvent numbering: 1 left, 3 middle, 4 back, 5 forward", out == "1345", repr(out))
check("a consumed button is swallowed", swallowed == 1)
check("IsMouseButtonPressed uses output numbering (2 = middle)",
      S.HOST.physical.get(2) is True and S.HOST.physical.get(1) is True)

run('function OnEvent(e) if e == "PROFILE_ACTIVATED" then PressMouseButton(2) ReleaseMouseButton(3) end end')
flags = [i.mi.dwFlags for i in sent]
check("PressMouseButton(2) is middle, ReleaseMouseButton(3) is right",
      flags == [H.MOUSEEVENTF_MIDDLEDOWN, H.MOUSEEVENTF_RIGHTUP], str(flags))

run('function OnEvent(e) PressKey("lshift", "a") MoveMouseRelative(5, -3) end')
check("PressKey sends scan codes for several keys at once",
      [i.ki.wScan for i in sent[:2]] == [0x2A, 0x1E])
check("MoveMouseRelative is one relative move",
      (sent[2].mi.dx, sent[2].mi.dy, sent[2].mi.dwFlags) == (5, -3, H.MOUSEEVENTF_MOVE))
S.HOST.stop()
ups = [i for i in sent[3:] if i.type == H.INPUT_KEYBOARD and i.ki.dwFlags & H.KEYEVENTF_KEYUP]
check("keys a stopped script left down are released", len(ups) == 2, str(len(ups)))

# -------------------------------------------------------------- sandbox ---
out = run(r'''
OutputLogMessage("%s %s %s %s %s\n", tostring(python), tostring(io), tostring(debug),
  tostring(os.execute), tostring(require))
OutputLogMessage("%s\n", tostring(pcall(function() return Sleep.__globals__ end)))
OutputLogMessage("%s\n", tostring(pcall(load, string.dump or "x")))
''')
check("no python, io, debug, os.execute or require", out.startswith("nil nil nil nil nil\n"), repr(out))
check("API functions expose no attributes", "false" in out.splitlines()[1])

out = run('function OnEvent()\n  PressKey("nokey")\nend')
check("API errors carry the script line", "script:2: PressKey: unknown key name" in
      "".join(l["text"] for l in S.HOST.log_since(0)))

# ------------------------------------------------------------- stopping ---
for label, src in (
        ("tight loop", "function OnEvent() while true do end end"),
        ("pcall in a loop", "function OnEvent() while true do pcall(function() for i=1,1e12 do end end) end end"),
        ("pcall(Sleep)", "function OnEvent() while true do pcall(Sleep, 5) end end"),
        ("coroutine", "function OnEvent() local co = coroutine.wrap(function() while true do end end) while true do pcall(co) end end")):
    run(src, wait=0.15)
    t = time.perf_counter()
    S.HOST.stop()
    took = time.perf_counter() - t
    check(f"stop ends a runaway: {label}", not S.HOST.runner.alive and took < 0.5, f"{took:.3f}s")

out = run('function OnEvent(e) if e == "PROFILE_DEACTIVATED" then Sleep(10000) end end', wait=0.1)
t = time.perf_counter()
S.HOST.activate(None)
took = time.perf_counter() - t
check("a script stuck in PROFILE_DEACTIVATED is cut off after ~1 s", 0.9 < took < 2.0, f"{took:.2f}s")

# ----------------------------------------------------- per-profile switch ---
from attackshark import server as SV  # noqa: E402
from attackshark.device import AttackSharkX3  # noqa: E402

AttackSharkX3.discover = staticmethod(lambda *a, **k: False)
mouse = AttackSharkX3()
mk = lambda sid, tag: S.validate({"id": sid, "name": sid, "source":
    f'function OnEvent(e) OutputLogMessage("{tag}:%s\\n", e) end'})
mouse.state.update(scripts=[mk("base", "B"), mk("game", "G")], script_id="base",
                   scripts_on=True,
                   profiles=[{"id": "p", "name": "Game", "exes": ["g.exe"], "set": {},
                              "bindings": None, "script": "game"},
                             {"id": "q", "name": "Quiet", "exes": ["q.exe"], "set": {},
                              "bindings": None, "script": ""}])
mouse.save()
S.HOST.log.clear()
SV._sync_scripts(AttackSharkX3(), None); time.sleep(0.1)
SV._profile_switch(mouse.state["profiles"][0]); time.sleep(0.1)
SV._profile_switch(mouse.state["profiles"][1]); time.sleep(0.1)
SV._profile_switch(None); time.sleep(0.1)
out = "".join(l["text"] for l in S.HOST.log_since(0) if l["kind"] == "out")
want = ("B:PROFILE_ACTIVATED\nB:PROFILE_DEACTIVATED\nG:PROFILE_ACTIVATED\n"
        "G:PROFILE_DEACTIVATED\nB:PROFILE_ACTIVATED\n")
check("each profile runs its own script; \"\" means none", out == want, repr(out))
S.HOST.stop()

print()
print(f"{len(failures)} failure(s)" if failures else "all passed")
sys.exit(1 if failures else 0)
