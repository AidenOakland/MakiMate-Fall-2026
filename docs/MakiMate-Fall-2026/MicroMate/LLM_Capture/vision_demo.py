# COMMUNICATION BETWEEN LLM THROUGH TAILSCALE AND RASP. PI
# INCLUDES DOOR SENSOR CONTROL
# THEN RUNS AUTONOMOUSLY UNTIL TIMER REACHES 0 OR TIMER STOPS
# INCLUDES:
#      AI RESPONSE TIME
#      TIMER READING
#      TOTAL COOKING TIME
#      TARGET COOKING TIME
#      STATUS
#      RELAY

import base64
import io
import os
import re
import time
import requests
import serial
from PIL import Image, ImageEnhance, ImageOps
import cv2
import numpy as np

from Call_and_Respond_LLM import (
    SERIAL_PORT,
    BAUD_RATE,
    OUTPUT_DIR,
    BASE64_PATH,
    request_and_save_frame,
)

# --- Ollama / Tailscale Configuration ---
OLLAMA_URL = "http://100.124.123.50:11434/api/generate"
MODEL_NAME = "qwen3-vl:8b-instruct"
PROMPT = (
    "Look closely at the 7-segment digital microwave display in the image and transcribe the exact remaining countdown timer. "
    "Note: the upper dot of the colon (:) on this display is burned out, so the separator between minutes and seconds looks like a single bottom dot or period (e.g. '1.30' means '01:30'). "
    "Also, this microwave sometimes displays total seconds directly (such as '90', '.90', '86', or '.86' instead of '1:30' or '1:26'). "
    "ALWAYS convert the time into standard minutes and seconds in MM:SS format (for example, '90' or '.90' MUST be written as '01:30', and '86' or '.86' MUST be written as '01:26' — NEVER output raw seconds like '86' or '00:86'). "
    "Ignore background reflections, clock presets, and labels. "
    "Reply ONLY with the normalized timer in MM:SS format (or NONE if the display is blank or unreadable)."
)
OLLAMA_TIMEOUT = 60.0

# --- Target Cook Time & Cumulative Safety Thresholds ---
DEFAULT_TARGET_SECONDS = 47    # Placeholder until Camera Module 3 feeds box instructions
EXCESSIVE_WARN_PCT = 0.25      # +25% over target -> warn to open door immediately
RELAY_CUTOFF_PCT = 0.50        # +50% over target -> trigger relay: 1

# --- Wall-Clock Timeout & Display Safeguards ---
EMPTY_IDLE_TIMEOUT_SEC = 30.0  # Wait up to 30 real seconds for user to start typing after door close
MAX_BLANK_READS = 2            # Consecutive NONE/black reads after cooking -> power cut
MAX_STALLED_READS = 3          # Consecutive unchanged timer reads -> user pressed Stop/Pause


def format_mmss(total_seconds: int | float) -> str:
    secs = max(0, int(round(total_seconds)))
    return f"{secs // 60:02d}:{secs % 60:02d}"


def parse_mmss(raw_text: str) -> int | None:
    """Extracts M:SS, :SS (e.g. ':90'), or bare seconds (e.g. '19', '0') into total seconds."""
    cleaned = raw_text.strip().upper()
    if cleaned == "NONE" or not cleaned:
        return None

    # Bare digits (e.g. "0", "19", "90")
    if re.fullmatch(r"\d{1,3}", cleaned):
        return int(cleaned)

    # Leading colon with no minutes digit (e.g. ":90" -> 90s, ":19" -> 19s)
    leading_colon = re.fullmatch(r":(\d{1,2})", cleaned)
    if leading_colon:
        return int(leading_colon.group(1))

    # Standard M:SS or MM:SS (e.g. "1:30" -> 90s, "00:19" -> 19s)
    match = re.search(r"\b(\d{1,2}):(\d{2})\b", cleaned)
    if not match:
        return None
    minutes = int(match.group(1))
    seconds = int(match.group(2))
    return minutes * 60 + seconds


def get_target_seconds() -> int:
    """Returns required cook time in seconds. Hook Camera Module 3 value here later."""
    return DEFAULT_TARGET_SECONDS


def evaluate_cooking_status(
    total_cooked_sec: int,
    target_sec: int,
    current_read_sec: int | None,
    step_lapsed: int | None,
    idle_remaining_sec: float | None = None,
) -> tuple[str, int]:
    """
    Evaluates status purely from total_cooked_sec (0 vs > 0):
      - total_cooked_sec == 0: user is still entering time / hasn't pressed Start yet.
      - total_cooked_sec > 0: active or completed cooking session.
    """
    warn_limit = target_sec * (1.0 + EXCESSIVE_WARN_PCT)
    cutoff_limit = target_sec * (1.0 + RELAY_CUTOFF_PCT)

    # 1. Cumulative cook-time safety thresholds (highest priority)
    if total_cooked_sec >= cutoff_limit:
        return "excessive cook time. triggering relay", 1
    if total_cooked_sec >= warn_limit:
        return "excessive cook time. open door immediately.", 0
    if total_cooked_sec >= target_sec:
        return "cook complete. open door", 0

    # 2. Pre-start phase (total_cooked_sec == 0): tolerate slow keypad entry
    if total_cooked_sec == 0:
        if current_read_sec is None or current_read_sec == 0:
            rem_str = f" ({idle_remaining_sec:.0f}s left before idle timeout)" if idle_remaining_sec is not None else ""
            return f"waiting for time entry{rem_str}", 0
        return "entering time / waiting for start", 0

    # 3. Active cooking phase (0 < total_cooked_sec < target_sec)
    if current_read_sec is None:
        return "display blank / power cut", 0
    if current_read_sec == 0:
        return "Insufficient cook time", 0
    if step_lapsed is None or step_lapsed > 0:
        return "cooking", 0

    return "Insufficient cook time", 0


