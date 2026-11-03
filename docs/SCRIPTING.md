# Lua scripting

The Scripts page runs Lua 5.4 scripts on the same model as Logitech G HUB.
This file is the reference. The page has a shorter one under *API reference*.

## The model

A script is Lua source that defines one function:

```lua
function OnEvent(event, arg, family)
end
```

The host calls it, and the script answers through the API below. Everything
else follows G HUB:

| | |
|---|---|
| Scripts per profile | One. The normal settings choose one on the Scripts page. A per-app profile can use the same one, its own, or none (Profiles → Lua script). |
| Lifetime | When the profile in front changes, the old script gets `PROFILE_DEACTIVATED` and about one second to finish. Then a **fresh** Lua state loads the new script and gets `PROFILE_ACTIVATED`. Globals do not carry over. |
| Threading | One thread per script. Events are queued (256 at most) and delivered one at a time, so while `OnEvent` is in a `Sleep` or a loop, later events wait. That is what makes `repeat … until not IsMouseButtonPressed(1)` work. |
| Save and run | The old script gets `PROFILE_DEACTIVATED` and the new source is loaded, even if the source did not change. A syntax error saves the text and leaves the old script running. |
| Is the press consumed? | No, as in G HUB: the script sees the press and the press still happens. To make a button script-only, tick it under **Swallow** in the editor (right, middle, back, forward). G HUB does the same thing by unassigning the button. The X3 has no channel that reports an unassigned button, so the hook swallows it instead. |

### Events

| event | arg | family |
|---|---|---|
| `PROFILE_ACTIVATED` | 0 | `""` |
| `PROFILE_DEACTIVATED` | 0 | `""` |
| `MOUSE_BUTTON_PRESSED` | button | `"mouse"` |
| `MOUSE_BUTTON_RELEASED` | button | `"mouse"` |

Button numbers in events: **1 left, 2 right, 3 middle, 4 back, 5 forward.**
Button 1 is only delivered after `EnablePrimaryMouseButtonEvents(true)`.
The DPI button and the wheel are handled by the mouse itself and produce no
events, as on a G HUB mouse.

## API

**The numbering quirk is kept on purpose.** `PressMouseButton`,
`ReleaseMouseButton`, `PressAndReleaseMouseButton` and `IsMouseButtonPressed`
number the buttons **1 left, 2 middle, 3 right**, 4 back, 5 forward. That
differs from `OnEvent`, where 2 is right and 3 is middle. G HUB has always
worked this way and existing scripts depend on it.

| Function | Notes |
|---|---|
| `EnablePrimaryMouseButtonEvents(bool)` | Deliver left-button events. |
| `Sleep(ms)` | Pauses the script. Timer resolution is 1 ms. |
| `GetRunningTime()` | ms since the script was loaded. |
| `OutputLogMessage(fmt, ...)` | `string.format` into the console. `print` works too. |
| `ClearLog()` | |
| `OutputDebugMessage(fmt, ...)` | To `OutputDebugString` (DebugView). |
| `GetDate(format, time)` | `os.date`. |
| `PressKey(k, ...)`, `ReleaseKey`, `PressAndReleaseKey` | Key names or scan codes, several at once. |
| `IsModifierPressed(name)` | `lalt ralt alt lshift rshift shift lctrl rctrl ctrl` |
| `IsKeyLockOn(name)` | `scrolllock capslock numlock` |
| `PressMouseButton(n)`, `ReleaseMouseButton`, `PressAndReleaseMouseButton` | 1-5, output numbering. |
| `IsMouseButtonPressed(n)` | The physical state, output numbering. |
| `MoveMouseRelative(dx, dy)` | One relative move. |
| `MoveMouseTo(x, y)` | Absolute position, 0-65535 across the primary display. |
| `MoveMouseToVirtual(x, y)` | Absolute position, 0-65535 across the whole desktop. |
| `GetMousePosition()` | Returns `x, y` in the same units. |
| `MoveMouseWheel(n)` | Notches; positive is up. |
| `SetMouseDPITable({dpi, ...}, index)` | Up to 8 stages, 50-26000 in steps of 50, sent to the mouse. The index is 1-based. |
| `SetMouseDPITableIndex(i)` | 1-based. |
| `PlayMacro(name)` | Runs a macro from the Macros page once, without blocking. |
| `PressMacro(name)` / `ReleaseMacro(name)` | Starts a macro with its own repeat mode, or stops it. |
| `AbortMacro()` | Stops every macro this script started. |
| `SetMouseSpeed(n)`, `GetMouseSpeed()`, `IncrementMouseSpeed(n)`, `DecrementMouseSpeed(n)` | Windows pointer speed, 1-20. |
| `GetMKeyState()` / `SetMKeyState()` | Keyboard M-keys. Returns 1 / does nothing. |
| `OutputLCDMessage`, `ClearLCD`, `SetBacklightColor`, `SetSteeringWheelProperty` | Accepted and ignored, with one note in the console. The X3 has no LCD, and its lighting protocol is not decoded yet. |

DPI that a script sets is never saved. It is reverted when the script ends or
the profile changes, and the saved configuration is pushed back.

### Key names

`escape f1-f24 printscreen scrolllock pause tilde 1-0 minus equal backspace
tab q-p lbracket rbracket backslash capslock a-l semicolon quote enter lshift
non_us_slash z-m comma period slash rshift lctrl lgui lalt spacebar ralt rgui
appkey rctrl insert home pageup delete end pagedown up left down right numlock
numslash numminus num0-num9 numplus numenter numperiod media_prev_track
media_play_pause media_next_track media_stop volume_up volume_down volume_mute`

A number is taken as a set-1 scan code. Extended (`E0`) keys carry `0x100`,
for example `0x11D` for right Ctrl, the same convention G HUB uses.

## The sandbox

A script gets base Lua, `string`, `table`, `math`, `utf8` and `coroutine`, plus
`os.time`, `os.clock`, `os.date` and `os.difftime`. It does **not** get `io`,
the rest of `os`, `debug`, `require`/`package`, `dofile`/`loadfile`,
`string.dump`, binary chunks, or anything from Python. lupa normally exposes a
`python` global and lets Lua read the attributes of any Python object it is
handed. Both are removed, and every API function is a Lua closure, so there is
no Python object to inspect.

## Stopping

There are three ways: **Stop** in the editor, the on/off switch, or
**Ctrl+Alt+Pause** from anywhere. A script stuck in a loop is stopped too.

A count hook raises a stop error every 4000 VM instructions once a stop is
requested, and every API call checks for one. `pcall`, `xpcall` and
`coroutine.resume`/`wrap` are wrapped so the stop error cannot be caught.
Measured: a script spinning inside `pcall` stops in about 0.2 ms.

When a script stops, any key or button it left pressed is released, and any
macro it started is stopped.

## Example

The usual DPI shift (sniper button) on the back button:

```lua
function OnEvent(event, arg)
	if event == "MOUSE_BUTTON_PRESSED" and arg == 4 then
		SetMouseDPITableIndex(1)
	elseif event == "MOUSE_BUTTON_RELEASED" and arg == 4 then
		SetMouseDPITableIndex(2)
	end
end
```

Tick *back* under Swallow if the button should not also act as Back.

## Implementation

`attackshark/script.py`: `Runner` holds one Lua state, its thread and its
queue. `ScriptHost` holds the hook, the log and profile switching. `server.py`
picks the script for the profile in front (`_sync_scripts`) and supplies the
DPI and macro callbacks. Tests: `python tests/test_script.py`.
