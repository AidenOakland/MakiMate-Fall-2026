#!/usr/bin/env python3
import time
from gpiozero import OutputDevice

PINS = (17, 18, 27, 22)
STEP_INTERVAL = 0.0024

HALF_STEP_SEQ = (
    (1, 0, 0, 0),
    (1, 1, 0, 0),
    (0, 1, 0, 0),
    (0, 1, 1, 0),
    (0, 0, 1, 0),
    (0, 0, 1, 1),
    (0, 0, 0, 1),
    (1, 0, 0, 1),
)


def main():
    pins = [OutputDevice(p, active_high=True, initial_value=False) for p in PINS]
    next_tick = time.perf_counter()

    print(f"Running precision-paced loop on GPIO {PINS} (interval={STEP_INTERVAL}s). Press Ctrl+C to stop.")
    try:
        while True:
            for step in HALF_STEP_SEQ:
                for pin, val in zip(pins, step):
                    pin.value = val
                next_tick += STEP_INTERVAL
                now = time.perf_counter()
                if now - next_tick > 0.05:
                    next_tick = now
                while time.perf_counter() < next_tick:
                    pass
    except KeyboardInterrupt:
        print("\nStopping motor...")
    finally:
        for pin in pins:
            pin.off()
            pin.close()
        print("GPIO pins turned off and released.")


if __name__ == "__main__":
    main()
