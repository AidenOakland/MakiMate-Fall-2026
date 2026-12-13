/*
This script waits for a Bluetooth call signal from the Raspberry Pi (start).
Upon receipt, it triggers the Arducam Mega 5MP via SPI to capture a frame.
It checks the image data for errors, then sends it via BT as a respond signal.
It also monitors the analog door sensor (sending DOOR_STATE on change),
controls the relay via '1' or '0' commands, and keeps the fan MOSFET enabled.

Autofocus on
Resolution 320x240

Wiring for Arducam:
SCK: GP2/SPI SCK (pin 4)
TX/MOSI: GP3/SPI TX (pin 5)
RX/MISO: GP4/SPI RX (pin 6)
CS: GP5/SPI CS (pin 7)
VCC: VBUS (pin 40)
GND: GND (pin 3, 8, 38, etc.)

Wiring for analog circuit:
Door sensor: GP27/A1 (pin 32)
Relay: GP14 (pin 19)
Fan MOSFET: GP15 (pin 20)
GND: GND (pin 33)
VDD: 3V3 OUT (pin 36)
*/


#include <SPI.h>

#define USE_BLUETOOTH 1 // 0 for USB connection, 1 for BT

#if USE_BLUETOOTH
  #include <SerialBT.h>
  #define STREAM_PORT SerialBT
#else
  #define STREAM_PORT Serial
#endif

// Arducam Mega 5MP pinout
const int CS_PIN = 5; // GP5 (Pin 7 - Orange Wire)

// Analog circuit pinout
const int analogInputPin   = 27; // GP27 / A1 (Physical Pin 32)
const int voltageThreshold = 100;
const int relayPin         = 14; // GP14 (Physical Pin 19) - adjacent to GP15
const int fanMosfetPin     = 15; // GP15 (Physical Pin 20) - adjacent to GP14

// Analog state variables
int relayState = LOW; // relay = 0
int lastDoor   = -1;  // last_door = None (-1 forces initial door state report)

#define ARDUCAM_REG_FIFO_CTRL     0x04
#define ARDUCAM_REG_SENSOR_RESET  0x07
#define ARDUCAM_REG_FORMAT        0x20
#define ARDUCAM_REG_RESOLUTION    0x21
#define ARDUCAM_REG_QUALITY       0x2A
#define ARDUCAM_REG_SENSOR_STATE  0x44
#define ARDUCAM_REG_FIFO_SIZE_1   0x45
#define ARDUCAM_REG_FIFO_SIZE_2   0x46
#define ARDUCAM_REG_FIFO_SIZE_3   0x47
#define ARDUCAM_REG_BURST_READ    0x3C
#define ARDUCAM_REG_AUTO_FOCUS    0x29

int packetId = 1;
bool ledState = false;

uint8_t readRegister(uint8_t reg) {
  SPI.beginTransaction(SPISettings(8000000, MSBFIRST, SPI_MODE0));
  digitalWrite(CS_PIN, LOW);
  SPI.transfer(reg & 0x7F);
  SPI.transfer(0x00);
  uint8_t val = SPI.transfer(0x00);
  digitalWrite(CS_PIN, HIGH);
  SPI.endTransaction();
  return val;
}

void writeRegister(uint8_t reg, uint8_t val) {
  SPI.beginTransaction(SPISettings(8000000, MSBFIRST, SPI_MODE0));
  digitalWrite(CS_PIN, LOW);
  SPI.transfer(reg | 0x80);
  SPI.transfer(val);
  digitalWrite(CS_PIN, HIGH);
  SPI.endTransaction();
}

void waitI2CIdle() {
  unsigned long start = millis();
  while (((readRegister(ARDUCAM_REG_SENSOR_STATE) & 0x03) != 0x02) && (millis() - start < 200)) {
    delay(2);
  }
}

uint32_t getFifoLength() {
  uint32_t len1 = readRegister(ARDUCAM_REG_FIFO_SIZE_1);
  uint32_t len2 = readRegister(ARDUCAM_REG_FIFO_SIZE_2);
  uint32_t len3 = readRegister(ARDUCAM_REG_FIFO_SIZE_3);
  return (len3 << 16) | (len2 << 8) | len1;
}

