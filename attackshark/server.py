"""Local web UI for the Attack Shark X3.

Stdlib only: http.server plus json. The browser gets a static page and talks to
a small JSON API that drives attackshark.device. Bound to 127.0.0.1 - this
exposes control of a USB device, so it must never listen on a routable address.

Binding to the loopback address keeps the network out. It does **not** keep
other websites out, and that distinction is the whole of `_request_allowed`
below - see the comment there before changing anything about it.
"""
from __future__ import annotations

import json
import mimetypes
import os
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import hostrun
from . import macro as M
from . import perf
from . import profiles as PR
from . import protocol as P
from . import script as SC
from .device import AttackSharkX3, DeviceNotFound
from .hostrun import BINDABLE, ENGINE, TRIGGER_NAMES

def _web_root():
    """PyInstaller unpacks bundled data to _MEIPASS; source runs in place."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "attackshark", "web")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


WEB_ROOT = _web_root()
DEFAULT_PORT = 7332

# One lock around the device: the HID handle is not reentrant and the UI can
# fire overlapping requests while a slider is being dragged.
_lock = threading.Lock()


def _catalog():
    """Everything the front end needs to render controls without hardcoding."""
    return {
        "actions": sorted(P.ACTION),
        "action_codes": {k: v for k, v in sorted(P.ACTION.items())},
        "buttons": sorted(P.BUTTON_SLOT),
        "polling_rates": sorted(P.POLLING_RATES, reverse=True),
        "modifiers": ["ctrl", "shift", "alt", "win"],
        "keys": sorted(P.HID_KEYS),
        "dpi": {"min": P.DPI_MIN, "max": P.DPI_MAX, "step": P.DPI_STEP,
                "slots": P.DPI_SLOTS},
        "logo_round": os.path.exists(os.path.join(WEB_ROOT, "logo.round")),
        "macro": {
            "buttons": list(BINDABLE),
            "button_names": {str(b): TRIGGER_NAMES[b] for b in BINDABLE},
            "step_types": ["key", "mouse", "move", "wheel", "delay"],
            "mouse_buttons": list(M.BUTTONS),
            "lane_kinds": list(M.LANE_KINDS),
            "wheel_dirs": list(M.WHEEL_DIRS),
            "max_notches": M.MAX_NOTCHES,
            "repeat_modes": list(M.REPEAT_MODES),
            "max_steps": M.MAX_STEPS,
        },
        "limits": {
            "sleep_min": [0.5, 30.0], "deep_sleep_min": [1, 60],
            "key_response_ms": [2, 50],
        },
    }


def _device_info():
    try:
        found = AttackSharkX3.discover()
    except Exception as e:                     # enumeration should never 500
        return {"connected": False, "error": str(e)}
    if not found:
        return {"connected": False}
    d = found[0]
    return {
        "connected": True,
        "link": d["link"],
        "product": d["product"] or "Attack Shark X3",
        "vid": f"{d['vid']:04x}",
        "pid": f"{d['pid']:04x}",
        "version": f"{d['version']:04x}",
        "feature_len": d["feature_len"],
    }


_battery_cache = {"value": None, "at": 0.0}

#: Kept beside the config rather than in it: a reading is observed data, not
#: a setting, and it must never be able to disturb the profile.
def _battery_cache_path():
    return AttackSharkX3().state_path + ".battery"


def _load_battery_cache():
    """A reading from the last run, so the meter is not blank at startup.

    The mouse pushes status on its own schedule and can take seconds to say
    anything, which left the header showing a dash every time the app opened.
    """
    try:
        with open(_battery_cache_path(), encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and "value" in saved:
            _battery_cache["value"] = saved["value"]
            _battery_cache["at"] = float(saved.get("at") or 0.0)
    except (OSError, ValueError, TypeError):
        pass


def _save_battery_cache():
    try:
        tmp = _battery_cache_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"value": _battery_cache["value"],
                       "at": _battery_cache["at"]}, fh)
        os.replace(tmp, _battery_cache_path())
    except OSError:
        pass


def _battery():
    """Whatever the monitor last heard. Never blocks a request."""
    v = _battery_cache["value"]
    if v is None:
        return None
    age = time.time() - _battery_cache["at"]
    return dict(v, age=round(age, 1), stale=age > 180)


def _status_monitor(interval=25.0):
    """The mouse pushes battery rather than answering reads, and it emits one
    shortly after its status collection is opened. So: open, take a report,
    close, wait. Runs in the background so the UI is never held up."""
    while True:
        try:
            st = AttackSharkX3().read_status(timeout=8.0)
            # never let a placeholder overwrite a real reading
            if st and st.get("kind") == "battery" and st.get("plausible"):
                _battery_cache["value"] = st
                _battery_cache["at"] = time.time()
                _save_battery_cache()
        except Exception:
            pass
        time.sleep(interval)


def _snapshot(dev_state):
    """State plus the exact bytes we would send, so the UI can show them."""
    mouse = AttackSharkX3()
    mouse.state = dev_state
    packets = {k: v.hex(" ") for k, v in mouse.packets().items()}
    labels = {}
    for btn, slot in P.BUTTON_SLOT.items():
        entry = dev_state["buttons"][slot]
        trio = (entry, 0, 0) if isinstance(entry, int) else tuple(entry)
        labels[str(btn)] = P.describe_slot(trio)
    macros = []
    for raw in dev_state.get("macros", []):
        try:
            macros.append(M.summarise(M.validate(raw)))
        except M.MacroError:
            pass
    return {"state": dev_state, "packets": packets, "button_labels": labels,
            "device": _device_info(), "catalog": _catalog(),
            "battery": _battery(), "macros": macros,
            "engine": ENGINE.status(),
            "scripts": {"list": dev_state.get("scripts") or [],
                        "base": dev_state.get("script_id"),
                        "on": bool(dev_state.get("scripts_on")),
                        "host": SC.HOST.status(), "api": SC.API},
            "profiles": {"list": dev_state.get("profiles") or [],
                         "on": dev_state.get("profiles_on", True),
                         "active": PR.WATCHER.active_id,
                         "foreground": PR.WATCHER.exe,
                         "error": PR.WATCHER.error}}


# Which report each field lives in, so a patch only pushes what changed.
_GROUPS = {
    "sensor": {"dpi", "active_stage", "enabled_mask", "lod_mm", "ripple",
               "angle_snap", "motion_sync", "colors"},
    "power": {"sleep_min", "deep_sleep_min", "key_response_ms"},
    "polling": {"polling_hz"},
    "buttons": {"buttons"},
}


def _log_patch(patch, note=""):
    """Record every incoming mutation. Settings drifted twice with no obvious
    cause; without the actual payload there is no way to find the culprit."""
    try:
        import time as _t
        line = f"{_t.strftime('%Y-%m-%d %H:%M:%S')} PATCH {note} {patch}\n"
        with open(AttackSharkX3().state_path + ".log", "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def apply_patch(patch):
    """Merge a patch into local state and push only the affected reports."""
    _log_patch(patch)
    mouse = AttackSharkX3()

    # button_set is sugar: {"button_set": {"5": "ctrl+shift+s"}}
    if "button_set" in patch:
        buttons = list(mouse.state["buttons"])
        for btn, action in patch.pop("button_set").items():
            slot = P.BUTTON_SLOT[int(btn)]
            if isinstance(action, str) and action not in P.ACTION:
                buttons[slot] = list(P.shortcut(action))
            elif isinstance(action, str):
                buttons[slot] = P.ACTION[action]
            else:
                buttons[slot] = action
        patch["buttons"] = buttons

    touched = {g for g, fields in _GROUPS.items() if fields & set(patch)}
    mouse.state.update(patch)
    if "dpi" in patch and "enabled_mask" not in patch:
        mouse.state["enabled_mask"] = (1 << len(mouse.state["dpi"])) - 1
    mouse.state["active_stage"] = min(mouse.state["active_stage"],
                                      len(mouse.state["dpi"]) - 1)

    # Validate by building every packet before sending any of them. What is
    # sent is the effective configuration: an active per-app profile still
    # wins over the base settings being edited underneath it.
    live = _device_for(PR.effective(mouse.state))
    built = live.packets()

    with _lock:
        with live:
            live._send(built["commit"], "commit")
            for group in ("sensor", "power", "polling", "buttons"):
                if group in touched:
                    live._send(built[group], group)
        mouse.save()
    return _snapshot(mouse.state)


def _device_for(state):
    """A device handle that pushes `state` and must never be saved: it may be
    carrying a profile's overrides, which are not the configuration."""
    dev = AttackSharkX3()
    dev.state = state
    dev.save = lambda: None
    return dev


