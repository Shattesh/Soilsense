/*
 * SoilSense - ESP32 field unit firmware  (v1.0)
 *
 * What it does
 *   - Reads a capacitive soil moisture sensor (averaged, calibrated to 0-100 %)
 *   - Shows live moisture + bar + status on a 1.3" I2C OLED
 *   - Auto-waters (pump signal = LED for now) to hold the plant's target moisture,
 *     with safety limits (max run time, soak time, sensor-fault cut-off)
 *   - First boot: opens a setup hotspot so you enter Wi-Fi + server address (no hard-coding)
 *   - Reports to the laptop server every few seconds and receives the target moisture
 *   - Keeps working offline using the last saved target
 *
 * Libraries to install (Arduino IDE > Library Manager):
 *   - "U8g2" by oliver
 *   - "ArduinoJson" by Benoit Blanchon (version 7.x)
 *   (WiFi, WebServer, HTTPClient, Preferences come with the ESP32 board package)
 *
 * Board: "ESP32 Dev Module"   Serial Monitor: 115200 baud, line ending "Newline"
 *
 * Wiring
 *   Sensor  VCC -> 3V3, GND -> GND, AOUT -> GPIO34
 *   OLED    VCC -> 3V3, GND -> GND, SDA -> GPIO21, SCL -> GPIO22
 *   LED     GPIO26 -> 220 ohm resistor -> LED -> GND   (stands in for the pump)
 *   Button  the BOOT button on the dev board (GPIO0). Hold 3 s = reset Wi-Fi setup
 *
 * Serial commands (for calibration/testing)
 *   d        save current reading as DRY  (sensor in air)
 *   w        save current reading as WET  (sensor in a glass of water, to the line)
 *   t60      set target moisture to 60 % (the server overwrites it on the next report)
 *   p        test-water for a few seconds (obeys the safety rules)
 *   c        reset calibration to defaults
 *   f        factory reset (erase everything) and reboot
 *   h        help
 */

#include <WiFi.h>
#include <WebServer.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include <U8g2lib.h>

// ======================= PINS =======================
#define PIN_SENSOR   36      // must be an ADC1 pin (32-39) - ADC2 breaks when Wi-Fi is on
#define PIN_PUMP     26      // LED now; later a MOSFET / relay module input
#define PIN_BUTTON   0       // BOOT button. Later you can wire your own button to another pin
#define PUMP_ON      HIGH    // change to LOW if your relay module is active-LOW
#define PUMP_OFF     LOW

// ======================= TUNABLES =======================
const int      LOW_MARGIN_PCT   = 5;        // start watering when moisture < target - this
const uint32_t PUMP_MAX_ON_MS   = 10000;    // never run longer than this in one go
const uint32_t SOAK_MS          = 60000;    // wait this long after a run (water needs time to spread)
const uint32_t MANUAL_RUN_MS    = 5000;     // length of a "water now" run
const uint32_t SENSE_EVERY_MS   = 1000;
const uint32_t DRAW_EVERY_MS    = 500;
const uint32_t REPORT_EVERY_MS  = 5000;     // how often we talk to the server
const uint32_t REPORT_RETRY_MS  = 15000;    // wait this long after a failed report
const uint32_t RECONNECT_MS     = 20000;    // Wi-Fi reconnect attempts
const uint32_t RESET_HOLD_MS    = 3000;     // hold button this long to wipe Wi-Fi setup
const int      DEFAULT_DRY      = 3000;     // raw ADC value in air (recalibrate with 'd')
const int      DEFAULT_WET      = 1300;     // raw ADC value in water (recalibrate with 'w')
const char*    FW_VERSION       = "1.0";
const char*    AP_PASSWORD      = "soilsense1";   // password of the setup hotspot (min 8 chars)