void setup() {
  Serial.begin(115200);

#if USE_BLUETOOTH
  SerialBT.setName("MicroMate_BT");
  SerialBT.begin();
#endif

  pinMode(LED_BUILTIN, OUTPUT);
  pinMode(CS_PIN, OUTPUT);
  digitalWrite(CS_PIN, HIGH);

  // Analog setup
  pinMode(analogInputPin, INPUT);
  pinMode(relayPin, OUTPUT);
  digitalWrite(relayPin, relayState); // relay = 0
  // Continuous fan ON (pulled HIGH immediately at startup)
  pinMode(fanMosfetPin, OUTPUT);
  digitalWrite(fanMosfetPin, HIGH);

  // SPI setup
  SPI.setSCK(2);
  SPI.setTX(3);
  SPI.setRX(4);
  SPI.begin();

  writeRegister(ARDUCAM_REG_SENSOR_RESET, 0x40);
  delay(500);
  writeRegister(ARDUCAM_REG_SENSOR_RESET, 0x80);
  waitI2CIdle();

  writeRegister(ARDUCAM_REG_FORMAT, 0x01);
  waitI2CIdle();
  writeRegister(ARDUCAM_REG_RESOLUTION, 0x01); // 320x240 = 0x01, 160x240 = 0x00
  waitI2CIdle();
  writeRegister(ARDUCAM_REG_QUALITY, 0x02);    // Compact JPEG (~4-6 KB)
  waitI2CIdle();

  writeRegister(ARDUCAM_REG_AUTO_FOCUS, 0x01);
  waitI2CIdle();
  delay(800);

  // Warmup capture
  writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x01);
  writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x02);
  unsigned long warmupStart = millis();
  while (!(readRegister(ARDUCAM_REG_SENSOR_STATE) & 0x04) && (millis() - warmupStart < 1000)) {
    delay(5);
  }
  writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x01);
}

void loop() {
  // 0. Read Door Sensor (1 = closed, 0 = open) & send only if changed
  int sensorValue = analogRead(analogInputPin);
  int doorState;
  if (sensorValue < voltageThreshold) {
    doorState = 1; // Closed
  } else {
    doorState = 0; // Open
  }

  if (doorState != lastDoor) {
    STREAM_PORT.print("DOOR_STATE:");
    STREAM_PORT.println(doorState);
    lastDoor = doorState;
  }
    
  // 1. THE GATEKEEPER: Wait until at least one byte arrives
  if (!STREAM_PORT.available()) {
    delay(2);
    return;
  }

  // Read the byte and drain any trailing \r, \n, or Windows line-coding junk
  char trigger = STREAM_PORT.read();
  while (STREAM_PORT.available()) {
    STREAM_PORT.read();
  }

  // Handle Relay Commands ('1' = active, '0' = inactive) before camera trigger check
  if (trigger == '1') {
    relayState = HIGH;
    digitalWrite(relayPin, relayState);
    return;
  } else if (trigger == '0') {
    relayState = LOW;
    digitalWrite(relayPin, relayState);
    return;
  }

  // If it's not 'R' (Ready) trigger, ignore it and go back to waiting
  if (trigger != 'R') {
    return;
  }



  // 2. Pi said 'R'! Toggle LED to show we are capturing
  ledState = !ledState;
  digitalWrite(LED_BUILTIN, ledState);

  // 3. Capture frame (Original code from here down)
  writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x01);
  delayMicroseconds(100);
  writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x02);

  uint8_t status = 0;
  unsigned long timeout = millis();
  while (!(status & 0x04) && (millis() - timeout < 400)) {
    status = readRegister(ARDUCAM_REG_SENSOR_STATE);
    delay(1);
  }

  uint32_t fifoLen = getFifoLength();

  if (fifoLen > 500 && fifoLen < 300000) {
    String header = "IMG_START:" + String(packetId) + "," + String(fifoLen) + "\n";
    STREAM_PORT.print(header);

    writeRegister(ARDUCAM_REG_FIFO_CTRL, 0x10);

    SPI.beginTransaction(SPISettings(8000000, MSBFIRST, SPI_MODE0));
    digitalWrite(CS_PIN, LOW);

    SPI.transfer(ARDUCAM_REG_BURST_READ);
    SPI.transfer(0x00);

    uint8_t chunkBuffer[128];
    uint32_t remaining = fifoLen;

    while (remaining > 0) {
      uint32_t chunkSize = (remaining > 128) ? 128 : remaining;
      for (uint32_t i = 0; i < chunkSize; i++) {
        chunkBuffer[i] = SPI.transfer(0x00);
      }

      STREAM_PORT.write(chunkBuffer, chunkSize);
      remaining -= chunkSize;

#if USE_BLUETOOTH
      delay(2); // 128B / 3ms (~42 KB/s) — avoids RFCOMM MTU split drops
#endif
    }

    digitalWrite(CS_PIN, HIGH);
    SPI.endTransaction();

    packetId++;

  } else {
    STREAM_PORT.println("ERR_FIFO:" + String(fifoLen));
    delay(250);
  }
}
