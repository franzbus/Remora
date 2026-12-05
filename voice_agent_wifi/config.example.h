// Network settings for voice_agent_wifi.
// Copy this file to config.h (same folder) and fill in your values:
//   cp config.example.h config.h
// config.h is gitignored. Never commit real WiFi passwords or tokens.
#pragma once

#define WIFI_SSID     "YOUR_WIFI_SSID"        // 2.4 GHz only (no 5 GHz on ESP32-S3)
#define WIFI_PASS     "YOUR_WIFI_PASSWORD"

#define BACKEND_HOST  "192.168.1.10"          // backend host name or LAN IP
#define BACKEND_PORT  8000                    // 443 for a TLS deployment
#define BACKEND_TLS   false                   // true = wss:// (encrypted, no certificate check)
#define REMORA_NETWORK_TOKEN "YOUR_REMORA_NETWORK_TOKEN"   // must match the backend's REMORA_NETWORK_TOKEN