def _push_state(state):
    live = _device_for(state)
    with live:
        for group, pkt in live.packets().items():
            live._send(pkt, group)


def push_all():
    mouse = AttackSharkX3()
    with _lock:
        _push_state(PR.effective(mouse.state))
    return _snapshot(mouse.state)


def reset_factory():
    from .device import FACTORY
    mouse = AttackSharkX3()
    mouse.state = json.loads(json.dumps(FACTORY))
    mouse.state["colors"] = [tuple(c) for c in mouse.state["colors"]]
    with _lock:
        with mouse:
            mouse.apply()
    return _snapshot(mouse.state)


def _sync_engine(mouse):
    """Make the live engine match what is stored (and any active profile)."""
    state = PR.effective(mouse.state)
    by_id = {}
    for raw in state.get("macros", []):
        try:
            mac = M.validate(raw)
        except M.MacroError:
            continue
        by_id[mac["id"]] = mac
    ENGINE.registry = dict(by_id)        # what `call` steps resolve against
    ENGINE.bindings.clear()
    ENGINE.passthrough.clear()
    for btn, bind in (state.get("macro_bindings") or {}).items():
        mac = by_id.get((bind or {}).get("id"))
        if mac:
            ENGINE.bind(int(btn), mac, bool(bind.get("passthrough")))
    if state.get("engine_on"):
        # Unbinding the last macro has to take the hook down again, and
        # start() will not do it from the inside: it sees a live thread and
        # returns. Drop it first, then let start() decide what is still needed.
        if ENGINE.active and not ENGINE.bindings:
            ENGINE.stop()
        ENGINE.start()
    else:
        ENGINE.stop()


