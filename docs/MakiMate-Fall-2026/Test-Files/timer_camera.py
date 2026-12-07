## THIS WORKS THIS WORKS DO NOT DELETE
import os
import sys
import time
import numpy as np
import cv2

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "LLM_Capture"))
from Call_and_Respond_LLM import BT_MAC, BT_CHANNEL, BTSerial

cv2.namedWindow("MicroMate Live Timer Stream", cv2.WINDOW_NORMAL)
cv2.resizeWindow("MicroMate Live Timer Stream", 640, 480)
cv2.moveWindow("MicroMate Live Timer Stream", 100, 100)
cv2.waitKey(10)

last_frame_time = time.perf_counter()
buf = bytearray()

try:
    print(f"Connecting to Pico on {BT_MAC} (channel {BT_CHANNEL})...")
    with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=0.005) as ser:
        time.sleep(0.2)
        ser.reset_input_buffer()

        while True:
            chunk = ser.read(4096)
            if chunk:
                buf.extend(chunk)

            if len(buf) > 60000:
                last_hdr = buf.rfind(b"IMG_START:")
                buf = buf[last_hdr:] if last_hdr != -1 else bytearray()

            # Find the NEWEST *complete* frame in the buffer (no backlog, no starvation)
            search_pos = 0
            best_frame = None

            while True:
                hdr_idx = buf.find(b"IMG_START:", search_pos)
                if hdr_idx == -1:
                    break

                nl_idx = buf.find(b"\n", hdr_idx)
                if nl_idx == -1:
                    break

                header_str = buf[hdr_idx:nl_idx].decode("ascii", errors="ignore").strip()
                try:
                    parts = header_str.split(":")[1].split(",")
                    img_id = int(parts[0])
                    img_len = int(parts[1])
                except Exception:
                    search_pos = hdr_idx + 10
                    continue

                total_end = nl_idx + 1 + img_len
                if total_end <= len(buf):
                    best_frame = (hdr_idx, nl_idx, total_end, img_id, img_len)
                    search_pos = total_end
                else:
                    break

            if best_frame is None:
                cv2.waitKey(1)
                continue

            hdr_idx, nl_idx, total_end, img_id, img_len = best_frame
            img_data = bytes(buf[nl_idx + 1 : total_end])
            del buf[:total_end]

            soi_idx = img_data.find(b"\xff\xd8")
            eoi_idx = img_data.rfind(b"\xff\xd9")

            if soi_idx == -1 or eoi_idx == -1 or eoi_idx <= soi_idx:
                print(f"Packet #{img_id}: incomplete ({len(img_data)}/{img_len} B)")
                continue

            clean_jpeg = img_data[soi_idx : eoi_idx + 2]
            np_arr = np.frombuffer(clean_jpeg, dtype=np.uint8)
            frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

            if frame is not None:
                cv2.imshow("MicroMate Live Timer Stream", frame)
                cv2.waitKey(1)

                now = time.perf_counter()
                frame_ms = (now - last_frame_time) * 1000
                last_frame_time = now
                print(f"VALID Packet #{img_id} | {len(clean_jpeg)} B | {frame_ms:.0f} ms")

except KeyboardInterrupt:
    print("\nReceiver stopped.")
    cv2.destroyAllWindows()
except Exception as e:
    print(f"Bluetooth error: {e}")
    cv2.destroyAllWindows()
