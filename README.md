# 🍓 TaniTepat — Smart Irrigation Telegram Bot

**TaniTepat** adalah sistem otomatisasi penyiraman dan pemantauan lingkungan berbasis Internet of Things (IoT) untuk budidaya tanaman stroberi di *greenhouse*. Repositori ini berisi *backend* **Telegram Bot (Python)** yang berfungsi sebagai antarmuka pemantauan *real-time*, pengendalian pompa jarak jauh, pengaturan mode penyiraman otomatis, serta pencatatan riwayat aktivitas yang terhubung ke mikrokontroler **ESP32** melalui protokol **MQTT**.

## ✨ Fitur Utama
- **📊 Monitoring Sensor Real-Time:** Menampilkan pembacaan kelembapan media tanam (*Capacitive Soil Moisture*), suhu & kelembapan udara (*DHT22*), status ketersediaan air tandon (*Float Switch*), status pompa (*Relay*), serta informasi diagnostik perangkat (mode aktif, jam NTP, *uptime*, dan *event* terakhir).
- **💦 Kontrol Penyiraman Manual & Darurat:** Membuka katup/menyalakan pompa langsung dari Telegram (`Siram Sekarang`) dan menghentikannya seketika (`Stop Siram` atau `/stop`).
- **⚙️ Pengaturan Mode Otomatis Fleksibel:** Mendukung perubahan ambang batas penyiraman jarak jauh berdasarkan:
  - **Jadwal Waktu (`JJ:MM` WIB)**
  - **Batas Suhu Udara (`°C`)**
  - **Batas Kelembapan Tanah (`%`)**
- **🛡️ Keselamatan Lokal (*Fail-Safe*):** Proteksi *dry-run* dieksekusi langsung di sisi ESP32—perintah penyiraman otomatis ditolak apabila sensor *Float Switch* mendeteksi air tandon kosong/rendah.
- **📜 Riwayat & Persistensi Data:** Mencatat riwayat penyiraman dan perubahan konfigurasi secara lokal menggunakan **SQLite**.

## 🛠️ Teknologi & Arsitektur
- **Bahasa & Runtime:** Python 3
- **Antarmuka Pengguna:** Telegram Bot API (`pyTelegramBotAPI` / `telebot`)
- **Komunikasi IoT:** MQTT (`paho-mqtt`) melalui broker `broker.hivemq.com` (port `1883`)
- **Database Lokal:** SQLite (`riwayat_tanitepat.db`)
- **Perangkat Keras Terintegrasi:** ESP32 DOIT DevKit V1, Capacitive Soil Moisture, DHT22, Float Switch, Relay 1 Channel 5V, LCD 16x2 I2C, Pompa DC 12V

### Topik MQTT
| Topik | Arah | Fungsi |
| :--- | :--- | :--- |
| `tanitepat/kontrol` | Bot → ESP32 | Mengirim perintah kontrol (`SIRAM_MANUAL`, `STOP_POMPA`, `REQ_STATUS`, `MODE_JADWAL:HH:MM`, `MODE_SUHU:<angka>`, `MODE_TANAH:<angka>`) |
| `tanitepat/data` | ESP32 → Bot | Mengirim telemetri sensor dan status perangkat dalam format JSON |

## 🚀 Cara Menjalankan (Lokal / VPS)

1. **Clone repositori**
   ```bash
   git clone [https://github.com/USERNAME/NAMA-REPO.git](https://github.com/USERNAME/NAMA-REPO.git)
   cd NAMA-REPO