def macro_save(payload):
    mac = M.validate(payload.get("macro") or {})
    mouse = AttackSharkX3()
    macros = [m for m in mouse.state.get("macros", []) if m.get("id") != mac["id"]]
    macros.append(mac)
    mouse.state["macros"] = macros
    mouse.save()
    _sync_engine(mouse)
    return _snapshot(mouse.state)


def macro_delete(payload):
    mid = payload.get("id")
    mouse = AttackSharkX3()
    mouse.state["macros"] = [m for m in mouse.state.get("macros", [])
                             if m.get("id") != mid]
    binds = mouse.state.get("macro_bindings") or {}
    mouse.state["macro_bindings"] = {b: v for b, v in binds.items()
                                     if (v or {}).get("id") != mid}
    mouse.save()
    _sync_engine(mouse)
    return _snapshot(mouse.state)


def macro_bind(payload):
    button = int(payload.get("button"))
    if button not in BINDABLE:
        raise ValueError(f"nothing to bind to: {button} is not one of "
                         f"{list(BINDABLE)}")
    btn = str(button)
    mouse = AttackSharkX3()
    binds = dict(mouse.state.get("macro_bindings") or {})
    if payload.get("id"):
        binds[btn] = {"id": payload["id"],
                      "passthrough": bool(payload.get("passthrough"))}
    else:
        binds.pop(btn, None)
    mouse.state["macro_bindings"] = binds
    mouse.save()
    _sync_engine(mouse)
    return _snapshot(mouse.state)


def macro_engine(payload):
    mouse = AttackSharkX3()
    mouse.state["engine_on"] = bool(payload.get("on"))
    mouse.save()
    _sync_engine(mouse)
    if mouse.state["engine_on"] and not ENGINE.active:
        raise OSError(ENGINE.last_error or "could not install the input hook")
    return _snapshot(mouse.state)


