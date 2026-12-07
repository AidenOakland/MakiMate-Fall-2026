# THIS ONE IS WORKING AS OF 11/20/2026
# WHEN IN DOUBT GO BACK HERE
# EXTENSIVELY TESTED
# RUN TO RECORD AN IMAGE SAVED FOR THE LLM
import base64
import os
import select
import socket
import time

# --- Configuration ---
BT_MAC = "88:A2:9E:5A:BF:19"
BT_CHANNEL = 1
TIMEOUT = 2.0

OUTPUT_DIR = "/home/makimate/MakiMate-Fall-2026/MicroMate/LLM_Capture"
IMAGE_PATH = os.path.join(OUTPUT_DIR, "timer_capture.jpg")
BASE64_PATH = os.path.join(OUTPUT_DIR, "llm_base64.txt")


class BTSerial:
    def __init__(self, mac=BT_MAC, channel=BT_CHANNEL, timeout=TIMEOUT):
        self.mac = mac
        self.channel = channel
        self.timeout = timeout
        self.sock = None
        self.connect()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def connect(self):
        self.close()
        while True:
            try:
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                s.settimeout(self.timeout)
                s.connect((self.mac, self.channel))
                self.sock = s
                print(f"Connected to {self.mac} on channel {self.channel}")
                return
            except OSError as e:
                print(f"BT connect failed ({e}), retrying in 1s...")
                time.sleep(1.0)

    @property
    def in_waiting(self) -> int:
        if not self.sock:
            return 0
        try:
            readable, _, _ = select.select([self.sock], [], [], 0)
            return 1 if readable else 0
        except OSError:
            return 0

    def write(self, data):
        try:
            self.sock.sendall(data)
        except OSError as e:
            print(f"Write error ({e}). Reconnecting...")
            self.connect()
            self.sock.sendall(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        if not self.sock:
            return
        try:
            self.sock.setblocking(False)
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
        except (BlockingIOError, OSError):
            pass
        finally:
            if self.sock:
                self.sock.settimeout(self.timeout)

    def reset_output_buffer(self):
        pass

    def readline(self):
        buf = bytearray()
        while True:
            try:
                ch = self.sock.recv(1)
                if not ch:
                    print("Connection closed by Pico. Reconnecting...")
                    self.connect()
                    return b""
                buf.extend(ch)
                if ch == b"\n":
                    return bytes(buf)
            except socket.timeout:
                return bytes(buf)
            except OSError as e:
                print(f"Read error ({e}). Reconnecting...")
                self.connect()
                return b""

    def read(self, size):
        try:
            data = self.sock.recv(size)
            if not data:
                print("Connection closed by Pico. Reconnecting...")
                self.connect()
                return b""
            return data
        except socket.timeout:
            return b""
        except OSError as e:
            print(f"Read error ({e}). Reconnecting...")
            self.connect()
            return b""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def atomic_write_bytes(target_path: str, data: bytes) -> None:
    """Write to a temp file first, then atomically replace target so readers never see partial files."""
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def atomic_write_text(target_path: str, text: str) -> None:
    """Atomically overwrite a UTF-8 text file."""
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)


def read_exact(ser: BTSerial, num_bytes: int) -> bytes:
    """Read an exact number of bytes from Bluetooth socket, raising TimeoutError if incomplete."""
    buf = bytearray()
    while len(buf) < num_bytes:
        chunk = ser.read(num_bytes - len(buf))
        if not chunk:
            raise TimeoutError(f"Timed out reading payload ({len(buf)}/{num_bytes} bytes)")
        buf.extend(chunk)
    return bytes(buf)


def request_and_save_frame(ser: BTSerial) -> str | None:
    """Send 'R' trigger, parse 'IMG_START:<id>,<length>\\n', save JPEG + Base64, and return Base64 string."""
    req_start = time.perf_counter()

    # 1. Clear stale input buffer and send 'R' trigger
    ser.reset_input_buffer()
    ser.write(b"R")
    ser.flush()

    # 2. Read ASCII header line: IMG_START:<img_id>,<length>
    deadline = time.time() + 5.0
    img_id = None
    length = None

    while time.time() < deadline:
        raw_line = ser.readline()
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", errors="ignore").strip()
        if line.startswith("ERR_"):
            print(f"[CAM ERROR] Pico reported camera error: {line}")
            return None
        if line.startswith("IMG_START:"):
            try:
                parts = line.split("IMG_START:")[1].split(",")
                img_id = int(parts[0])
                length = int(parts[1])
                break
            except (IndexError, ValueError):
                print(f"[WARN] Malformed header received: {line!r}")
                return None
    else:
        print("[WARN] Timed out waiting for 'IMG_START:' header. Reconnecting...")
        ser.connect()
        return None

    if length <= 0 or length > 500_000:
        print(f"[WARN] Packet #{img_id} | Invalid frame length: {length} bytes. Skipping.")
        return None

    # 3. Read exact payload and isolate clean JPEG between SOI (0xFFD8) and EOI (0xFFD9)
    raw_payload = read_exact(ser, length)

    soi = raw_payload.find(b"\xff\xd8")
    eoi = raw_payload.rfind(b"\xff\xd9")

    if soi == -1 or eoi == -1 or eoi <= soi:
        print(
            f"[WARN] Packet #{img_id} | Missing JPEG markers "
            f"(first 4B: {raw_payload[:4].hex()}, last 4B: {raw_payload[-4:].hex()}). Skipping."
        )
        return None

    jpeg_bytes = raw_payload[soi : eoi + 2]

    # 4. Encode to clean single-line Base64 string and atomically overwrite both files
    b64_string = base64.b64encode(jpeg_bytes).decode("ascii")
    atomic_write_bytes(IMAGE_PATH, jpeg_bytes)
    atomic_write_text(BASE64_PATH, b64_string)

    latency_ms = (time.perf_counter() - req_start) * 1000.0
    print(f"VALID Packet #{img_id} | Successful Image Capture | Capture Time: {latency_ms:.1f} ms")

    return b64_string


def main() -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print(f"Connecting to {BT_MAC} (channel {BT_CHANNEL})...")

    with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=TIMEOUT) as ser:
        ser.reset_input_buffer()
        ser.reset_output_buffer()

        print(f"Ready! Saving into {OUTPUT_DIR}")
        print("Type 'r' + Enter to capture a frame (or 'q' + Enter to quit).\n")

        while True:
            cmd = input("[Trigger] Press 'r' + Enter to snap (or 'q' to quit): ").strip().lower()
            if cmd == "q":
                print("Exiting capture.")
                break
            if cmd != "r":
                print("Ignored — type 'r' and press Enter to trigger a capture.")
                continue

            try:
                request_and_save_frame(ser)
            except TimeoutError as e:
                print(f"[WARN] {e}")
            except OSError as e:
                print(f"[ERROR] Bluetooth connection lost: {e}")
                ser.connect()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped capture.")
