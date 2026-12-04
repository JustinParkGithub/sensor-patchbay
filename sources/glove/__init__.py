from __future__ import annotations
import math
import signal
import sys
import threading
import time
import serial

import threading
import time

from engine.registry import register_source
from engine.signals import PortSpec, SCALAR
from sources.base import Source

# =============================================================================
# Configuration
# =============================================================================
PORT = "/dev/cu.usbmodem2101"  # Replace with your Arduino port
BAUD_RATE = 115200

# Sensitivity and Deadzone
SENSITIVITY = 0.15  # Multiplier for degrees/second -> pixels
DEADZONE = 1.5  # Minimum degrees/second to prevent drift

# # Hotkeys (using character keys so they work globally without focus)
# PAUSE_KEY = keyboard.Key.space  # Clutch: pause/unpause cursor movement
# CENTER_KEY_CHAR = "r"  # Reset cursor to center of primary screen
# QUIT_KEY = keyboard.Key.esc  # Alternative clean exit key

# Kalman Filter Tuning Parameters
Q_RATE = 0.05  # Process noise variance for angular velocity
Q_ACCEL = 40.0  # Process noise variance for angular acceleration
R_MEAS = 6.0  # Measurement noise variance (gyro sensor noise)

# Automatic Stationary Gyro Bias Calibration
STATIONARY_GYRO_THRESH = 2.5  # deg/s threshold to consider IMU stationary
GRAVITY_TOLERANCE = 0.15  # Allowed deviation from 1g for stationary check
BIAS_ALPHA = 0.01  # Adaptation rate for slow gyro bias drift

PORTS = [
    PortSpec("bend.0", SCALAR, "bend.0 (A0)", "flex", "", "0 flat .. 1 fully bent"),
    PortSpec("bend.1", SCALAR, "bend.1 (A1)", "flex", "", "0 flat .. 1 fully bent"),
    PortSpec("bend.2", SCALAR, "bend.2 (A2)", "flex", "", "0 flat .. 1 fully bent"),
    PortSpec("bend.3", SCALAR, "bend.3 (A3)", "flex", "", "0 flat .. 1 fully bent"),
    PortSpec("bend.max", SCALAR, "bend.max", "derived", "", "most-bent of the four channels"),
    PortSpec("move.x", SCALAR, "move.x", "tof", "", "Gyro's x aided with accel"),
    PortSpec("move.y", SCALAR, "move.y", "tof", "", "Gyro's y aided with accel"),
    PortSpec("move.z", SCALAR, "move.z", "tof", "", "Gyro's z aided with accel"),
]

ADC_MAX = 1023.0          # 10-bit ADC full scale
N_CHANNELS = 4            # A0, A1, A2, A3