def _find_macro(mouse, mid):
    for raw in mouse.state.get("macros", []):
        if raw.get("id") == mid:
            return M.validate(raw)
    raise ValueError("no such macro")


def _preview(mac, stop):
    hostrun.play(mac, stop, ENGINE.registry)


def macro_test(payload):
    """Play a macro once, right now, so the editor can preview it."""
    mouse = AttackSharkX3()
    mac = _find_macro(mouse, payload.get("id"))
    mac["repeat"], mac["count"] = "once", 1
    stop = threading.Event()
    threading.Thread(target=_preview, args=(mac, stop), daemon=True).start()
    return {"ok": True, "played": mac["name"], "backend": "sendinput"}


def macro_flash(payload):
    """Upload a key-only macro into the mouse and point a button at it."""
    mouse = AttackSharkX3()
    mac = _find_macro(mouse, payload.get("id"))
    ok, why = M.device_support(mac)
    if not ok:
        raise ValueError(why)
    chunks = M.build_device_upload(mac)
    btn = payload.get("button")
    with _lock:
        with mouse:
            for c in chunks:
                mouse._send(c, "macro chunk")
            if btn is not None:
                buttons = list(mouse.state["buttons"])
                buttons[P.BUTTON_SLOT[int(btn)]] = list(M.button_slot_entry(0))
                mouse.state["buttons"] = buttons
                mouse._send(P.build_buttons(buttons), "buttons")
        mouse.save()
    return _snapshot(mouse.state)


LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def _profile_switch(prof):
    """Foreground moved to (or away from) a profiled program."""
    _log_patch((prof or {}).get("set") or {},
               f"profile={prof['name']!r}" if prof else "profile=none (base)")
    mouse = AttackSharkX3()
    # the script follows the profile even with the mouse unplugged: it is
    # host software, and a game's script must not keep running in the browser
    _sync_scripts(mouse, prof)
    if not AttackSharkX3.discover():
        return
    with _lock:
        _push_state(PR.effective(mouse.state, prof))
    _sync_engine(mouse)


# ------------------------------------------------------------- scripts ---
def _script_record(state):
    """The script that should be running for this effective state, if any."""
    sid = state.get("script_id")
    if not state.get("scripts_on") or not sid:
        return None
    for raw in state.get("scripts") or []:
        if raw.get("id") == sid:
            try:
                return SC.validate(raw)
            except SC.ScriptError:
                return None
    return None


def _sync_scripts(mouse, prof=False):
    """Run the script the profile in front calls for (G HUB: one per profile)."""
    if prof is False:
        prof = PR.WATCHER.active_profile(mouse.state)
    state = PR.effective(mouse.state, prof) if prof else mouse.state
    owner = prof["name"] if prof and prof.get("script") is not None else None
    SC.HOST.activate(_script_record(state), owner)


def _script_dpi(values, index):
    """SetMouseDPITable / SetMouseDPITableIndex: real DPI on the mouse, held
    only in memory. The saved configuration never sees it."""
    over = SC.HOST.dpi_state
    st = json.loads(json.dumps(PR.effective(AttackSharkX3().state)))
    if values is not None:
        vals = [min(P.DPI_MAX, max(P.DPI_MIN, int(round(v / P.DPI_STEP)) * P.DPI_STEP))
                for v in values][:P.DPI_SLOTS]
        if not vals:
            raise ValueError("the DPI table is empty")
        over["dpi"] = vals
        over.setdefault("active_stage", 0)
    st.update(over)
    if index is not None:                      # 1-based, as in G HUB
        if not 1 <= index <= len(st["dpi"]):
            raise ValueError(f"index {index} is outside the DPI table "
                             f"(1-{len(st['dpi'])})")
        over["active_stage"] = st["active_stage"] = index - 1
    st["active_stage"] = min(st["active_stage"], len(st["dpi"]) - 1)
    st["enabled_mask"] = (1 << len(st["dpi"])) - 1
    st["colors"] = [tuple(c) for c in st.get("colors", [])]
    live = _device_for(st)
    built = live.packets()
    with _lock:
        with live:
            live._send(built["commit"], "commit")
            live._send(built["sensor"], "sensor (script)")


