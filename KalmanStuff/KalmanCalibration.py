import json
import math
import os
import sys
import time
from pynput.mouse import Controller
import serial

mouse = Controller()

# =============================================================================
# Configuration
# =============================================================================
PORT = "/dev/cu.usbmodem2101"  # Replace with your Arduino port
BAUD_RATE = 115200
CALIBRATION_FILE = "imu_calibration.json"

# Sensitivity and Deadzone
SENSITIVITY = 0.35  # Multiplier for degrees/second -> pixels
DEADZONE = 1.5  # Minimum degrees/second to prevent drift
INVERT_X = False  # Set True to flip Left/Right cursor direction
INVERT_Y = False  # Set True to flip Forward/Back (Up/Down) cursor direction

# Kalman Filter Tuning Parameters
# - Increase R_MEAS (e.g., 8.0 - 20.0) for heavier smoothing / less jitter
# - Increase Q_ACCEL (e.g., 50.0 - 150.0) for snappier response to fast flicks
Q_RATE = 0.05  # Process noise variance for angular velocity
Q_ACCEL = 40.0  # Process noise variance for angular acceleration
R_MEAS = 6.0  # Measurement noise variance (gyro sensor noise)

# Automatic Stationary Gyro Bias Calibration
STATIONARY_GYRO_THRESH = 2.5  # deg/s threshold to consider IMU stationary
GRAVITY_TOLERANCE = 0.15  # Allowed deviation from 1g for stationary check
BIAS_ALPHA = 0.01  # Adaptation rate for slow gyro bias drift

# Gesture Calibration Thresholds
CAL_STILL_THRESH = 8.0  # deg/s threshold to confirm hand is at rest
CAL_STILL_TIME = 0.30  # seconds of stillness required before a stroke
CAL_START_THRESH = 20.0  # deg/s threshold to trigger stroke capture
CAL_STROKE_DURATION = 0.45  # max seconds to integrate the primary stroke


# =============================================================================
# 3D Vector Helpers
# =============================================================================
def vec_norm(v):
  return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def vec_normalize(v):
  n = vec_norm(v)
  if n < 1e-9:
    return (0.0, 0.0, 0.0)
  return (v[0] / n, v[1] / n, v[2] / n)


def vec_dot(a, b):
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def vec_add(a, b):
  return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def vec_sub(a, b):
  return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def symmetric_orthogonalize(ux, uy):
  """Applies 2D symmetric (Lowdin) orthogonalization to two unit vectors in R^3.

  Produces the closest strictly orthogonal unit vectors (ex, ey) so that rolling
  left/right and forward/back don't bleed into each other.
  """
  ux = vec_normalize(ux)
  uy = vec_normalize(uy)

  s_plus = vec_normalize(vec_add(ux, uy))
  s_minus = vec_normalize(vec_sub(ux, uy))

  # Fallback if axes were nearly collinear
  if vec_norm(s_plus) < 1e-6 or vec_norm(s_minus) < 1e-6:
    return ux, uy

  ex = vec_normalize(vec_add(s_plus, s_minus))
  ey = vec_normalize(vec_sub(s_plus, s_minus))
  return ex, ey


# =============================================================================
# 2-State Kinematic Kalman Filter
# =============================================================================
class KinematicKalman1D:
  """2-state constant-acceleration Kalman Filter for 1D angular velocity.

  State vector: x = [rate (deg/s), angular_accel (deg/s^2)]^T
  """

  def __init__(self, q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS):
    self.q_rate = q_rate
    self.q_accel = q_accel
    self.r_meas = r_meas

    self.rate = 0.0
    self.accel = 0.0

    self.p00 = 1.0
    self.p01 = 0.0
    self.p10 = 0.0
    self.p11 = 1.0

  def update(self, measured_rate: float, dt: float) -> float:
    if dt <= 0.0 or dt > 0.1:
      dt = 0.01

    # Predict Step
    self.rate += dt * self.accel

    p00_pred = (
        self.p00 + dt * (self.p10 + self.p01) + (dt * dt) * self.p11 + self.q_rate
    )
    p01_pred = self.p01 + dt * self.p11
    p10_pred = self.p10 + dt * self.p11
    p11_pred = self.p11 + self.q_accel

    # Update Step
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


# =============================================================================
# Serial Reader & Glove Orientation Calibration
# =============================================================================
def read_imu_sample(ser):
  """Reads and parses a single valid (ax, ay, az, gx, gy, gz) tuple from serial."""
  while True:
    raw_line = ser.readline().decode("utf-8", errors="ignore").strip()
    if not raw_line or raw_line.startswith(
        ("aX", "[", "Failed", "Re-init", "Accelerometer")
    ):
      continue
    parts = raw_line.split(",")
    if len(parts) != 6:
      continue
    try:
      return tuple(map(float, parts))
    except ValueError:
      continue


