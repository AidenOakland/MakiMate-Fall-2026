import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "LLM_Capture"))
from Call_and_Respond_LLM import BT_MAC, BT_CHANNEL, BTSerial

received_packets = set()

print(f"Opening connection to {BT_MAC} (channel {BT_CHANNEL})...")

try:
    with BTSerial(BT_MAC, channel=BT_CHANNEL, timeout=2.0) as ser:
        print("Connected! Listening for packets... (Press Ctrl+C to stop test)")

        while True:
            line = ser.readline().decode("utf-8", errors="ignore").strip()

            # If microwave completely kills the connection for 2+ seconds
            if not line:
                print("\nTimeout: Connection lost. Ending test.")
                break

            if line.startswith("PKT:"):
                try:
                    parts = line.replace("PKT:", "").split(",")
                    pkt_id = int(parts[0])

                    if pkt_id not in received_packets:
                        received_packets.add(pkt_id)
                        print(f"Received Packet #{pkt_id} | Total Captured: {len(received_packets)}")

                except (ValueError, IndexError):
                    print(f"Malformed packet received: {line}")

except KeyboardInterrupt:
    print("\nTest manually stopped by user.")
except Exception as e:
    print(f"\nError: {e}")

# --- FINAL EVALUATION ---
if len(received_packets) > 0:
    min_id = min(received_packets)
    max_id = max(received_packets)

    # Calculate how many we SHOULD have received in this window
    expected_count = (max_id - min_id) + 1
    total_received = len(received_packets)

    success_percentage = (total_received / expected_count) * 100
    packet_loss_percentage = 100 - success_percentage

    print("\n" + "=" * 35)
    print("       BLUETOOTH LATENCY TEST RESULTS")
    print("=" * 35)
    print(f"First Packet ID     : {min_id}")
    print(f"Last Packet ID      : {max_id}")
    print(f"Total Sent (Window) : {expected_count}")
    print(f"Total Received      : {total_received}")
    print(f"Success Rate        : {success_percentage:.2f}%")
    print(f"Packet Loss         : {packet_loss_percentage:.2f}%")
    print("=" * 35)
else:
    print("\nNo packets were received. Connection failed.")