def _script_restore():
    if AttackSharkX3.discover():
        with _lock:
            _push_state(PR.effective(AttackSharkX3().state))


def _script_macro(name):
    for raw in PR.effective(AttackSharkX3().state).get("macros", []):
        if raw.get("name") == name:
            try:
                return M.validate(raw)
            except M.MacroError:
                return None
    return None


SC.HOST.dpi_callback = _script_dpi
SC.HOST.restore_callback = _script_restore
SC.HOST.macro_lookup = _script_macro


def script_save(payload):
    rec = SC.validate(payload.get("script") or {})
    mouse = AttackSharkX3()
    lst = [x for x in mouse.state.get("scripts") or [] if x.get("id") != rec["id"]]
    lst.append(rec)
    mouse.state["scripts"] = lst
    err = SC.check_syntax(rec["source"]) if payload.get("run") else None
    if payload.get("run") and not err:         # G HUB's "Save and run"
        if not mouse.state.get("script_id"):
            mouse.state["script_id"] = rec["id"]
        mouse.state["scripts_on"] = True
    mouse.save()
    if err:                                    # saved, but not run
        SC.HOST.log_line(f"[not run - {err}]\n", "error")
        raise SC.ScriptError(err)
    if payload.get("run"):
        SC.HOST.deactivate()                   # same source still restarts
    _sync_scripts(mouse)
    out = _snapshot(mouse.state)
    out["saved"] = rec["id"]
    return out


def script_delete(payload):
    sid = payload.get("id")
    mouse = AttackSharkX3()
    mouse.state["scripts"] = [x for x in mouse.state.get("scripts") or []
                              if x.get("id") != sid]
    if mouse.state.get("script_id") == sid:
        mouse.state["script_id"] = None
    profs = []
    for prof in mouse.state.get("profiles") or []:
        if prof.get("script") == sid:
            prof = dict(prof, script=None)
        profs.append(prof)
    mouse.state["profiles"] = profs
    mouse.save()
    _sync_scripts(mouse)
    return _snapshot(mouse.state)


def script_assign(payload):
    """Which script the base configuration runs (empty = none)."""
    mouse = AttackSharkX3()
    sid = payload.get("id") or None
    if sid and not any(x.get("id") == sid for x in mouse.state.get("scripts") or []):
        raise ValueError("no such script")
    mouse.state["script_id"] = sid
    mouse.save()
    _sync_scripts(mouse)
    return _snapshot(mouse.state)


def script_toggle(payload):
    mouse = AttackSharkX3()
    mouse.state["scripts_on"] = bool(payload.get("on"))
    mouse.save()
    _sync_scripts(mouse)
    return _snapshot(mouse.state)


def script_stop():
    SC.HOST.stop("stopped from the editor")
    return _snapshot(AttackSharkX3().state)


def script_run():
    mouse = AttackSharkX3()
    SC.HOST.deactivate()
    _sync_scripts(mouse)
    return _snapshot(mouse.state)


def profile_save(payload):
    prof = PR.validate(payload.get("profile") or {}, tuple(P.POLLING_RATES))
    mouse = AttackSharkX3()
    lst = [p for p in mouse.state.get("profiles") or [] if p.get("id") != prof["id"]]
    taken = {e for p in lst for e in p["exes"]}
    clash = [e for e in prof["exes"] if e in taken]
    if clash:
        raise ValueError(f"{', '.join(clash)} already belongs to another profile")
    lst.append(prof)
    mouse.state["profiles"] = lst
    mouse.save()
    PR.WATCHER.recheck()
    return _snapshot(mouse.state)


def profile_delete(payload):
    mouse = AttackSharkX3()
    mouse.state["profiles"] = [p for p in mouse.state.get("profiles") or []
                               if p.get("id") != payload.get("id")]
    mouse.save()
    PR.WATCHER.recheck()
    return _snapshot(mouse.state)


def profile_toggle(payload):
    mouse = AttackSharkX3()
    mouse.state["profiles_on"] = bool(payload.get("on"))
    mouse.save()
    PR.WATCHER.recheck()
    return _snapshot(mouse.state)