def calibrate_resting_bias(ser, duration=1.5):
  """Measures baseline 3-axis gyro bias while the hand is held still."""
  print(f"\n[Step 0/4] Hold your gloved hand still in a comfortable neutral pose ({duration:.1f}s)...")
  ser.reset_input_buffer()
  start = time.perf_counter()
  sum_gx, sum_gy, sum_gz = 0.0, 0.0, 0.0
  count = 0

  while (time.perf_counter() - start) < duration:
    _, _, _, gx, gy, gz = read_imu_sample(ser)
    sum_gx += gx
    sum_gy += gy
    sum_gz += gz
    count += 1

  if count == 0:
    return [0.0, 0.0, 0.0]
  bias = [sum_gx / count, sum_gy / count, sum_gz / count]
  print(f"  -> Resting gyro bias: ({bias[0]:+.2f}, {bias[1]:+.2f}, {bias[2]:+.2f}) deg/s")
  return bias


def capture_gesture_axis(ser, bias, step_label, prompt_action):
  """Captures the 3D rotation axis of a single directional hand gesture.

  1. Waits briefly for the hand to be still at neutral (so returning from the
     previous gesture is ignored).
  2. Triggers as soon as rotation exceeds CAL_START_THRESH.
  3. Integrates only the initial forward stroke (before the hand returns to center).
  """
  print(f"\n[{step_label}] Return hand to neutral and hold still...")
  ser.reset_input_buffer()

  # 1. Wait for brief stillness at neutral
  still_start = None
  while True:
    _, _, _, gx, gy, gz = read_imu_sample(ser)
    w = (gx - bias[0], gy - bias[1], gz - bias[2])
    if vec_norm(w) < CAL_STILL_THRESH:
      if still_start is None:
        still_start = time.perf_counter()
      elif (time.perf_counter() - still_start) >= CAL_STILL_TIME:
        break
    else:
      still_start = None

  print(f"  -> Ready! Now smoothly **{prompt_action}** (and hold briefly)...")

  # 2. Wait for the gesture burst to begin
  while True:
    _, _, _, gx, gy, gz = read_imu_sample(ser)
    w0 = (gx - bias[0], gy - bias[1], gz - bias[2])
    if vec_norm(w0) >= CAL_START_THRESH:
      break

  # 3. Integrate the active stroke in that direction
  stroke_start = time.perf_counter()
  accum = [w0[0] * vec_norm(w0), w0[1] * vec_norm(w0), w0[2] * vec_norm(w0)]
  ref_dir = vec_normalize(w0)

  while (time.perf_counter() - stroke_start) < CAL_STROKE_DURATION:
    _, _, _, gx, gy, gz = read_imu_sample(ser)
    w = (gx - bias[0], gy - bias[1], gz - bias[2])
    mag = vec_norm(w)

    # Stop if the stroke has finished or started reversing back to neutral
    if mag < (CAL_START_THRESH * 0.4) or vec_dot(w, ref_dir) <= 0.0:
      break

    # Weight by magnitude so the peak intentional rotation dominates
    accum[0] += w[0] * mag
    accum[1] += w[1] * mag
    accum[2] += w[2] * mag

  axis = vec_normalize(accum)
  print(f"  -> Captured axis: ({axis[0]:+.3f}, {axis[1]:+.3f}, {axis[2]:+.3f})")
  return axis


def run_calibration(ser):
  """Runs the full 4-direction glove calibration and returns (bias, axis_x, axis_y)."""
  print("\n============================================================")
  print("           GLOVE IMU ORIENTATION CALIBRATION")
  print("============================================================")
  print("For each step, pause at neutral first, then tilt your hand")
  print("in the requested direction and pause briefly at the end.")

  bias = calibrate_resting_bias(ser)

  v_left = capture_gesture_axis(ser, bias, "Step 1/4", "ROLL LEFT (cursor left)")
  v_right = capture_gesture_axis(ser, bias, "Step 2/4", "ROLL RIGHT (cursor right)")
  v_forward = capture_gesture_axis(ser, bias, "Step 3/4", "ROLL FORWARD (cursor up)")
  v_back = capture_gesture_axis(ser, bias, "Step 4/4", "ROLL BACK (cursor down)")

  # Combine opposite strokes to form primary screen +X (Right) and +Y (Down) axes
  raw_axis_x = vec_normalize(vec_sub(v_right, v_left))
  raw_axis_y = vec_normalize(vec_sub(v_back, v_forward))

  # Orthogonalize so roll and pitch don't cross-couple into diagonal drift
  axis_x, axis_y = symmetric_orthogonalize(raw_axis_x, raw_axis_y)

  cal_data = {
      "bias": list(bias),
      "axis_x": list(axis_x),
      "axis_y": list(axis_y),
  }
  try:
    with open(CALIBRATION_FILE, "w", encoding="utf-8") as f:
      json.dump(cal_data, f, indent=2)
    print(f"\nSaved calibration profile to '{CALIBRATION_FILE}'.")
  except OSError as e:
    print(f"\nWarning: Could not save calibration file: {e}")

  print(f"  Screen +X (Right) 3D Gyro Basis: ({axis_x[0]:+.3f}, {axis_x[1]:+.3f}, {axis_x[2]:+.3f})")
  print(f"  Screen +Y (Down)  3D Gyro Basis: ({axis_y[0]:+.3f}, {axis_y[1]:+.3f}, {axis_y[2]:+.3f})")
  print("============================================================\n")
  return bias, axis_x, axis_y


