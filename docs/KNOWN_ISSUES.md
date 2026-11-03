# Known issues and unfinished work

What is wrong with this driver, what is missing from it, and what someone would
have to do to fix each thing. This is deliberately separate from
[`FINDINGS.md`](FINDINGS.md), which is the research record: that document says
what was *learned*, this one says what is still *broken*.

Nothing here is hidden behind a caveat elsewhere. If a number on screen is a
guess, it is listed below as a guess.

**Found something, or fixed something?** Email **prodmutant@gmail.com**.

---

## 1. The battery percentage is an estimate, and it is not reliably correct

This is the biggest known defect and the one most likely to be noticed. The
percentage shown in the header is **derived**, not reported. The device never
sends a percentage. The interface marks it as unverified for that reason, but
the short version is: treat it as a rough band, not a figure.

### What you will actually see

- The percentage sits on the same number for hours, then jumps several points
  at once.
- It can differ from what the vendor software shows for the same mouse at the
  same moment.
- It occasionally reads high or low right after the mouse wakes.
- With nothing plugged in, it has been seen to claim it is charging.
- After the mouse sleeps, the reading stops updating entirely and goes stale.

### Why, cause by cause

**a. The resolution is about fifteen steps, in hardware.** Byte 2 of the status
report is a single byte in sixteenths of a volt. Across the usable range of a
1S lithium cell — roughly 3.30 V empty to 4.20 V full — that is only about
fifteen distinct values the device can *ever* send. The percentage therefore
moves in visible jumps and then sits still. That is not a stalled reading and
no amount of software can smooth it into a true 1 % figure; the information is
not in the report. The interface exposes `percent_step` so it can say how much
one hardware step is worth at the current level.

**b. The curve is now anchored to the vendor app at one point.** `LIION_CURVE` in
`protocol.py` passes through **(4.00 V, 70 %)**, because with the mouse at
`0x40` = 4.00 V the vendor software was observed reading **70 %** (live, 2026-11-03).
Earlier curves guessed 90 % and then 78 % at that voltage; both were wrong, and
the 90 % was the reason the gauge read high and then seemed to collapse. The rest
of the curve is a LiPo-shaped interpolation around that anchor with the usual
endpoints (3.27 V empty, 4.20 V full). One anchor is not a calibration: the shape
away from 4.00 V is still interpolated, so `percent_verified` stays False. A full
discharge logged against the vendor readout at several voltages (below) would pin
the whole curve.

**c. Byte 2 is read as voltage, now on more than a behavioural hunch.** The byte
reads `0x40`. As a voltage in sixteenths that is 4.00 V (~78 % on the curve); as
a raw percentage it is 64 %. The decode reads it as voltage, and two things back
that: the byte barely moves (what a cell voltage does, not a percentage), and
when the cable goes in it jumps to `0x50` — exactly 5.00 V, the USB bus. A
percentage has no reason to jump to 80 % the instant you plug in; a voltage
reading the bus instead of the cell is exactly what 5.00 V means. It still is
not nailed by a full discharge (see below), but the competing percentage reading
has to explain the 5.00-V-on-plug-in behaviour and cannot.

**The vendor software corroborates it (correction).** An earlier version of this
note said the vendor Power panel showed a flat `100 %` static image. That is now
overturned by live observation: at `0x40` the vendor app reads **70 %**, i.e. it
*does* track the cell, and 70 % against 4.00 V is a sane voltage→SoC mapping. The
curve is anchored to that figure (§1b). What was the single weakest link in the
whole battery decode is now its firmest point.

**d. The device emits frames that are not measurements.** Two kinds have been
seen with the level rock steady either side:

```
03 10 03 00 ff     0.19 V under the voltage reading - a placeholder
03 10 50 00 0c     5.00 V under the voltage reading - the bus, not the cell
```

The first is easy to reject: a lithium cell that reached 0.19 V would be
destroyed. The second is not, because 5.00 V is a perfectly legal value — it
just was not true at that moment, and it is why "charging" once appeared with
no cable attached. Note that under the *percentage* reading of byte 2 those
same frames are 3 % and 80 %, both entirely ordinary numbers — which is another
way of seeing how much rests on (c).

**e. The mouse sleeps, so there is nothing to read.** The status report is
input-only; there is no feature report to poll and `HidD_GetFeature` answers
nothing. The mouse emits a report shortly after the collection is opened and
then goes quiet, and once it is asleep it emits nothing at all. A reading can
therefore be minutes old with no error anywhere.

**f. The charge flag is now decoded, with voltage still primary.** Byte 3 reads
`1` on battery and `0` with the cable in, and byte 4 bit 2 (`0x04`) is set only
with the cable in; both are consistent across every captured frame. `parse_status`
now decides charging from the voltage first (above ~4.35 V can only be the bus,
which is physics) and falls back to the two flags agreeing (`cable_present and
not on_battery`) for the one case voltage misses — a cable plugged into a
part-charged cell, which still reads a cell voltage. `on_battery` and
`cable_present` are exposed on the status dict. This is consistent with the
captures but not yet confirmed live; plug the cable in and out while watching
`attackshark battery --raw` to turn it from consistent into confirmed.

### What the code already does about it

These are mitigations, not fixes. They stop the display lying loudly; they do
not make the number accurate.