def preprocess_image_for_llm(base64_image: str) -> str:
    """Rotates 180° and enhances contrast/sharpness so 7-segment display digits read clearly."""
    raw_bytes = base64.b64decode(base64_image)
    img = Image.open(io.BytesIO(raw_bytes)).rotate(180)

    gray = ImageOps.grayscale(img)
    contrasted = ImageOps.autocontrast(gray, cutoff=2)
    sharpened = ImageEnhance.Sharpness(contrasted).enhance(1.5)

    debug_path = os.path.join(OUTPUT_DIR, "latest_flipped.jpg")
    sharpened.save(debug_path, format="JPEG", quality=90)

    buf = io.BytesIO()
    sharpened.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def query_vision_llm(base64_image: str, prompt: str = PROMPT) -> tuple[str | None, float]:
    """Preprocess image, send Base64 JPEG to Ollama over Tailscale, and return (raw_reply, elapsed_sec)."""
    processed_b64 = preprocess_image_for_llm(base64_image)

    payload = {
        "model": MODEL_NAME,
        "prompt": prompt,
        "images": [processed_b64],
        #"think": False,
        "stream": False,
        "keep_alive": "30m",
        "options": {
            "num_predict": 64,
            "num_ctx": 2048,
            "temperature": 0.0,
        },
    }

    llm_start = time.perf_counter()

    try:
        response = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT)
    except requests.RequestException as e:
        print(f"[LLM ERROR] Could not reach Ollama at {OLLAMA_URL}: {e}")
        return None, time.perf_counter() - llm_start

    llm_elapsed = time.perf_counter() - llm_start

    if response.status_code == 200:
        data = response.json()
        reply = data.get("response", "").strip()
        return reply, llm_elapsed
    else:
        print(f"[LLM ERROR] Status {response.status_code}: {response.text}")
        return None, llm_elapsed


