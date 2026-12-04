import math
import signal
import sys
import threading
import time
from pynput import keyboard
from pynput.mouse import Controller
import serial

mouse = Controller()

# =============================================================================
# Configuration
# =============================================================================
PORT = "/dev/cu.usbmodem2101"  # Replace with your Arduino port
BAUD_RATE = 115200

# Sensitivity and Deadzone
SENSITIVITY = 0.15  # Multiplier for degrees/second -> pixels
DEADZONE = 1.5  # Minimum degrees/second to prevent drift

# Hotkeys (using character keys so they work globally without focus)
PAUSE_KEY = keyboard.Key.space  # Clutch: pause/unpause cursor movement
CENTER_KEY_CHAR = "r"  # Reset cursor to center of primary screen
QUIT_KEY = keyboard.Key.esc  # Alternative clean exit key

# Kalman Filter Tuning Parameters
Q_RATE = 0.05  # Process noise variance for angular velocity
Q_ACCEL = 40.0  # Process noise variance for angular acceleration
R_MEAS = 6.0  # Measurement noise variance (gyro sensor noise)

# Automatic Stationary Gyro Bias Calibration
STATIONARY_GYRO_THRESH = 2.5  # deg/s threshold to consider IMU stationary
GRAVITY_TOLERANCE = 0.15  # Allowed deviation from 1g for stationary check
BIAS_ALPHA = 0.01  # Adaptation rate for slow gyro bias drift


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

    def on_press(key):
        if stop_event.is_set():
            return False

        if key == PAUSE_KEY:
            if paused_event.is_set():
                paused_event.clear()
                print("[RESUMED] Mouse tracking active.")
            else:
                paused_event.set()
                print("[PAUSED]  Mouse lifted (tracking paused).")
        elif key == QUIT_KEY:
            print("[QUIT]    Esc pressed.")
            stop_event.set()
            return False
        else:
            try:
                if key.char and key.char.lower() == CENTER_KEY_CHAR:
                    center_requested.set()
            except AttributeError:
                pass

    listener = keyboard.Listener(on_press=on_press)
    listener.start()

    try:
        ser = serial.Serial(PORT, BAUD_RATE, timeout=0.05)
        time.sleep(2)
        ser.reset_input_buffer()
        print(f"Connected to {PORT}.")
        print("Controls: [SPACE] Pause/Resume | [R] Center Cursor | [ESC / Ctrl+C] Quit")
    except serial.SerialException as e:
        print(f"Error opening serial port: {e}")
        listener.stop()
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
                mouse.position = screen_center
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
                mouse.move(-move_y, move_x)

    finally:
        print("\nShutting down cleanly...")
        listener.stop()


if __name__ == "__main__":
    main()