def load_or_run_calibration(ser):
  """Loads an existing calibration if requested, or runs a fresh calibration."""
  if os.path.exists(CALIBRATION_FILE):
    choice = (
        input(
            f"Found saved calibration '{CALIBRATION_FILE}'. "
            "Press [Enter] to use it, or type 'c' to recalibrate: "
        )
        .strip()
        .lower()
    )
    if choice != "c":
      try:
        with open(CALIBRATION_FILE, "r", encoding="utf-8") as f:
          data = json.load(f)
        bias = list(map(float, data["bias"]))
        axis_x = tuple(map(float, data["axis_x"]))
        axis_y = tuple(map(float, data["axis_y"]))
        print("Loaded saved glove calibration. Hold hand still for 1s to zero gyro bias...")
        bias = calibrate_resting_bias(ser, duration=1.0)
        return bias, axis_x, axis_y
      except (OSError, KeyError, ValueError) as e:
        print(f"Could not read saved calibration ({e}), running calibration...")

  return run_calibration(ser)


# =============================================================================
# Main Control Loop
# =============================================================================
def main():
  try:
    ser = serial.Serial(PORT, BAUD_RATE, timeout=1.0)
    time.sleep(2)  # Wait for serial reset
    ser.reset_input_buffer()
    print(f"Connected to {PORT}.")
  except serial.SerialException as e:
    print(f"Error opening serial port: {e}")
    sys.exit(1)

  try:
    bias, axis_x, axis_y = load_or_run_calibration(ser)
  except KeyboardInterrupt:
    print("\nCalibration cancelled.")
    ser.close()
    sys.exit(0)

  print("Mouse control active! Press Ctrl+C in terminal to stop.")

  kf_x = KinematicKalman1D(q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS)
  kf_y = KinematicKalman1D(q_rate=Q_RATE, q_accel=Q_ACCEL, r_meas=R_MEAS)

  rem_x = 0.0
  rem_y = 0.0

  sign_x = -1.0 if INVERT_X else 1.0
  sign_y = -1.0 if INVERT_Y else 1.0

  ser.reset_input_buffer()
  last_time = time.perf_counter()

  while True:
    try:
      ax, ay, az, gx, gy, gz = read_imu_sample(ser)

      now = time.perf_counter()
      dt = now - last_time
      last_time = now

      # Bias-corrected 3D angular velocity vector
      wx = gx - bias[0]
      wy = gy - bias[1]
      wz = gz - bias[2]

      # Continuously refine 3D gyro bias when the glove is held stationary
      accel_mag = math.sqrt(ax * ax + ay * ay + az * az)
      if (
          abs(accel_mag - 1.0) < GRAVITY_TOLERANCE
          and abs(wx) < STATIONARY_GYRO_THRESH
          and abs(wy) < STATIONARY_GYRO_THRESH
          and abs(wz) < STATIONARY_GYRO_THRESH
      ):
        bias[0] = (1.0 - BIAS_ALPHA) * bias[0] + BIAS_ALPHA * gx
        bias[1] = (1.0 - BIAS_ALPHA) * bias[1] + BIAS_ALPHA * gy
        bias[2] = (1.0 - BIAS_ALPHA) * bias[2] + BIAS_ALPHA * gz

      # Project 3D gyro vector onto the calibrated glove basis vectors
      omega = (wx, wy, wz)
      raw_rate_x = sign_x * vec_dot(omega, axis_x)
      raw_rate_y = sign_y * vec_dot(omega, axis_y)

      # 1. Kalman Filter smoothing on projected screen rates
      filt_rate_x = kf_x.update(raw_rate_x, dt)
      filt_rate_y = kf_y.update(raw_rate_y, dt)

      # 2. Soft deadzone
      clean_rate_x = apply_soft_deadzone(filt_rate_x, DEADZONE)
      clean_rate_y = apply_soft_deadzone(filt_rate_y, DEADZONE)

      # 3. Sub-pixel accumulation
      rem_x += clean_rate_x * SENSITIVITY
      rem_y += clean_rate_y * SENSITIVITY

      move_x = int(rem_x)
      move_y = int(rem_y)

      if move_x != 0 or move_y != 0:
        rem_x -= move_x
        rem_y -= move_y
        mouse.move(move_x, move_y)

    except KeyboardInterrupt:
      print("\nStopped by user.")
      break

  ser.close()


if __name__ == "__main__":
  main()