def run_autonomous_cook_cycle(ser: serial.Serial) -> None:
    """
    Starts polling immediately upon door close (1).
    Uses wall-clock elapsed time between frames to reject 7-segment glare jumps
    and single-frame 00:00 washouts so only physically valid countdown steps
    are added to total_cooked_sec.
    """
    prev_read_sec: int | None = None
    prev_read_ts: float | None = None
    total_cooked_sec: int = 0
    consecutive_blank_reads: int = 0
    consecutive_stalled_reads: int = 0
    consecutive_zero_reads: int = 0
    outlier_streak: int = 0
    empty_idle_start_ts: float | None = time.perf_counter()

    print("\n--- Door Closed (1): Monitoring Display (Ctrl+C to abort) ---\n")

    while True:
        # 1. Capture fresh frame over Bluetooth
        try:
            b64_image = request_and_save_frame(ser)
        except TimeoutError as e:
            print(f"[CAM WARN] {e} — retrying...")
            continue
        except serial.SerialException as e:
            print(f"[CAM ERROR] Serial connection lost: {e}")
            raise

        if not b64_image:
            print("[WARN] Capture failed — retrying...\n")
            continue

        # 2. Query LLM for timer digits
        reply, response_time = query_vision_llm(b64_image)
        if reply is None:
            continue

        now_ts = time.perf_counter()
        current_read_sec = parse_mmss(reply)
        target_sec = get_target_seconds()
        step_lapsed: int | None = None
        idle_remaining_sec: float | None = None
        confirmed_zero_finish = False

        # 3. Track display state, wall-clock idle timer, and physically valid countdown drops
        if current_read_sec is None:
            consecutive_blank_reads += 1
            consecutive_zero_reads = 0
            if total_cooked_sec == 0:
                if empty_idle_start_ts is None:
                    empty_idle_start_ts = now_ts
                idle_elapsed = now_ts - empty_idle_start_ts
                idle_remaining_sec = max(0.0, EMPTY_IDLE_TIMEOUT_SEC - idle_elapsed)
        else:
            consecutive_blank_reads = 0

            if total_cooked_sec == 0:
                if current_read_sec == 0:
                    if empty_idle_start_ts is None:
                        empty_idle_start_ts = now_ts
                    idle_elapsed = now_ts - empty_idle_start_ts
                    idle_remaining_sec = max(0.0, EMPTY_IDLE_TIMEOUT_SEC - idle_elapsed)
                else:
                    empty_idle_start_ts = None

            if current_read_sec == 0 and total_cooked_sec == 0:
                pass
            elif prev_read_sec is None or prev_read_ts is None:
                if current_read_sec > 0:
                    prev_read_sec = current_read_sec
                    prev_read_ts = now_ts
            else:
                wall_dt = max(0.5, now_ts - prev_read_ts)
                max_plausible_drop = wall_dt + 2.5
                raw_drop = prev_read_sec - current_read_sec

                if current_read_sec == 0:
                    consecutive_zero_reads += 1
                    if prev_read_sec <= (wall_dt + 3.0) or consecutive_zero_reads >= 4:
                        step_lapsed = min(prev_read_sec, int(round(wall_dt)))
                        total_cooked_sec += max(0, step_lapsed)
                        prev_read_sec = 0
                        prev_read_ts = now_ts
                        confirmed_zero_finish = True
                    else:
                        print(
                            f"[GLARE FILTER] Ignored sudden 00:00 jump from {format_mmss(prev_read_sec)} "
                            f"(strike {consecutive_zero_reads}/4)."
                        )
                elif 0 < raw_drop <= max_plausible_drop:
                    consecutive_zero_reads = 0
                    outlier_streak = 0
                    step_lapsed = raw_drop
                    total_cooked_sec += step_lapsed
                    consecutive_stalled_reads = 0
                    prev_read_sec = current_read_sec
                    prev_read_ts = now_ts
                elif raw_drop == 0:
                    consecutive_zero_reads = 0
                    outlier_streak = 0
                    step_lapsed = 0
                    if total_cooked_sec > 0:
                        consecutive_stalled_reads += 1
                    prev_read_ts = now_ts
                else:
                    consecutive_zero_reads = 0
                    outlier_streak += 1
                    print(
                        f"[GLARE FILTER] Ignored implausible jump {format_mmss(prev_read_sec)} -> "
                        f"{format_mmss(current_read_sec)} in {wall_dt:.1f}s (strike {outlier_streak}/3)."
                    )
                    if outlier_streak >= 3:
                        prev_read_sec = current_read_sec
                        prev_read_ts = now_ts
                        outlier_streak = 0

        status_msg, relay_state = evaluate_cooking_status(
            total_cooked_sec=total_cooked_sec,
            target_sec=target_sec,
            current_read_sec=0 if confirmed_zero_finish else prev_read_sec,
            step_lapsed=step_lapsed,
            idle_remaining_sec=idle_remaining_sec,
        )

        # 4. Print cycle telemetry
        print(f"[RESPONSE TIME]       {response_time:.2f}s")
        print(f"[TIMER READING]       {reply}")
        print(f"[TOTAL COOKING TIME]  {format_mmss(total_cooked_sec)} ({total_cooked_sec}s)")
        print(f"[TARGET COOKING TIME] {format_mmss(target_sec)} ({target_sec}s)")
        print(f"[STATUS]              {status_msg}")
        print(f"[RELAY]               relay: {relay_state}\n")

        # 5. Stop conditions
        if total_cooked_sec == 0:
            if empty_idle_start_ts is not None:
                idle_elapsed = now_ts - empty_idle_start_ts
                if idle_elapsed >= EMPTY_IDLE_TIMEOUT_SEC:
                    print(
                        f"[AUTO-STOP] No time entered within {EMPTY_IDLE_TIMEOUT_SEC:.0f}s of door close. "
                        "Returning to idle.\n"
                    )
                    break
        else:
            if consecutive_blank_reads >= MAX_BLANK_READS:
                print("[AUTO-STOP] Timer display went black (power cut). Ending cycle.\n")
                break

            if confirmed_zero_finish:
                print("[AUTO-STOP] Timer reached 0. Ending cycle.\n")
                break

            if consecutive_stalled_reads >= MAX_STALLED_READS:
                print(f"[AUTO-STOP] Timer unchanged for {MAX_STALLED_READS} consecutive reads. Ending cycle.\n")
                break


def main() -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print(f"Connecting to Pico camera on {SERIAL_PORT}...")

    door_state: str = "0"  # Start assuming door is open (0) so entering 1 triggers a cycle

    with serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=2.0) as ser:
        ser.dtr = True
        ser.rts = True
        time.sleep(2.0)  # Let Bluetooth RFCOMM link settle
        ser.reset_input_buffer()
        ser.reset_output_buffer()

        print("Camera + Vision LLM pipeline ready!")
        print("Simulate Door Sensor: enter '0' (Open), '1' (Closed -> starts cycle), or 'q' to quit.\n")

        while True:
            val = input("Door Sensor: ").strip().lower()
            if val == "q":
                print("Exiting vision demo.")
                break
            if val not in ("0", "1"):
                print("Please enter 1 (Closed), 0 (Open), or q (Quit).")
                continue

            if val == "0":
                door_state = "0"
                print("[DOOR] Door Open (0) — waiting for door to close (1)...\n")
            elif val == "1":
                if door_state == "1":
                    print("[DOOR] Door is already Closed (1). Enter 0 to open first, or starting anyway...")
                door_state = "1"
                run_autonomous_cook_cycle(ser)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped vision demo.")