BACKUP_VERSION = 1


def backup():
    """Everything a new PC needs: settings, macros, profiles, saved test runs."""
    return {"kind": "prodmutant-x3-backup", "version": BACKUP_VERSION,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": AttackSharkX3().state, "perf_history": perf.history()}


def restore(payload):
    """Put a backup back. A bare settings export (the old format) works too.

    Every macro and profile is validated before anything is written, so a
    damaged file changes nothing rather than half of everything.
    """
    if payload.get("kind") == "prodmutant-x3-backup":
        incoming, history = payload.get("state") or {}, payload.get("perf_history")
    else:
        incoming, history = payload, None
    if not isinstance(incoming, dict) or "dpi" not in incoming:
        raise ValueError("that file is not a settings export or backup")
    macros = [M.validate(m) for m in incoming.get("macros") or []]
    profs = [PR.validate(p, tuple(P.POLLING_RATES)) for p in incoming.get("profiles") or []]
    scripts = [SC.validate(x) for x in incoming.get("scripts") or []]

    mouse = AttackSharkX3()
    keep = {k: v for k, v in incoming.items() if k in mouse.state or k in (
        "macros", "profiles", "profiles_on", "macro_bindings", "engine_on",
        "scripts", "script_id", "scripts_on")}
    keep["macros"], keep["profiles"], keep["scripts"] = macros, profs, scripts
    mouse.state.update(keep)
    mouse.state["colors"] = [tuple(c) for c in mouse.state.get("colors", [])]
    _device_for(PR.effective(mouse.state)).packets()        # validates the rest
    mouse.save()
    if isinstance(history, list):
        perf._history_write(history)
    if AttackSharkX3.discover():
        with _lock:
            _push_state(PR.effective(mouse.state))
    _sync_engine(mouse)
    _sync_scripts(mouse)
    PR.WATCHER.recheck()
    return _snapshot(mouse.state)


def perf_start(payload):
    """Begin a measurement. Only the X3's own reports are recorded."""
    if perf.SAMPLER is None:
        raise ValueError("measurements need Windows")
    mode = payload.get("mode")
    if mode not in perf.MODES:
        raise ValueError(f"unknown test {mode!r}")
    params = {}
    if mode == "dpi":
        mm = float(payload.get("distance_mm") or 0)
        if not 10 <= mm <= 2000:
            raise ValueError("distance must be between 10 and 2000 mm")
        params["distance_mm"] = mm
    if mode == "lod":
        params["height_mm"] = round(float(payload.get("height_mm") or 0), 2)
        params["duration_s"] = 4
    if mode == "still":
        params["duration_s"] = max(3, min(60, float(payload.get("seconds") or 10)))
    if mode == "wheel":
        params["expected"] = int(payload.get("expected") or 0) or None
    perf.SAMPLER.start(mode, params)
    if mode in ("click", "wheel") and ENGINE.active:
        # A bound button (or wheel) would fire its macro, and the hook would
        # swallow the very input being measured. Paused for the test.
        ENGINE.stop()
        perf.SAMPLER.on_stop = lambda: _sync_engine(AttackSharkX3())
    return _perf_results()


def _perf_results():
    """Results judged against what the mouse is really set to right now -
    the active profile's DPI and rate, not the base settings."""
    return perf.results(PR.effective(AttackSharkX3().state),
                        _device_info().get("link"))


def perf_fix(payload):
    r = perf.system_fix(payload.get("what"))
    if r.pop("push", False) and AttackSharkX3.discover():
        push_all()          # whatever it was may have left its own settings
    return r


def perf_stop():
    if perf.SAMPLER is not None:
        perf.SAMPLER.stop()
    return _perf_results()


def _request_allowed(host, origin, port):
    """Whether a request may be served, from its Host and Origin headers.

    Listening on 127.0.0.1 stops anything on the network reaching this server.
    It does nothing about the browser already running on this machine: any page
    you visit can post to http://127.0.0.1:7332/ in the background, and the
    request arrives from the loopback address like any other.

    That matters more here than it would for most local servers, because of
    what this particular API can do. `/api/reset` wipes the mouse. Worse,
    `/api/macro/save` and `/api/macro/flash` write a **keystroke macro into the
    firmware** and bind it to a button - so a page you merely visited could
    leave a mouse button that types whatever it chose, in any application,
    surviving reboots and the removal of this software, because it lives in the
    mouse rather than on the PC.

    Two headers close it, and neither can be forged by a web page:

    * **Origin.** The browser sets it on every cross-origin request and a
      script cannot change or remove it. A request carrying an Origin that is
      not this server is a page attacking us, so it is refused. A request with
      no Origin at all is a program, not a page - curl, the CLI, a script - and
      those are allowed through, because none of them is the attacker this is
      defending against and refusing them would break scripting for no gain.

    * **Host.** Without checking it, an attacker can point a name they own at
      127.0.0.1 after the page loads - DNS rebinding - and from then on the
      browser considers their page *same origin* with this server, so it sends
      no Origin at all and can read every response. Requiring the Host to be a
      loopback name means their domain never matches and the rebind is inert.
    """
    name = (host or "").strip()
    if not name.endswith("]"):        # "[::1]" carries no port; "[::1]:7332" does
        name = name.rsplit(":", 1)[0]
    if name.lower() not in LOCAL_HOSTS:
        return False
    if origin:
        allowed = {f"http://{h}:{port}" for h in ("127.0.0.1", "localhost")}
        allowed.add(f"http://[::1]:{port}")
        if origin not in allowed:
            return False
    return True


def _custom(path):
    """Your own artwork instead of the shipped artwork, if you have put any there.

    `logo.custom.png` beside `logo.png` wins, and the same for the backdrop.
    The shipped artwork is the project's own and every build carries it; this
    is only for someone who wants their copy, run from source, to look
    different.

    Doing it here rather than in the page means nothing else has to know: the
    markup still asks for logo.png and the stylesheet still asks for
    backdrop.png. `.gitignore` covers `*.custom.*`, so a local face never
    becomes a commit.
    """
    stem, ext = os.path.splitext(path)
    mine = stem + ".custom" + ext
    return mine if os.path.isfile(mine) else path


class Handler(BaseHTTPRequestHandler):
    server_version = "attackshark"

    def log_message(self, fmt, *args):
        pass                                   # keep the console clean

    # ------------------------------------------------------------ helpers ---
    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, rel):
        path = os.path.normpath(os.path.join(WEB_ROOT, rel.lstrip("/")))
        if not path.startswith(WEB_ROOT) or not os.path.isfile(path):
            self.send_error(404)
            return
        path = _custom(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ----------------------------------------------------------- requests ---
    def _guard(self):
        """Refuse anything a page on another site sent us. See _request_allowed."""
        if _request_allowed(self.headers.get("Host"),
                            self.headers.get("Origin"),
                            self.server.server_address[1]):
            return True
        self.send_error(403, "cross-origin request refused")
        return False

    def do_GET(self):
        if not self._guard():
            return
        path = self.path.split("?", 1)[0]          # ?theme=... must still serve
        if path in ("/", "/index.html"):
            return self._send_file("index.html")
        if path == "/api/state":
            return self._send_json(_snapshot(AttackSharkX3().state))
        if path == "/api/script/log":
            since = 0
            for part in (self.path.split("?", 1) + [""])[1].split("&"):
                if part.startswith("since=") and part[6:].isdigit():
                    since = int(part[6:])
            return self._send_json({"lines": SC.HOST.log_since(since),
                                    "host": SC.HOST.status()})
        if path == "/api/backup":
            return self._send_json(backup())
        if path == "/api/programs":
            return self._send_json({"programs": PR.running_programs()})
        if path == "/api/perf/results":
            return self._send_json(_perf_results())
        if path == "/api/perf/history":
            return self._send_json({"history": perf.history()})
        if path == "/api/perf/usb":
            return self._send_json(perf.usb_port())
        if path == "/api/perf/system":
            return self._send_json(perf.system_check(AttackSharkX3().state))
        if path.startswith("/api/"):
            return self.send_error(404)
        return self._send_file(path)

    def do_POST(self):
        if not self._guard():
            return
        self.path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._send_json({"error": "bad json"}, 400)
        try:
            if self.path == "/api/set":
                return self._send_json(apply_patch(payload))
            if self.path == "/api/apply":
                return self._send_json(push_all())
            if self.path == "/api/reset":
                return self._send_json(reset_factory())
            if self.path == "/api/macro/save":
                return self._send_json(macro_save(payload))
            if self.path == "/api/macro/delete":
                return self._send_json(macro_delete(payload))
            if self.path == "/api/macro/bind":
                return self._send_json(macro_bind(payload))
            if self.path == "/api/macro/engine":
                return self._send_json(macro_engine(payload))
            if self.path == "/api/macro/test":
                return self._send_json(macro_test(payload))
            if self.path == "/api/macro/flash":
                return self._send_json(macro_flash(payload))
            if self.path == "/api/script/save":
                return self._send_json(script_save(payload))
            if self.path == "/api/script/delete":
                return self._send_json(script_delete(payload))
            if self.path == "/api/script/assign":
                return self._send_json(script_assign(payload))
            if self.path == "/api/script/toggle":
                return self._send_json(script_toggle(payload))
            if self.path == "/api/script/stop":
                return self._send_json(script_stop())
            if self.path == "/api/script/run":
                return self._send_json(script_run())
            if self.path == "/api/script/check":
                return self._send_json({"error": SC.check_syntax(
                    str(payload.get("source") or ""))})
            if self.path == "/api/restore":
                return self._send_json(restore(payload))
            if self.path == "/api/profile/save":
                return self._send_json(profile_save(payload))
            if self.path == "/api/profile/delete":
                return self._send_json(profile_delete(payload))
            if self.path == "/api/profile/toggle":
                return self._send_json(profile_toggle(payload))
            if self.path == "/api/perf/start":
                return self._send_json(perf_start(payload))
            if self.path == "/api/perf/stop":
                return self._send_json(perf_stop())
            if self.path == "/api/perf/fix":
                return self._send_json(perf_fix(payload))
            if self.path == "/api/perf/history/delete":
                return self._send_json({"history": perf.history_delete(payload.get("index"))})
        except DeviceNotFound as e:
            return self._send_json({"error": str(e), "kind": "disconnected"}, 503)
        except (M.MacroError, ValueError, KeyError, TypeError) as e:
            return self._send_json({"error": str(e), "kind": "invalid"}, 400)
        except OSError as e:
            return self._send_json({"error": str(e), "kind": "io"}, 500)
        return self.send_error(404)


def resync_device():
    """Push the whole configuration once at startup.

    The mouse answers no reads, so the app cannot discover what the device
    actually holds - and anything else that talks to it (the vendor tool, a
    capture replay, another machine) silently leaves the two disagreeing. The
    symptom is nasty because it looks like a broken feature: the UI shows
    lift-off 1 mm while the mouse is on 2 mm, so toggling it "does nothing".

    The vendor app has the same problem and solves it the same way, pushing its
    full burst on launch. Doing it here means the device always matches what is
    on screen from the first frame.
    """
    mouse = AttackSharkX3()
    if not AttackSharkX3.discover():
        return False
    with _lock:
        _push_state(PR.effective(mouse.state))
    return True


def serve(port=DEFAULT_PORT, open_browser=True):
    _load_battery_cache()          # show the last known level immediately
    threading.Thread(target=_status_monitor, daemon=True).start()
    PR.WATCHER.load_state = lambda: AttackSharkX3().state
    PR.WATCHER.on_change = _profile_switch
    PR.WATCHER.start()
    try:
        _sync_engine(AttackSharkX3())        # restore bindings from last run
    except Exception:
        pass
    try:
        _sync_scripts(AttackSharkX3())
    except Exception as exc:
        print(f"could not start the Lua script: {exc}")
    try:
        if resync_device():
            print("configuration pushed - the mouse now matches the interface")
        else:
            print("mouse not detected; settings will be pushed when it appears")
    except Exception as exc:
        print(f"could not push configuration at startup: {exc}")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"attackshark ui -> {url}   (ctrl-c to stop)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
