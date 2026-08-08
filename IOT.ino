/*
 * Smart Parking System — Integrated with Camera (ANPR)
 * ══════════════════════════════════════════════════════
 * FIXES:
 *  1. /vehicle_exit is retried up to 15x (3s apart) until pending_exit is ready
 *  2. Exit gate flag reset order fixed — flags clear AFTER gate opens + vehicle clears
 *  3. vehicleAtExit flag removed — was causing gate to never reopen
 *  4. CAM_INITIAL_WAIT_MS reduced to 10s — retry loop handles the rest
 */

#include <ESP32Servo.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>

const char* WIFI_SSID     = "XXXXX";
const char* WIFI_PASSWORD = "XXXXX";
const char* SERVER        = "XXXXX";

#define ENTRY_IR_PIN   2
#define SLOT1_IR_PIN   18
#define SLOT2_IR_PIN   21
#define SLOT3_IR_PIN   15
#define SLOT4_IR_PIN   32
#define EXIT_IR_PIN    25
#define ENTRY_SERVO    17
#define EXIT_SERVO     27
#define TOTAL_SLOTS    4

Servo entryServo;
Servo exitServo;

bool entryGateOpen   = false;
bool exitGateOpen    = false;
bool slotOccupied[4] = {false, false, false, false};
int  slotIRPins[4]   = {SLOT1_IR_PIN, SLOT2_IR_PIN, SLOT3_IR_PIN, SLOT4_IR_PIN};
int  exitingSlot     = -1;

const unsigned long CAM_COOLDOWN_MS    = 15000;
unsigned long lastEntryCamTime         = 0;
unsigned long lastExitCamTime          = 0;
bool entryCamBusy                      = false;
bool exitCamBusy                       = false;

// Initial wait: phone 3s countdown + snap + upload = ~8-10s
const unsigned long CAM_INITIAL_WAIT_MS   = 10000;

// Retry /vehicle_exit until Flask has pending_exit populated by phone
const int    VEHICLE_EXIT_MAX_RETRIES     = 15;   // 15 x 3s = 45s max
const unsigned long VEHICLE_EXIT_RETRY_MS = 3000;

// Payment polling
const int MAX_PAYMENT_CHECKS              = 40;   // 40 x 3s = 2 min

// ─────────────────────────────────────────────────────────────
void setup() {
  Serial.begin(115200);
  pinMode(ENTRY_IR_PIN, INPUT_PULLUP);
  pinMode(EXIT_IR_PIN,  INPUT_PULLUP);
  for (int i = 0; i < TOTAL_SLOTS; i++)
    pinMode(slotIRPins[i], INPUT_PULLUP);
  entryServo.attach(ENTRY_SERVO);
  exitServo.attach(EXIT_SERVO);
  entryServo.write(0);
  exitServo.write(0);
  connectWiFi();
  Serial.println("=================================");
  Serial.println("  Smart Parking — Camera + ANPR  ");
  Serial.println("  Flask + MySQL + Razorpay        ");
  Serial.println("=================================");
  printSlotStatus();
}