// ======================= OBJECTS =======================
// Most 1.3" OLEDs are SH1106. If yours is SSD1306 (0.96"-style chip), use:
//   U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, U8X8_PIN_NONE);
U8G2_SH1106_128X64_NONAME_F_HW_I2C oled(U8G2_R0, U8X8_PIN_NONE);
Preferences prefs;
WebServer   portal(80);

// ======================= STATE =======================
char   devId[7];                 // unique ID from the chip's MAC, e.g. "A1B2C3"
String cfgSsid, cfgPass, cfgServer, plantName;
int    calDry = DEFAULT_DRY, calWet = DEFAULT_WET;
int    targetPct = 0;            // 0 = no plant assigned yet -> no watering
bool   setupMode = false;

int    rawNow = 0, moisturePct = 0;
bool   sensorFault = false;

enum PumpState { PUMP_IDLE, PUMP_RUNNING, PUMP_SOAK };
PumpState pumpState = PUMP_IDLE;
uint32_t  pumpStateSince = 0;
bool      manualRun = false;
bool      paused = false;            // set by the dashboard
bool      waterNowRequest = false;   // set by the dashboard / 'p' command

bool     serverOk = false;
uint32_t nextReportAt = 0, lastSense = 0, lastDraw = 0, lastReconnect = 0;

// ======================= PUMP =======================
void pumpWrite(bool on) { digitalWrite(PIN_PUMP, on ? PUMP_ON : PUMP_OFF); }

void startPump(bool manual) {
  manualRun = manual;
  pumpState = PUMP_RUNNING;
  pumpStateSince = millis();
  pumpWrite(true);
}

void stopPump() {
  pumpWrite(false);
  manualRun = false;
  pumpState = PUMP_SOAK;
  pumpStateSince = millis();
}

void updatePump() {
  uint32_t now = millis();
  switch (pumpState) {
    case PUMP_IDLE:
      if (sensorFault || paused) { waterNowRequest = false; break; }
      if (waterNowRequest) {
        waterNowRequest = false;
        if (moisturePct < 95) startPump(true);     // don't manually water an already-soaked pot
        break;
      }
      if (targetPct > 0 && moisturePct < targetPct - LOW_MARGIN_PCT) startPump(false);
      break;

    case PUMP_RUNNING: {
      uint32_t ran = now - pumpStateSince;
      bool done = sensorFault || paused
                  || ran >= (manualRun ? MANUAL_RUN_MS : PUMP_MAX_ON_MS)
                  || (!manualRun && moisturePct >= targetPct);
      if (done) stopPump();
      break;
    }

    case PUMP_SOAK:
      waterNowRequest = false;
      if (now - pumpStateSince >= SOAK_MS) pumpState = PUMP_IDLE;
      break;
  }
}

// ======================= SENSOR =======================
int readRawAveraged() {
  uint32_t sum = 0;
  for (int i = 0; i < 16; i++) { sum += analogRead(PIN_SENSOR); delay(2); }
  return sum / 16;
}

void updateSensor() {
  rawNow = readRawAveraged();
  sensorFault = (rawNow <= 50 || rawNow >= 4090);      // shorted to GND / 3V3 or wire fell off the rail
  float pct = (float)(rawNow - calDry) * 100.0f / (float)(calWet - calDry);
  moisturePct = constrain((int)lroundf(pct), 0, 100);
}

// ======================= CONFIG (flash) =======================
void loadConfig() {
  prefs.begin("soil", false);
  cfgSsid   = prefs.getString("ssid", "");
  cfgPass   = prefs.getString("pass", "");
  cfgServer = prefs.getString("server", "");
  plantName = prefs.getString("plant", "");
  targetPct = prefs.getInt("target", 0);
  calDry    = prefs.getInt("dry", DEFAULT_DRY);
  calWet    = prefs.getInt("wet", DEFAULT_WET);
  if (abs(calDry - calWet) < 200) { calDry = DEFAULT_DRY; calWet = DEFAULT_WET; }
}

