// atom-ir: USB-serial IR blaster firmware for an M5Stack ATOM Lite (ESP32-PICO-D4).
// Built for the crt-geometry app (crt-geometry). One command per line at 115200 baud, one reply line each.
//
//   PING                                  -> OK atom-ir <version> pin=<n>
//   ENC <PROTO> <addr> <cmd> [bits] [rep] -> encode address/command for PROTO, then send it
//                                            PROTO: SONY NEC RC5 RC6 JVC SAMSUNG SHARP
//   SEND <PROTO> <hexvalue> <bits> [rep]  -> send an already-encoded value with any protocol IRremoteESP8266 knows
//   RAW <khz> <mark,space,mark,...>       -> send raw microsecond timings
//   LED <r> <g> <b>                       -> set the status LED (0-255)
//
// Numbers accept decimal or 0x hex. Replies: "OK ..." or "ERR ...".
// Build: arduino-cli compile --fqbn esp32:esp32:m5stack-atom (core esp32:esp32@2.0.17, lib IRremoteESP8266)

#include <Arduino.h>
#include <IRremoteESP8266.h>
#include <IRsend.h>
#include <IRutils.h>

#define FW_VERSION "1.0"
const uint16_t IR_PIN = 12;   // ATOM Lite built-in IR LED
const uint8_t LED_PIN = 27;   // ATOM Lite SK6812 RGB LED

IRsend ir(IR_PIN);
String line;

void led(uint8_t r, uint8_t g, uint8_t b) { neopixelWrite(LED_PIN, r, g, b); }

uint64_t num(const String &s) {
  if (s.startsWith("0x") || s.startsWith("0X")) return strtoull(s.c_str() + 2, nullptr, 16);
  return strtoull(s.c_str(), nullptr, 10);
}

int split(const String &s, String *out, int max) {
  int n = 0, i = 0, len = s.length();
  while (i < len && n < max) {
    while (i < len && s[i] == ' ') i++;
    if (i >= len) break;
    int j = i;
    while (j < len && s[j] != ' ') j++;
    out[n++] = s.substring(i, j);
    i = j;
  }
  return n;
}

void reply(const String &s) { Serial.println(s); }

void handle(const String &cmdline) {
  String t[8];
  int n = split(cmdline, t, 8);
  if (n == 0) return;
  String op = t[0];
  op.toUpperCase();

  if (op == "PING") {
    reply(String("OK atom-ir ") + FW_VERSION + " pin=" + IR_PIN);
    return;
  }
  if (op == "LED" && n >= 4) {
    led(num(t[1]), num(t[2]), num(t[3]));
    reply("OK");
    return;
  }
  if (op == "ENC" && n >= 4) {
    String proto = t[1];
    proto.toUpperCase();
    uint32_t addr = num(t[2]), cmd = num(t[3]);
    int bits = n >= 5 ? (int)num(t[4]) : 0;
    int rep = n >= 6 ? (int)num(t[5]) : -1;
    led(0, 0, 40);
    if (proto == "SONY") {
      if (!bits) bits = 12;
      ir.sendSony(ir.encodeSony(bits, cmd, addr), bits, rep < 0 ? kSonyMinRepeat : rep);
    } else if (proto == "NEC") {
      ir.sendNEC(ir.encodeNEC(addr, cmd), kNECBits, rep < 0 ? 0 : rep);
    } else if (proto == "RC5") {
      ir.sendRC5(ir.encodeRC5(addr, cmd), kRC5Bits, rep < 0 ? 0 : rep);
    } else if (proto == "RC6") {
      ir.sendRC6(ir.encodeRC6(addr, cmd), kRC6Mode0Bits, rep < 0 ? 0 : rep);
    } else if (proto == "JVC") {
      ir.sendJVC(ir.encodeJVC(addr, cmd), kJvcBits, rep < 0 ? 1 : rep);
    } else if (proto == "SAMSUNG") {
      ir.sendSAMSUNG(ir.encodeSAMSUNG(addr, cmd), kSamsungBits, rep < 0 ? 0 : rep);
    } else if (proto == "SHARP") {
      ir.sendSharpRaw(ir.encodeSharp(addr, cmd), kSharpBits, rep < 0 ? 0 : rep);
    } else {
      led(0, 0, 0);
      reply("ERR unknown ENC protocol " + proto);
      return;
    }
    led(0, 4, 0);
    reply("OK sent " + proto);
    return;
  }
  if (op == "SEND" && n >= 4) {
    decode_type_t type = strToDecodeType(t[1].c_str());
    if (type == decode_type_t::UNKNOWN) {
      reply("ERR unknown protocol " + t[1]);
      return;
    }
    uint64_t value = num(t[2]);
    uint16_t bits = num(t[3]);
    uint16_t rep = n >= 5 ? num(t[4]) : 0;
    led(0, 0, 40);
    bool ok = ir.send(type, value, bits, rep);
    led(0, 4, 0);
    reply(ok ? "OK sent " + t[1] : "ERR send failed for " + t[1]);
    return;
  }
  if (op == "RAW" && n >= 3) {
    uint16_t khz = num(t[1]);
    static uint16_t buf[600];
    uint16_t count = 0;
    const String &d = t[2];
    int start = 0;
    while (start < (int)d.length() && count < 600) {
      int comma = d.indexOf(',', start);
      if (comma < 0) comma = d.length();
      buf[count++] = num(d.substring(start, comma));
      start = comma + 1;
    }
    led(0, 0, 40);
    ir.sendRaw(buf, count, khz);
    led(0, 4, 0);
    reply("OK sent raw " + String(count));
    return;
  }
  reply("ERR bad command: " + cmdline);
}

void setup() {
  Serial.begin(115200);
  ir.begin();
  led(0, 4, 0);
  delay(50);
  reply(String("READY atom-ir ") + FW_VERSION);
}

void loop() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      if (line.length()) handle(line);
      line = "";
    } else if (line.length() < 4000) {
      line += c;
    }
  }
}