// ─────────────────────────────────────────────────────────────
void loop() {
  unsigned long now = millis();
  int entryIR = digitalRead(ENTRY_IR_PIN);
  int exitIR  = digitalRead(EXIT_IR_PIN);

  // ══ ENTRY IR ══════════════════════════════════════════════
  if (entryIR == LOW && !entryGateOpen) {
    if (!entryCamBusy && (now - lastEntryCamTime > CAM_COOLDOWN_MS)) {
      entryCamBusy     = true;
      lastEntryCamTime = now;

      int freeSlot = getAvailableSlotFromServer();
      if (freeSlot == -1) {
        Serial.println("=================================");
        Serial.println("[ENTRY] ALL SLOTS FULL!");
        Serial.println("[ENTRY] Gate stays CLOSED");
        Serial.println("=================================");
        delay(2000);
        entryCamBusy = false;
      } else {
        Serial.println("=================================");
        Serial.println("[ENTRY] Vehicle at Entry IR");
        Serial.println("[ENTRY] Slot " + String(freeSlot) + " available");
        Serial.println("[ENTRY] Signalling camera...");
        notifyIR("/ir_entry");
        Serial.println("[ENTRY] Waiting " + String(CAM_INITIAL_WAIT_MS / 1000) + "s for scan...");
        delay(CAM_INITIAL_WAIT_MS);
        openEntryGate();
        Serial.println("[ENTRY] Gate OPENED — Go to Slot " + String(freeSlot));
        Serial.println("=================================");
      }
    }
  }

  if (entryIR == HIGH && entryGateOpen) {
    Serial.println("[ENTRY] Vehicle crossed entry gate");
    closeEntryGate();
    entryCamBusy = false;
    Serial.println("[ENTRY] Gate CLOSED");
  }

  // ══ SLOT IR ═══════════════════════════════════════════════
  for (int i = 0; i < TOTAL_SLOTS; i++) {
    int slotIR = digitalRead(slotIRPins[i]);
    if (slotIR == LOW && !slotOccupied[i]) {
      slotOccupied[i] = true;
      notifySlotOccupied(i + 1);
      Serial.println("=================================");
      Serial.println("[SLOT " + String(i + 1) + "] Vehicle PARKED → OCCUPIED");
      printSlotStatus();
    }
    if (slotIR == HIGH && slotOccupied[i]) {
      slotOccupied[i] = false;
      exitingSlot     = i + 1;
      Serial.println("=================================");
      Serial.println("[SLOT " + String(i + 1) + "] Vehicle LEFT → AVAILABLE");
      printSlotStatus();
    }
  }

  // ══ EXIT IR ═══════════════════════════════════════════════
  if (exitIR == LOW && !exitGateOpen && !exitCamBusy) {
    if (now - lastExitCamTime > CAM_COOLDOWN_MS) {
      exitCamBusy     = true;
      lastExitCamTime = now;

      Serial.println("=================================");
      Serial.println("[EXIT] Vehicle at Exit IR");
      Serial.println("[EXIT] exitingSlot = " + String(exitingSlot));

      // 1. Signal phone camera to start scan
      notifyIR("/ir_exit");
      Serial.println("[EXIT] Signalled camera. Waiting " + String(CAM_INITIAL_WAIT_MS / 1000) + "s...");
      delay(CAM_INITIAL_WAIT_MS);

      // 2. Retry /vehicle_exit until phone completes OCR and pending_exit is set
      String vehicleId = "";
      float  fare      = 0;
      bool   gotResult = false;

      for (int attempt = 1; attempt <= VEHICLE_EXIT_MAX_RETRIES; attempt++) {
        Serial.println("[EXIT] /vehicle_exit attempt " + String(attempt) + "/" + String(VEHICLE_EXIT_MAX_RETRIES));
        sendVehicleExitAndGetDetails(exitingSlot, vehicleId, fare);

        if (vehicleId != "" && vehicleId != "no_result"
            && vehicleId != "ERR" && vehicleId != "UNKNOWN") {
          gotResult = true;
          break;
        }
        Serial.println("[EXIT] Not ready yet — retrying in " + String(VEHICLE_EXIT_RETRY_MS / 1000) + "s...");
        delay(VEHICLE_EXIT_RETRY_MS);
      }

      // 3. No scan result after retries → open gate without payment
      if (!gotResult) {
        Serial.println("[EXIT] Scan failed after all retries — opening gate (no payment)");
        openExitGate();
        delay(5000);
        exitCamBusy = false;
        exitingSlot = -1;
        return;
      }

      // 4. Valid vehicle — show fare and wait for Razorpay payment
      Serial.println("=================================");
      Serial.println("        FARE DETAILS            ");
      Serial.println("=================================");
      Serial.println("Slot       : " + String(exitingSlot));
      Serial.println("Vehicle ID : " + vehicleId);
      Serial.println("Total Fare : Rs." + String(fare, 2));
      Serial.println("=================================");
      Serial.println("Waiting for payment (scan QR on phone)...");

      bool paid = false;
      for (int check = 1; check <= MAX_PAYMENT_CHECKS; check++) {
        delay(3000);
        paid = checkPaymentStatus(vehicleId);
        if (paid) break;
        Serial.print("[PAY] Pending... check ");
        Serial.print(check);
        Serial.println("/" + String(MAX_PAYMENT_CHECKS));
      }

      if (paid) {
        Serial.println("=================================");
        Serial.println("[PAY] PAYMENT CONFIRMED!");
        openExitGate();
        Serial.println("[EXIT] Gate OPENED — Safe journey!");
        Serial.println("=================================");
        // Wait for vehicle to physically clear the IR sensor
        delay(5000);
      } else {
        Serial.println("=================================");
        Serial.println("[PAY] PAYMENT TIMEOUT — gate stays closed");
        Serial.println("=================================");
      }

      // Always reset exit state after processing
      exitCamBusy = false;
      exitingSlot = -1;
    }
  }

  // ══ CLOSE EXIT GATE once vehicle clears IR ════════════════
  if (exitIR == HIGH && exitGateOpen) {
    Serial.println("[EXIT] Vehicle cleared exit gate");
    closeExitGate();
    Serial.println("[EXIT] Gate CLOSED");
    Serial.println("=================================");
    Serial.println("System Ready!");
    printSlotStatus();
    Serial.println("=================================");
  }

  delay(200);
}