// ======================= SETUP PORTAL =======================
void handleRoot() {
  String html = F("<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                  "<title>SoilSense setup</title><style>body{font-family:sans-serif;max-width:420px;margin:24px auto;padding:0 16px}"
                  "input{width:100%;padding:10px;margin:6px 0 14px;box-sizing:border-box;font-size:16px}"
                  "button{padding:12px 20px;font-size:16px}</style></head><body>"
                  "<h2>SoilSense setup</h2><p>Device ID: ");
  html += devId;
  html += F("</p><form method='POST' action='/save'>"
            "Wi-Fi name (SSID)<input name='ssid' required>"
            "Wi-Fi password<input name='pass' type='password'>"
            "Server address (laptop IP:port)<input name='server' placeholder='192.168.1.10:5000' required>"
            "<button type='submit'>Save &amp; restart</button></form></body></html>");
  portal.send(200, "text/html", html);
}

void handleSave() {
  String s = portal.arg("ssid"), p = portal.arg("pass"), sv = portal.arg("server");
  sv.trim();
  sv.replace("http://", "");
  sv.replace("https://", "");
  while (sv.endsWith("/")) sv.remove(sv.length() - 1);
  if (s.length() == 0 || sv.length() == 0) {
    portal.send(400, "text/plain", "Wi-Fi name and server address are required. Go back and try again.");
    return;
  }
  prefs.putString("ssid", s);
  prefs.putString("pass", p);
  prefs.putString("server", sv);
  portal.send(200, "text/html", "<h3>Saved. The device is restarting...</h3>");
  delay(1500);
  ESP.restart();
}

void startPortal() {
  setupMode = true;
  WiFi.mode(WIFI_AP);
  String apName = String("SoilSense-") + devId;
  WiFi.softAP(apName.c_str(), AP_PASSWORD);
  portal.on("/", HTTP_GET, handleRoot);
  portal.on("/save", HTTP_POST, handleSave);
  portal.onNotFound(handleRoot);
  portal.begin();
  Serial.printf("Setup mode. Join Wi-Fi '%s' (password %s), open http://192.168.4.1\n", apName.c_str(), AP_PASSWORD);
}

void startStation() {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(cfgSsid.c_str(), cfgPass.c_str());
}

// ======================= SERVER =======================
/*
 * POST http://<server>/api/report      (JSON body)
 *   { "id":"A1B2C3", "fw":"1.0", "moisture":62 (or null on fault), "raw":2100, "fault":false,
 *     "pump":false, "target":60, "paused":false, "rssi":-58, "uptime":1234 }
 *
 * Server replies 200 with JSON:
 *   { "assigned":true, "plant":"Tomato", "target":60, "paused":false, "water_now":false }
 *   - assigned:false  -> device is new / has no plant yet (it will not water)
 *   - water_now:true  -> one-shot; the server should clear it after sending
 */
void applyServerReply(JsonDocument& r) {
  bool assigned = r["assigned"] | false;
  if (assigned) {
    int t = r["target"] | 0;
    String plant = r["plant"] | "";
    if (t >= 1 && t <= 100 && t != targetPct) { targetPct = t; prefs.putInt("target", t); }
    if (plant != plantName) { plantName = plant; prefs.putString("plant", plant); }
  } else if (targetPct != 0) {
    targetPct = 0; plantName = "";
    prefs.putInt("target", 0);
    prefs.putString("plant", "");
  }
  paused = r["paused"] | false;
  if (r["water_now"] | false) waterNowRequest = true;
}