@register_source
class KalmanGlove(Source):
    type = "kglove"
    id = "kglove"
    label = "Custom Glove with Kalman filter"
    PORTS = PORTS

    @classmethod
    def available(cls):
        try:
            import serial  # noqa: F401
        except Exception as e:
            return False, f"needs pyserial ({e})"
        return True

    ARGS = { }

    def __init__(self, port=PORT, baud=BAUD_RATE, autoscale=False):
        self._port_arg = port
        self._baud = baud
        self._autoscale = bool(autoscale)
        self._ser = None
        self._ok = False
        self._lock = threading.Lock()
        self._latest = {p.id: 0.0 for p in self.PORTS}
        self._min = [None] * N_CHANNELS   # per-channel running range for autoscale
        self._max = [None] * N_CHANNELS
        self._stop = threading.Event()
        self._thread = None
        self._frames = 0        # valid 4-int frames parsed since start
        self._unparsed = 0      # consecutive non-empty lines that didn't parse
        self._warned_format = False

        import serial  # raises ImportError if pyserial isn't installed
        self._serial_mod = serial
        # Open eagerly so a bad --source arg fails fast instead of degrading
        # to a "disconnected" module the UI silently shows no data for.
        self._open()

    # ------------------------------------------------------------------
    def _open(self):
        port = self._port_arg
        try:
            self._ser = self._serial_mod.Serial(port, self._baud, timeout=0.5)
        except self._serial_mod.SerialException as e:
            # errno 16 (EBUSY) almost always means another program already has
            # the port open — on macOS the Arduino IDE's Serial Monitor is the
            # usual culprit, and cu.* / tty.* are the same device so either one
            # locks out the other. Say so instead of surfacing "Resource busy".
            if getattr(e, "errno", None) == 16 or "Resource busy" in str(e):
                raise RuntimeError(
                    f"{port} is busy — another program has it open. Close the "
                    "Arduino Serial Monitor (or any other serial console), then "
                    "retry.") from e
            raise
        self._port_arg = port  # remember what we resolved to, for reconnects

    def start(self):
        self._thread = threading.Thread(target=self._poll, name="kglove", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass

    def status(self):
        if not self._ok:
            return "disconnected"
        # Bytes are arriving but nothing parses as a 4-int frame — almost always
        # the wrong sketch or a baud mismatch. Say so rather than reporting "ok"
        # while every port silently reads its initial 0.
        if self._frames == 0 and self._unparsed > 0:
            return "error: receiving data but no valid frames (wrong sketch or baud?)"
        return "ok"

    def read(self):
        with self._lock:
            return dict(self._latest)

    # ------------------------------------------------------------------
    def _poll(self):
        while not self._stop.is_set():
            try:
                line = self._ser.readline()
                self._ok = True  # the port is open and readable
                if not line:
                    continue  # read timeout with nothing waiting; keep last value
                self._ingest(line)
            except Exception:
                self._ok = False
                self._reconnect()

    def _reconnect(self):
        try:
            if self._ser:
                self._ser.close()
        except Exception:
            pass
        time.sleep(1.0)
        try:
            self._open()
        except Exception:
            pass  # keep retrying on the next loop iteration

    def _normalise(self, i: int, raw: int) -> float:
        """Map one channel's raw ADC count to 0..1."""
        if not self._autoscale:
            return raw / ADC_MAX
        lo, hi = self._min[i], self._max[i]
        lo = raw if lo is None else min(lo, raw)
        hi = raw if hi is None else max(hi, raw)
        self._min[i], self._max[i] = lo, hi
        if hi <= lo:
            return 0.0  # not enough travel seen yet to establish a range
        return (raw - lo) / (hi - lo)

    def _ingest(self, line: bytes):
        text = line.decode("ascii", "ignore").strip()
        parts = text.split()  # sketch separates columns with runs of spaces
        ints = None
        if len(parts) == N_CHANNELS:
            try:
                ints = tuple(int(x) for x in parts)
            except ValueError:
                ints = None
        if ints is None:
            # Not a data frame. A '#'-prefixed banner is tolerated; anything else
            # that keeps coming means the wrong sketch or baud. Warn once (only
            # before we've ever seen a real frame) so the operator gets a pointer
            # instead of a silent stream of zeros.
            if text:
                self._unparsed += 1
                if (self._frames == 0 and self._unparsed >= 20
                        and not self._warned_format):
                    self._warned_format = True
                    print(f"[bend4] receiving data on {self._port_arg} but no "
                          f"line parses as four ints (got e.g. {text!r}). Wrong "
                          f"sketch, or baud != {self._baud}? Upload "
                          "sources/bend4/firmware/bend4_nano/bend4_nano.ino.")
            return  # a banner line or a torn frame; wait for the next one
        self._frames += 1
        self._unparsed = 0

        vals = [self._normalise(i, raw) for i, raw in enumerate(ints)]
        out = {f"bend.{i}": v for i, v in enumerate(vals)}
        out["bend.max"] = max(vals)
        with self._lock:
            self._latest = out





class KinematicKalman1D:
    """2-state constant-acceleration Kalman Filter for 1D angular velocity."""

    def __init__(self, q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS):
        self.q_rate = q_rate
        self.q_accel = q_accel
        self.r_meas = r_meas
        self.reset()

    def reset(self):
        self.rate = 0.0
        self.accel = 0.0
        self.p00 = 1.0
        self.p01 = 0.0
        self.p10 = 0.0
        self.p11 = 1.0

    def update(self, measured_rate: float, dt: float) -> float:
        if dt <= 0.0 or dt > 0.1:
            dt = 0.01

        self.rate += dt * self.accel

        p00_pred = (
                self.p00 + dt * (self.p10 + self.p01) + (dt * dt) * self.p11 + self.q_rate
        )
        p01_pred = self.p01 + dt * self.p11
        p10_pred = self.p10 + dt * self.p11
        p11_pred = self.p11 + self.q_accel

        innovation = measured_rate - self.rate
        s = p00_pred + self.r_meas

        k0 = p00_pred / s
        k1 = p10_pred / s

        self.rate += k0 * innovation
        self.accel += k1 * innovation

        self.p00 = (1.0 - k0) * p00_pred
        self.p01 = (1.0 - k0) * p01_pred
        self.p10 = p10_pred - k1 * p00_pred
        self.p11 = p11_pred - k1 * p01_pred

        return self.rate


def apply_soft_deadzone(value: float, deadzone: float) -> float:
    if abs(value) <= deadzone:
        return 0.0
    return math.copysign(abs(value) - deadzone, value)


def get_screen_center() -> tuple[int, int]:
    try:
        import Quartz

        bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        return int(bounds.size.width / 2), int(bounds.size.height / 2)
    except Exception:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        w, h = root.winfo_screenwidth(), root.winfo_screenheight()
        root.destroy()
        return w // 2, h // 2


def main():
    stop_event = threading.Event()
    paused_event = threading.Event()
    center_requested = threading.Event()

    def handle_sigint(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    # def on_press(key):
    #     if stop_event.is_set():
    #         return False
    #
    #     if key == PAUSE_KEY:
    #         if paused_event.is_set():
    #             paused_event.clear()
    #             print("[RESUMED] Mouse tracking active.")
    #         else:
    #             paused_event.set()
    #             print("[PAUSED]  Mouse lifted (tracking paused).")
    #     elif key == QUIT_KEY:
    #         print("[QUIT]    Esc pressed.")
    #         stop_event.set()
    #         return False
    #     else:
    #         try:
    #             if key.char and key.char.lower() == CENTER_KEY_CHAR:
    #                 center_requested.set()
    #         except AttributeError:
    #             pass

    # listener = keyboard.Listener(on_press=on_press)
    # listener.start()

    try:
        ser = serial.Serial(PORT, BAUD_RATE, timeout=0.05)
        time.sleep(2)
        ser.reset_input_buffer()
        print(f"Connected to {PORT}.")
        print("Controls: [SPACE] Pause/Resume | [R] Center Cursor | [ESC / Ctrl+C] Quit")
    except serial.SerialException as e:
        print(f"Error opening serial port: {e}")
        # listener.stop()
        sys.exit(1)

    kf_x = KinematicKalman1D(q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS)
    kf_y = KinematicKalman1D(q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS)

    bias_gx = 0.0
    bias_gy = 0.0
    rem_x = 0.0
    rem_y = 0.0

    screen_center = get_screen_center()
    was_paused = False
    last_time = time.perf_counter()

    try:
        while not stop_event.is_set():
            if center_requested.is_set():
                center_requested.clear()
                rem_x = 0.0
                rem_y = 0.0
                # mouse.position = screen_center
                print(f"[CENTER]  Cursor moved to {screen_center}.")

            try:
                raw_line = ser.readline().decode("utf-8", errors="ignore").strip()
            except serial.SerialException:
                break

            if not raw_line or raw_line.startswith(
                    ("aX", "[", "Failed", "Re-init", "Accelerometer")
            ):
                continue

            parts = raw_line.split(",")

            # Now expecting 11 values from the combined Arduino script
            if len(parts) != 11:
                continue

            try:
                # Extract just the first 6 values for the IMU and ignore the rest
                ax, ay, az, gx, gy, gz = map(float, parts[:6])
            except ValueError:
                continue

            now = time.perf_counter()
            dt = now - last_time
            last_time = now

            accel_mag = math.sqrt(ax * ax + ay * ay + az * az)
            is_stationary = (
                    abs(accel_mag - 1.0) < GRAVITY_TOLERANCE
                    and abs(gx - bias_gx) < STATIONARY_GYRO_THRESH
                    and abs(gy - bias_gy) < STATIONARY_GYRO_THRESH
                    and abs(gz) < STATIONARY_GYRO_THRESH
            )
            if is_stationary:
                bias_gx = (1.0 - BIAS_ALPHA) * bias_gx + BIAS_ALPHA * gx
                bias_gy = (1.0 - BIAS_ALPHA) * bias_gy + BIAS_ALPHA * gy

            if paused_event.is_set():
                if not was_paused:
                    kf_x.reset()
                    kf_y.reset()
                    rem_x = 0.0
                    rem_y = 0.0
                    was_paused = True
                continue
            else:
                was_paused = False

            raw_rate_x = -(gx - bias_gx)
            raw_rate_y = -(gy - bias_gy)

            filt_rate_x = kf_x.update(raw_rate_x, dt)
            filt_rate_y = kf_y.update(raw_rate_y, dt)

            clean_rate_x = apply_soft_deadzone(filt_rate_x, DEADZONE)
            clean_rate_y = apply_soft_deadzone(filt_rate_y, DEADZONE)

            rem_x += clean_rate_x * SENSITIVITY
            rem_y += clean_rate_y * SENSITIVITY

            move_x = int(rem_x)
            move_y = int(rem_y)

            if move_x != 0 or move_y != 0:
                rem_x -= move_x
                rem_y -= move_y
                # mouse.move(-move_y, move_x)

    finally:
        print("\nShutting down cleanly...")
        # listener.stop()


if __name__ == "__main__":
    main()