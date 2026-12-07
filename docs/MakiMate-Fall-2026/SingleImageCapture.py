# CAPTURE ONE IMAGE TO SEND DATA TO AIDEN
# PRODUCES A JPEG IMAGE FILE IN THE CURRENT FOLDER
# ALSO PRODUCES A TEXT FILE WITH BASE64 STRING

import base64
import os
import sys
import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "LLM_Capture"))
from Call_and_Respond_LLM import BT_MAC, BT_CHANNEL, BTSerial

print(f"Connecting to Pico on {BT_MAC} (channel {BT_CHANNEL})...")
print("Waiting for a complete JPEG frame from Pico...")

buffer = b""
frame_data = None

with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=5.0) as pico_serial:
    while True:
        chunk = pico_serial.read(4096)
        if not chunk:
            print("Bluetooth connection timed out (no data received).")
            break

        buffer += chunk

        start_idx = buffer.find(b"\xff\xd8")
        if start_idx != -1:
            buffer = buffer[start_idx:]
            end_idx = buffer.find(b"\xff\xd9")
            if end_idx != -1:
                frame_data = buffer[: end_idx + 2]
                break
        else:
            if len(buffer) > 4096:
                buffer = buffer[-1:]

if frame_data:
    print(f"Captured a perfectly aligned JPEG frame of {len(frame_data)} bytes.")

    image_array = np.frombuffer(frame_data, dtype=np.uint8)
    frame = cv2.imdecode(image_array, cv2.IMREAD_COLOR)

    if frame is not None:
        cv2.imwrite("test_timer_frame.jpg", frame)
        print("1. Saved 'test_timer_frame.jpg'")

        success, enc_buffer = cv2.imencode(".jpg", frame)
        if success:
            base64_string = base64.b64encode(enc_buffer).decode("utf-8")
            with open("llm_base64_payload.txt", "w") as text_file:
                text_file.write(base64_string)

            print("2. Saved 'llm_base64_payload.txt'")
            print("\nSuccess! Send both of these files to your partner.")
    else:
        print("OpenCV could not decode the aligned frame.")
else:
    print("Never found a full JPEG frame.")