bool sendReport() {
  JsonDocument doc;
  doc["id"] = devId;
  doc["fw"] = FW_VERSION;
  if (sensorFault) doc["moisture"] = nullptr; else doc["moisture"] = moisturePct;
  doc["raw"]    = rawNow;
  doc["fault"]  = sensorFault;
  doc["pump"]   = (pumpState == PUMP_RUNNING);
  doc["target"] = targetPct;
  doc["paused"] = paused;
  doc["rssi"]   = WiFi.RSSI();
  doc["uptime"] = millis() / 1000;
  String body;
  serializeJson(doc, body);

  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  if (!http.begin("http://" + cfgServer + "/api/report")) return false;
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(body);
  if (code != 200) {
    Serial.printf("Report failed (HTTP %d)\n", code);
    http.end();
    return false;
  }
  String resp = http.getString();
  http.end();

  JsonDocument reply;
  if (deserializeJson(reply, resp)) { Serial.println("Bad JSON from server"); return false; }
  applyServerReply(reply);
  return true;
}

// ======================= DISPLAY =======================
void drawSetupScreen() {
  oled.setFont(u8g2_font_6x10_tr);
  oled.drawStr(0, 10, "SETUP MODE");
  oled.drawStr(0, 22, "Join WiFi:");
  char ap[24];
  snprintf(ap, sizeof ap, "SoilSense-%s", devId);
  oled.drawStr(0, 34, ap);
  oled.drawStr(0, 46, "Pass: soilsense1");
  oled.drawStr(0, 58, "Open 192.168.4.1");
}

void drawMainScreen() {
  // top line
  oled.setFont(u8g2_font_6x10_tr);
  oled.drawStr(0, 9, "MOISTURE");
  const char* link = (WiFi.status() == WL_CONNECTED) ? (serverOk ? "SERVER OK" : "WIFI") : "OFFLINE";
  oled.drawStr(128 - oled.getStrWidth(link), 9, link);

  // big number (centered)
  oled.setFont(u8g2_font_logisoso24_tr);
  char big[8];
  if (sensorFault) snprintf(big, sizeof big, "ERR");
  else             snprintf(big, sizeof big, "%d%%", moisturePct);
  oled.drawStr((128 - oled.getStrWidth(big)) / 2, 40, big);

  // bar + target tick
  oled.drawFrame(0, 44, 128, 8);
  if (!sensorFault) oled.drawBox(2, 46, (124 * moisturePct) / 100, 4);
  if (targetPct > 0) oled.drawVLine(2 + (124 * targetPct) / 100, 42, 12);

  // bottom line
  oled.setFont(u8g2_font_6x10_tr);
  char left[24];
  if (targetPct > 0) snprintf(left, sizeof left, "%.7s T:%d%%", plantName.length() ? plantName.c_str() : "Plant", targetPct);
  else               snprintf(left, sizeof left, "No plant set");
  oled.drawStr(0, 63, left);

  const char* st = nullptr;
  if (pumpState == PUMP_RUNNING) st = "PUMP ON";
  else if (paused)               st = "PAUSED";
  else if (pumpState == PUMP_SOAK) st = "WAIT";
  if (st) oled.drawStr(128 - oled.getStrWidth(st), 63, st);
}

void drawScreen() {
  oled.clearBuffer();
  if (setupMode) drawSetupScreen(); else drawMainScreen();
  oled.sendBuffer();
}

void showMessage(const char* l1, const char* l2 = "") {
  oled.clearBuffer();
  oled.setFont(u8g2_font_6x10_tr);
  oled.drawStr(0, 24, l1);
  oled.drawStr(0, 40, l2);
  oled.sendBuffer();
}

// ======================= BUTTON + SERIAL =======================
void resetWifiSetup() {
  prefs.remove("ssid");
  prefs.remove("pass");
  prefs.remove("server");
  showMessage("Wi-Fi setup erased", "Release the button");
  while (digitalRead(PIN_BUTTON) == LOW) delay(50);   // restarting while GPIO0 is held would enter flash mode
  ESP.restart();
}

void handleButton(uint32_t now) {
  static uint32_t pressedAt = 0;
  if (digitalRead(PIN_BUTTON) == LOW) {
    if (pressedAt == 0) pressedAt = now ? now : 1;
    else if (now - pressedAt >= RESET_HOLD_MS) resetWifiSetup();
  } else {
    pressedAt = 0;
  }
}

