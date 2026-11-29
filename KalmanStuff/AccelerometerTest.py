import serial
import sys
import time
import math
from pynput.mouse import Controller

mouse = Controller()

PORT = "/dev/cu.usbmodem2101"
BAUD_RATE = 115200

# --- 1. Acceleration & Velocity Tuning ---
ACCEL_SENSITIVITY = 180.0  # Scales acceleration impulse to cursor speed
ACCEL_DEADZONE = 0.04  # Noise floor to ignore resting jitter
FRICTION_DECAY = 0.82  # 0.0 to 0.95: lower = snappier stop, higher = longer glide
HPF_ALPHA = 0.95  # High-pass filter constant for canceling slow thermal/tilt drift

# --- 2. EMA Smoothing & Response Curve (New) ---
VELOCITY_EMA_WEIGHT = 0.35  # 0.0 to 1.0: Lower = silkier but laggy, Higher = snappier but jerky
CURVE_POWER = 1.35  # > 1.0 makes slow movements precise, but allows fast sweeping


def calibrate(ser, samples=100):
    print("Keep IMU flat and still for calibration...")
    sum_x, sum_y = 0.0, 0.0
    count = 0
    while count < samples:
        line = ser.readline().decode("utf-8", errors="ignore").strip()
        parts = line.split(",")
        if len(parts) >= 2:
            try:
                ax, ay = float(parts[0]), float(parts[1])
                sum_x += ax
                sum_y += ay
                count += 1
            except ValueError:
                continue
    return sum_x / samples, sum_y / samples


def apply_curve(velocity, power):
    """Applies a non-linear curve while preserving the direction (sign)"""
    if velocity == 0:
        return 0.0
    return math.copysign(abs(velocity) ** power, velocity)


def main():
    try:
        ser = serial.Serial(PORT, BAUD_RATE, timeout=1.0)
        time.sleep(2)
    except serial.SerialException as e:
        print(f"Error opening serial port: {e}")
        sys.exit(1)

    baseline_x, baseline_y = calibrate(ser)

    # Internal state tracking
    vx, vy = 0.0, 0.0
    ema_vx, ema_vy = 0.0, 0.0
    still_frames = 0

    print("Ready! Slide flat on desk. (Ctrl+C to quit)")

    while True:
        try:
            raw_line = ser.readline().decode("utf-8", errors="ignore").strip()
            parts = raw_line.split(",")
            if len(parts) < 2:
                continue

            # Assuming the first two values are ax, ay (ignoring gyro/az if present)
            ax, ay = float(parts[0]), float(parts[1])

            # 1. Remove Gravity / Drift (High-Pass / Slow Baseline)
            baseline_x = HPF_ALPHA * baseline_x + (1 - HPF_ALPHA) * ax
            baseline_y = HPF_ALPHA * baseline_y + (1 - HPF_ALPHA) * ay

            lin_ax = ax - baseline_x
            lin_ay = ay - baseline_y

            # 2. Gate Small Resting Noise
            if abs(lin_ax) < ACCEL_DEADZONE: lin_ax = 0.0
            if abs(lin_ay) < ACCEL_DEADZONE: lin_ay = 0.0

            # 3. Leaky Integration (convert bursts to velocity)
            # X-Axis
            if vx == 0.0 or (lin_ax * vx) > 0:
                vx = (vx * FRICTION_DECAY) + (lin_ax * ACCEL_SENSITIVITY)
            else:
                # Braking multiplier prevents overshoot when you suddenly pull back
                vx = vx * (FRICTION_DECAY * 0.75)

                # Y-Axis
            if vy == 0.0 or (lin_ay * vy) > 0:
                vy = (vy * FRICTION_DECAY) + (lin_ay * ACCEL_SENSITIVITY)
            else:
                vy = vy * (FRICTION_DECAY * 0.75)

            # 4. Snap to Zero (Prevents floaty creeping at the end of a movement)
            if lin_ax == 0.0 and lin_ay == 0.0:
                still_frames += 1
                if still_frames > 4:
                    vx, vy = 0.0, 0.0
                    ema_vx, ema_vy = 0.0, 0.0  # Clear EMA buffer too
            else:
                still_frames = 0

            # 5. EMA Smoothing on Velocity
            ema_vx = (VELOCITY_EMA_WEIGHT * vx) + ((1.0 - VELOCITY_EMA_WEIGHT) * ema_vx)
            ema_vy = (VELOCITY_EMA_WEIGHT * vy) + ((1.0 - VELOCITY_EMA_WEIGHT) * ema_vy)

            # 6. Apply Non-linear Response Curve
            curved_vx = apply_curve(ema_vx, CURVE_POWER)
            curved_vy = apply_curve(ema_vy, CURVE_POWER)

            # Invert signs/swap axes as needed to match your IMU's physical orientation
            move_x = int(curved_vy)
            move_y = int(curved_vx)

            if move_x != 0 or move_y != 0:
                mouse.move(move_x, move_y)

        except ValueError:
            continue
        except KeyboardInterrupt:
            print("\nStopped.")
            break

    ser.close()


if __name__ == "__main__":
    main()