- A validity window (`CELL_MIN_V` … `BUS_MAX_V`) rejects the placeholder frame
  outright, so it can no longer be shown as 0 %.
- `read_status()` takes several reports and returns the **mode**, so a single
  spurious frame cannot move the display. Ties go to the most recent.
- The last good reading is cached beside the state file, so the meter is not
  blank at startup while the mouse is still asleep.
- Readings carry an `age`, and anything older than three minutes is marked
  stale rather than presented as current.
- The measured voltage is shown next to the percentage, because the voltage is
  the part that was actually read.
- The CLI reads it on demand: `attackshark battery` (add `--raw` for the decoded
  fields), and `attackshark info` prints a battery line. Both open the status
  collection, which makes the mouse emit a report within a second or two.

### What would actually fix it

In the order that gives the most certainty per hour spent:

1. **Settle (c) first — everything else is downstream.** Run
   `tools/battery_log.py` and discharge the mouse from full to flat. If byte 2
   is a percentage it will descend roughly linearly to single digits; if it is
   a voltage in sixteenths it will fall fast at the top, crawl through the
   middle, then collapse — and it will stop around `0x35`–`0x36`, never near
   zero. One full discharge answers this permanently. Record what the vendor
   software claims at three or four points along the way, under controlled
   conditions this time.
2. **Replace the generic curve with measured points.** The same log gives them.
   Pair the byte with elapsed time under a constant load, or better, with a
   multimeter on the cell, and rewrite `LIION_CURVE` from the hardware. Set
   `percent_verified` to True only when the curve came from measurement.
3. **Confirm the charge flags live.** Bytes 3 and 4 are now decoded (§1f) and
   consistent across captures, but on captures alone. Run `tools/battery_probe.py`
   (or watch `attackshark battery --raw`) and plug the cable in and out a half
   dozen times; if `on_battery`/`cable_present` flip cleanly every time, the
   charge state is confirmed rather than merely consistent.
4. **Decode byte 4.** Seen as 7, 8, 9 and 12, unexplained. It may be a wake
   reason or a sample counter; if it distinguishes a real measurement from a
   placeholder it would be worth more than all of the above.
5. **Keep the collection open.** The current open / read / close cycle behaves
   like an on-demand read but cannot catch anything the mouse sends in between.
   A persistent reader would see every frame the device volunteers, which is
   the only way to learn what its natural reporting cadence actually is.

Until at least (1) and (2) are done, the honest description of this feature is
"a voltage read from the device, and an estimate derived from it" — which is
what the interface says.

---

## 2. Mouse movement runs on the host

The firmware **cannot generate movement**. Four independent lines of evidence
say so (see `FINDINGS.md` §4); the on-device macro engine is keyboard-only.
Movement macros are played by the host engine through `SendInput`.

---

## 3. Smaller open items

- **The interface trusts anything that can reach it with the right headers.**
  `_request_allowed` refuses cross-origin requests and rebound Host names, which
  is what stops a web page driving the API, but there is no authentication: any
  *program* running as you can drive it, and a program running as you could talk
  to the mouse directly anyway. See [`SECURITY.md`](../SECURITY.md).
- **Two of sixty captured packets are not rebuilt by the test suite.** Both are
  chunks of an *empty* macro, which has no events to rebuild from. Not a defect,
  but the headline "58/60" should not be read as two unexplained failures.
- **No settings can be read back from the device.** `HidD_GetFeature` answers
  nothing for every report ID, so the driver can never learn the mouse's actual
  state — it can only push its own. Everything it shows is what *it* last sent,
  which is why it re-pushes the full configuration at startup. If you change a
  setting from the vendor software while this is running, this will not know.
- **Lighting is entirely undone.** The vendor resources define twelve lighting
  modes, brightness, speed and a sixteen-colour palette, but the X3 build of the
  vendor UI never shows that page, so no traffic could be captured.
- **Firmware macro delays are not encoded.** The device macro block has twenty
  unexplained zero bytes; the vendor software stores delays and then discards
  them on upload. Device macros therefore run at the firmware's own rate.
- **Mouse buttons inside a device macro are untested.** The vendor editor does
  not offer them, so the event encoding was never sampled.
- **The wheel is a host trigger only.** Binding a macro to `wheel up` /
  `wheel down` works through the low-level hook, which sees `WM_MOUSEWHEEL`
  and swallows the notch the way it swallows a bound click.
- **The mouse's own wheel actions are not remapped.** Button slots 16 and 17
  hold the wheel defaults (`0x0A` down, `0x09` up), so in principle a *device*
  macro could be bound to a notch and run with nothing installed. Neither slot
  has been written to, and a wrong write there costs you the scroll wheel until
  the defaults are restored, so the wheel is driven from the host instead.
- **Angle snap, ripple control, motion sync and lift-off distance are written
  but not independently verified.** The bytes are confirmed against captures —
  the mouse receives exactly what the vendor tool sends — but no measurement was
  made of the sensor actually behaving differently afterwards.
- **Report `0x0C` is undecoded.** Two `(value, 0xFF-value)` pairs, always
  `0x01`, sent first in every burst. Probably profile select or a "begin
  config" marker.

---

## 4. Reporting something

Email **prodmutant@gmail.com**. Useful reports include: the exact bytes if you
have them (`tools/capture.py` logs them), what the mouse did versus what you
expected, and whether you are on the dongle or the cable — a surprising number
of behaviours differ between the two.