void printHelp() {
  Serial.println(F("Commands: d=save DRY  w=save WET  t60=set target  p=test water  c=reset calibration  f=factory reset  h=help"));
}

void handleSerial() {
  if (!Serial.available()) return;
  String cmd = Serial.readStringUntil('\n');
  cmd.trim();
  if (cmd.length() == 0) return;

  switch (cmd[0]) {
    case 'd':
      calDry = rawNow; prefs.putInt("dry", calDry);
      Serial.printf("DRY saved: %d\n", calDry);
      break;
    case 'w':
      calWet = rawNow; prefs.putInt("wet", calWet);
      Serial.printf("WET saved: %d\n", calWet);
      break;
    case 't': {
      int t = cmd.substring(1).toInt();
      if (t >= 0 && t <= 100) { targetPct = t; prefs.putInt("target", t); Serial.printf("Target = %d%%\n", t); }
      else Serial.println("Use t<0-100>, e.g. t60");
      break;
    }
    case 'p':
      waterNowRequest = true;
      Serial.println("Test watering requested");
      break;
    case 'c':
      calDry = DEFAULT_DRY; calWet = DEFAULT_WET;
      prefs.putInt("dry", calDry); prefs.putInt("wet", calWet);
      Serial.println("Calibration reset to defaults");
      break;
    case 'f':
      prefs.clear();
      Serial.println("Factory reset. Rebooting...");
      delay(500);
      ESP.restart();
      break;
    default:
      printHelp();
  }
  if (abs(calDry - calWet) < 200) Serial.println("Warning: DRY and WET are too close - recalibrate both.");
}

// ======================= SETUP / LOOP =======================
void setup() {
  pinMode(PIN_PUMP, OUTPUT);
  pumpWrite(false);                       // pump off before anything else
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  Serial.begin(115200);

  analogReadResolution(12);
  analogSetPinAttenuation(PIN_SENSOR, ADC_11db);   // full 0-3.3 V range

  uint64_t mac = ESP.getEfuseMac();
  snprintf(devId, sizeof devId, "%06X", (uint32_t)((mac >> 24) & 0xFFFFFF));

  oled.begin();
  oled.setBusClock(400000);
  loadConfig();

  char idLine[24];
  snprintf(idLine, sizeof idLine, "ID: %s", devId);
  showMessage("SoilSense v1.0", idLine);
  delay(1200);

  if (cfgSsid.length() == 0 || cfgServer.length() == 0) startPortal();
  else startStation();

  updateSensor();
  printHelp();
}

void loop() {
  uint32_t now = millis();

  handleButton(now);
  handleSerial();

  if (setupMode) {
    portal.handleClient();
  } else {
    if (WiFi.status() != WL_CONNECTED) {
      serverOk = false;
      if (now - lastReconnect >= RECONNECT_MS) { lastReconnect = now; WiFi.reconnect(); }
    } else if (pumpState != PUMP_RUNNING && (int32_t)(now - nextReportAt) >= 0) {
      // (no reports while the pump runs: a slow server must never delay the pump cut-off)
      serverOk = sendReport();
      nextReportAt = millis() + (serverOk ? REPORT_EVERY_MS : REPORT_RETRY_MS);
    }
  }

  if (now - lastSense >= SENSE_EVERY_MS) {
    lastSense = now;
    updateSensor();
    Serial.printf("raw=%d  moisture=%d%%  target=%d%%  pump=%s%s  wifi=%s  server=%s\n",
                  rawNow, moisturePct, targetPct,
                  pumpState == PUMP_RUNNING ? "ON" : "off", sensorFault ? "  SENSOR-FAULT" : "",
                  WiFi.status() == WL_CONNECTED ? "ok" : "no", serverOk ? "ok" : "no");
  }

  updatePump();

  if (now - lastDraw >= DRAW_EVERY_MS) {
    lastDraw = now;
    drawScreen();
  }
}