// ══ NOTIFY IR TO FLASK ════════════════════════════════════════
void notifyIR(const char* endpoint) {
  HTTPClient http;
  http.begin(String(SERVER) + endpoint);
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(5000);
  int code = http.POST("{}");
  Serial.println("[IR] " + String(endpoint) + " → HTTP " + String(code));
  http.end();
}

// ══ NOTIFY SLOT OCCUPIED ══════════════════════════════════════
void notifySlotOccupied(int slotNumber) {
  HTTPClient http;
  http.begin(String(SERVER) + "/slot_occupied");
  http.addHeader("Content-Type", "application/json");
  String body = "{\"slot_number\":" + String(slotNumber) + "}";
  http.POST(body);
  http.end();
}

// ══ GET AVAILABLE SLOT ════════════════════════════════════════
int getAvailableSlotFromServer() {
  HTTPClient http;
  http.begin(String(SERVER) + "/slot_status");
  int code = http.GET();
  if (code == 200) {
    String payload = http.getString();
    StaticJsonDocument<256> doc;
    deserializeJson(doc, payload);
    if (doc["any_free"].as<bool>()) {
      int slot = doc["available"][0].as<int>();
      http.end();
      return slot;
    }
  }
  http.end();
  return -1;
}

// ══ VEHICLE EXIT — single attempt, caller retries ═════════════
void sendVehicleExitAndGetDetails(int slotNumber, String &vehicleId, float &fare) {
  HTTPClient http;
  http.begin(String(SERVER) + "/vehicle_exit");
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(8000);
  String body = "{\"slot_number\":" + String(slotNumber) + "}";
  int code = http.POST(body);
  String payload = http.getString();
  Serial.println("[EXIT] Response " + String(code) + ": " + payload);

  vehicleId = "ERR";
  fare      = 0;

  if (code == 200) {
    StaticJsonDocument<512> doc;
    if (!deserializeJson(doc, payload)) {
      vehicleId = doc["vehicle_id"].as<String>();
      fare      = doc["fare"].as<float>();
    }
  }
  http.end();
}

// ══ PAYMENT STATUS ════════════════════════════════════════════
bool checkPaymentStatus(String vehicleId) {
  HTTPClient http;
  http.begin(String(SERVER) + "/payment_status?vehicle_id=" + vehicleId);
  http.setTimeout(6000);
  int code = http.GET();
  if (code == 200) {
    String payload = http.getString();
    StaticJsonDocument<128> doc;
    deserializeJson(doc, payload);
    String status = doc["status"].as<String>();
    http.end();
    Serial.println("[PAY] " + vehicleId + " status = " + status);
    return status == "paid";
  }
  http.end();
  return false;
}

// ══ WiFi ══════════════════════════════════════════════════════
void connectWiFi() {
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("Connecting to WiFi");
  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
    if (++attempts > 40) {
      Serial.println("\nWiFi timeout — restarting");
      ESP.restart();
    }
  }
  Serial.println("\nConnected! IP: " + WiFi.localIP().toString());
}

// ══ GATE FUNCTIONS ════════════════════════════════════════════
void openEntryGate()  { entryGateOpen = true;  entryServo.write(90); Serial.println("[GATE] Entry opening"); }
void closeEntryGate() { delay(2000); entryServo.write(0);  entryGateOpen = false; Serial.println("[GATE] Entry closed"); }
void openExitGate()   { exitGateOpen  = true;  exitServo.write(90);  Serial.println("[GATE] Exit opening");  }
void closeExitGate()  { delay(2000); exitServo.write(0);   exitGateOpen  = false; Serial.println("[GATE] Exit closed");  }

// ══ PRINT SLOT STATUS ═════════════════════════════════════════
void printSlotStatus() {
  Serial.println("--- Slot Status ---");
  for (int i = 0; i < TOTAL_SLOTS; i++)
    Serial.println("Slot " + String(i + 1) + ": " + (slotOccupied[i] ? "OCCUPIED" : "AVAILABLE"));
}