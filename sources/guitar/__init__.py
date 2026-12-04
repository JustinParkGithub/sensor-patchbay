"""Guitar pitch from the ESP32 tuner sketch (``firmware/esp32_tuner``), read over
USB serial with `pyserial`.

The ESP32 samples the guitar on its ADC, runs pitch detection, and prints one
line per analysis buffer that holds a clear pitch::

    E 2    82.41 Hz   -3.2 cents  flat  (tune up)
    A#3   233.08 Hz   +1.0 cents  IN TUNE

Silence prints nothing, so every gate here stays up for ``hold`` seconds after
the last line that set it, then drops. Set ``hold`` a little longer than one
analysis buffer (pitch::N / FS seconds) or a ringing note will flicker.

Ports
-----
  pitch.hz       scalar  detected frequency, Hz (0 when silent)
  pitch.midi     scalar  MIDI note number of the nearest note (E2 = 40)
  pitch.cents    scalar  -50..+50, how far off the nearest note
  pitch.active   event   a pitch is being detected
  tune.in / tune.flat / tune.sharp
                 event   |cents| < in_tune, or below / above that
  string.E2 .. string.E4
                 event   the nearest note is that open string (standard tuning)
  note.C .. note.B
                 event   pitch class of the nearest note, any octave
                         (sharps are spelled ``s``: ``note.Cs`` is C#)

The port is re-opened if the board is unplugged, so the source can be added
before the ESP32 is connected. With ``port`` left empty the first USB serial
device that looks like an ESP32 dev board (CP210x, CH34x, FTDI, Espressif) is
used.
"""

from __future__ import annotations

import re
import threading
import time

from engine.registry import register_source
from engine.signals import PortSpec, SCALAR, EVENT
from sources.base import Source

NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_FLATS = {"Db": 1, "Eb": 3, "Gb": 6, "Ab": 8, "Bb": 10, "Cb": 11, "Fb": 4, "E#": 5, "B#": 0}
_PC = {**{n: i for i, n in enumerate(NOTES)}, **_FLATS}

# Standard tuning, low to high: (port suffix, MIDI note).
STRINGS = [("E2", 40), ("A2", 45), ("D3", 50), ("G3", 55), ("B3", 59), ("E4", 64)]

# USB-UART bridges found on ESP32 dev boards, by USB vendor id.
_ESP_VIDS = {0x10C4: "CP210x", 0x1A86: "CH34x", 0x0403: "FTDI", 0x303A: "Espressif"}

# "E 2   82.41 Hz  -3.2 cents ..." (the sketch pads the name to two characters).
_LINE = re.compile(r"^\s*([A-G][#b]?)\s*(-?\d+)\s+([\d.]+)\s*Hz\s+([+-]?[\d.]+)\s*cents")


def _port_id(name: str) -> str:
    return "note." + name.replace("#", "s")


PORTS = [
    PortSpec("pitch.hz", SCALAR, "pitch.hz", "pitch", "Hz", "0 when silent"),
    PortSpec("pitch.midi", SCALAR, "pitch.midi", "pitch", "", "nearest note; E2 = 40, A4 = 69"),
    PortSpec("pitch.cents", SCALAR, "pitch.cents", "pitch", "cents", "-50..50 from the nearest note"),
    PortSpec("pitch.active", EVENT, "pitch.active", "pitch", "", "a clear pitch is being detected"),
    PortSpec("tune.in", EVENT, "tune.in", "tuning", "", "within in_tune cents"),
    PortSpec("tune.flat", EVENT, "tune.flat", "tuning", "", "below: tune up"),
    PortSpec("tune.sharp", EVENT, "tune.sharp", "tuning", "", "above: tune down"),
]
PORTS += [PortSpec(f"string.{s}", EVENT, f"string.{s}", "strings", "", f"open {s} (MIDI {m})")
          for s, m in STRINGS]
PORTS += [PortSpec(_port_id(n), EVENT, f"note.{n}", "notes", "", "any octave") for n in NOTES]


