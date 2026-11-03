"""Battery status decode: pin parse_status against every captured frame.

The battery reading is derived, not round-tripped like the config packets, so
its correctness argument is different: decode each real frame we have seen and
assert the voltage, the charge state and the plausibility come out right, and
check the voltage->SoC curve is monotonic and sensibly anchored.

Run:  python tests/test_battery.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from attackshark import protocol as P  # noqa: E402


def h(s):
    return bytes.fromhex(s.replace(" ", ""))


# frame -> expected (volts, charging, plausible, on_battery, cable_present)
# byte 4 is a counter (seen 7/8/9 live on battery), NOT a cable flag - the
# 0x07 and 0x0c frames below guard against decoding it as one again.
FRAMES = {
    "03 10 40 01 07": (4.00, False, True,  True,  False),   # dongle, byte4=7
    "03 10 40 01 08": (4.00, False, True,  True,  False),   # dongle, byte4=8
    "03 10 40 01 09": (4.00, False, True,  True,  False),   # dongle, byte4=9
    "03 10 50 00 0c": (5.00, True,  True,  False, True),    # cable: 5 V bus
    "03 10 03 00 ff": (0.19, False, False, False, False),   # placeholder junk
    "03 10 3d 01 08": (3.81, False, True,  True,  False),   # mid discharge
    "03 10 3b 01 08": (3.69, False, True,  True,  False),   # nearly flat
}

ok = True


def check(cond, msg):
    global ok
    print(("  ok   " if cond else "  FAIL ") + msg)
    ok = ok and cond


print("frame decode:")
for frame, (volts, charging, plausible, onbatt, cable) in FRAMES.items():
    st = P.parse_status(h(frame))
    check(st["volts"] == volts, f"{frame}  volts {st['volts']} == {volts}")
    check(st["charging"] == charging,
          f"{frame}  charging {st['charging']} == {charging}")
    check(st["plausible"] == plausible,
          f"{frame}  plausible {st['plausible']} == {plausible}")
    check(st["on_battery"] == onbatt, f"{frame}  on_battery == {onbatt}")
    check(st["cable_present"] == cable, f"{frame}  cable_present == {cable}")

print("\npercent is only offered for a plausible, non-charging cell:")
check(P.parse_status(h("03 10 50 00 0c"))["percent"] is None,
      "no percent while charging on the bus")
check(P.parse_status(h("03 10 03 00 ff"))["percent"] is None,
      "no percent for the implausible placeholder")
check(isinstance(P.parse_status(h("03 10 40 01 08"))["percent"], int),
      "a real cell frame yields an integer percent")

print("\nvoltage -> SoC curve:")
# Anchored to the vendor app: at 0x40 = 4.00 V the official tool reads 70%, so
# the curve must agree there (it guessed 90% then 78% before; both were wrong).
p400 = P.volts_to_percent(4.00)
check(68 <= p400 <= 72, f"4.00 V -> {p400}% matches the vendor's 70% anchor")
check(P.volts_to_percent(4.20) == 100, "4.20 V -> 100%")
check(P.volts_to_percent(3.27) == 0, "3.27 V -> 0%")
check(P.volts_to_percent(3.00) == 0, "below-range clamps to 0%")
check(P.volts_to_percent(4.35) == 100, "above-range clamps to 100%")

# monotonic non-decreasing across the whole span
prev, mono = -1, True
v = 3.2
while v <= 4.3:
    cur = P.volts_to_percent(round(v, 3))
    if cur < prev:
        mono = False
    prev = cur
    v += 0.01
check(mono, "percent never decreases as voltage rises")

print("\n" + ("PASS - battery decode matches every captured frame"
              if ok else "FAILURES above"))
sys.exit(0 if ok else 1)
