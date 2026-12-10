#!/bin/bash
# Replace this MAC address if you switch to a different Pico 2 W
MAC="88:A2:9E:5A:BF:19"

connect_rfcomm() {
    sudo rfcomm connect 0 "$MAC" 1 >/dev/null 2>&1 &
    for i in {1..16}; do
        if [ -e /dev/rfcomm0 ]; then
            sudo chmod 666 /dev/rfcomm0
            ls -l /dev/rfcomm0
            return 0
        fi
        sleep 0.5
    done
    sudo pkill -9 rfcomm 2>/dev/null
    sudo rfcomm release all 2>/dev/null
    return 1
}

echo "1. Resetting radio and clearing stale sockets..."
sudo iw wlan0 set power_save off
sudo pkill -9 rfcomm 2>/dev/null
sudo rfcomm release all 2>/dev/null
bluetoothctl disconnect "$MAC" 2>/dev/null
bluetoothctl remove "$MAC" 2>/dev/null
sleep 1

echo "2. Attempting fast direct connect to $MAC..."
if connect_rfcomm; then
    echo "Ready: /dev/rfcomm0 connected directly!"
    exit 0
fi

echo "3. Direct connect timed out. Running smart scan, pair, and trust..."
bluetoothctl --timeout 15 scan on >/dev/null 2>&1 &
SCAN_PID=$!

FOUND=0
for i in {1..15}; do
    if bluetoothctl devices | grep -q "$MAC"; then
        echo "   -> Found $MAC after ${i}s"
        FOUND=1
        break
    fi
    sleep 1
done

kill $SCAN_PID 2>/dev/null
bluetoothctl scan off >/dev/null 2>&1

if [ $FOUND -eq 0 ]; then
    echo "Error: Could not find $MAC. Check Pico power and try again."
    exit 1
fi

bluetoothctl pair "$MAC"
bluetoothctl trust "$MAC"

if connect_rfcomm; then
    echo "Ready: /dev/rfcomm0 paired and connected!"
    exit 0
else
    echo "Error: Paired, but RFCOMM channel 1 failed to bind."
    exit 1
fi