def parse_line(line: str):
    """``(hz, midi, cents)`` from one line of the sketch's output, or None."""
    m = _LINE.match(line)
    if not m:
        return None
    name, octave, hz, cents = m.groups()
    if name not in _PC:
        return None
    try:
        return float(hz), 12 * (int(octave) + 1) + _PC[name], float(cents)
    except ValueError:
        return None


def ports_for(hz: float, midi: int, cents: float, in_tune: float) -> dict:
    """Every port's value for one detected pitch."""
    out = {p.id: 0.0 for p in PORTS}
    out["pitch.hz"] = hz
    out["pitch.midi"] = float(midi)
    out["pitch.cents"] = cents
    out["pitch.active"] = 1.0
    if abs(cents) < in_tune:
        out["tune.in"] = 1.0
    else:
        out["tune.flat" if cents < 0 else "tune.sharp"] = 1.0
    for s, m in STRINGS:
        if midi == m:
            out[f"string.{s}"] = 1.0
    out[_port_id(NOTES[midi % 12])] = 1.0
    return out


def find_port() -> str | None:
    """The first serial device that looks like an ESP32 board."""
    from serial.tools import list_ports
    for p in list_ports.comports():
        if p.vid in _ESP_VIDS:
            return p.device
    return None


@register_source
class Guitar(Source):
    type = "guitar"
    id = "guitar"
    label = "Guitar (ESP32 tuner)"
    PORTS = PORTS
    ARGS = {
        "port": {"default": None, "type": str,
                 "help": "serial device, e.g. /dev/cu.usbserial-0001 or COM5; empty = auto-detect"},
        "baud": {"default": 115200, "type": int, "help": "must match Serial.begin() in the sketch"},
        "hold": {"default": 0.3, "type": float,
                 "help": "seconds a note stays up after its last report; > one analysis buffer"},
        "in_tune": {"default": 5.0, "type": float, "help": "cents either side that count as in tune"},
    }

    @classmethod
    def available(cls):
        try:
            import serial  # noqa: F401
        except Exception as e:
            return False, f"needs pyserial ({e})"
        return True

    def __init__(self, port=None, baud=115200, hold=0.3, in_tune=5.0):
        import serial  # noqa: F401  (fail at construction, like the other sources)
        self._port = (port or "").strip() or None
        self._baud = int(baud)
        self._hold = max(0.0, float(hold))
        self._in_tune = abs(float(in_tune))
        self._state = "searching"
        self._lock = threading.Lock()
        self._silent = {p.id: 0.0 for p in PORTS}
        self._latest = dict(self._silent)
        self._seen = 0.0          # perf_counter of the last parsed line
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, name=self.type, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    def status(self):
        return self._state

    def read(self):
        with self._lock:
            if time.perf_counter() - self._seen > self._hold:
                return dict(self._silent)
            return dict(self._latest)

    def feed(self, line: str, now: float | None = None) -> bool:
        """Take one line of the sketch's output. True if it held a pitch."""
        got = parse_line(line)
        if got is None:
            return False
        out = ports_for(*got, self._in_tune)
        with self._lock:
            self._latest = out
            self._seen = time.perf_counter() if now is None else now
        return True

    # ------------------------------------------------------------------
    def _run(self):
        import serial
        while not self._stop.is_set():
            device = self._port or find_port()
            if device is None:
                self._state = "searching"
                self._stop.wait(1.0)
                continue
            try:
                # The timeout keeps readline() from blocking stop(). Opening the
                # port resets most ESP32 boards; the sketch then reprints its banner.
                with serial.Serial(device, self._baud, timeout=0.2) as ser:
                    self._state = f"ok: {device}"
                    while not self._stop.is_set():
                        raw = ser.readline()
                        if raw:
                            self.feed(raw.decode("ascii", errors="replace"))
            except (serial.SerialException, OSError) as e:
                self._state = f"disconnected: {e}" if self._port else "searching"
                self._stop.wait(1.0)
        self._state = "stopped"
