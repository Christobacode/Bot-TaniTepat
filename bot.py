import os
import telebot
import sqlite3
import time
import json
import threading
import paho.mqtt.client as mqtt
from telebot.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from datetime import datetime
from dotenv import load_dotenv

# --- 1. TOKEN BOT TELEGRAM ---
load_dotenv()
TOKEN = os.getenv("TELEGRAM_TOKEN")
INTERVAL_LAPORAN_DETIK = 3600  # 3600 detik = 1 jam (ubah ke 60 jika ingin tes cepat 1 menit)

bot = telebot.TeleBot(TOKEN)

# --- 2. KONFIGURASI DATABASE SQLITE ---
DB_NAME = "riwayat_tanitepat.db"

def init_db():
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tb_riwayat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            waktu TEXT,
            aksi TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tb_pengaturan (
            kunci TEXT PRIMARY KEY,
            nilai TEXT
        )
    ''')
    conn.commit()
    conn.close()

init_db()

def catat_riwayat(aksi):
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    waktu_sekarang = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("INSERT INTO tb_riwayat (waktu, aksi) VALUES (?, ?)", (waktu_sekarang, aksi))
    conn.commit()
    conn.close()
    return waktu_sekarang

def simpan_pengaturan(kunci, nilai):
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO tb_pengaturan (kunci, nilai) VALUES (?, ?)", (kunci, str(nilai)))
    conn.commit()
    conn.close()

def ambil_pengaturan(kunci, default="Belum diatur"):
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute("SELECT nilai FROM tb_pengaturan WHERE kunci = ?", (kunci,))
    hasil = cursor.fetchone()
    conn.close()
    return hasil[0] if hasil else default

# --- 3. KONFIGURASI MQTT (DUA ARAH) ---
TOPIC_KONTROL = "tanitepat/kontrol"
TOPIC_DATA = "tanitepat/data"

# Menyimpan data JSON terbaru yang dikirim oleh ESP32
data_sensor = None
waktu_update_sensor = None
timestamp_update_sensor = 0.0

# Pelacak status sebelumnya untuk notifikasi otomatis (anti-spam)
status_pompa_terakhir = None
status_tandon_terakhir = None
event_terakhir = None
waktu_siram_manual = 0.0

def kirim_notif(teks):
    chat_id_str = ambil_pengaturan("chat_id_notif", "")
    if not chat_id_str:
        return
    try:
        bot.send_message(int(chat_id_str), teks, parse_mode="Markdown")
    except Exception as e:
        print(f"[NOTIF] Gagal kirim notifikasi Telegram: {e}")

def on_connect(client, userdata, flags, *args):
    print("[MQTT] Terhubung ke broker HiveMQ!")
    client.subscribe(TOPIC_DATA)

def on_message(client, userdata, msg):
    global data_sensor, waktu_update_sensor, timestamp_update_sensor
    global status_pompa_terakhir, status_tandon_terakhir, event_terakhir

    if msg.topic == TOPIC_DATA:
        try:
            payload_str = msg.payload.decode("utf-8")
            data_baru = json.loads(payload_str)

            # Validasi format JSON agar payload asing di broker publik diabaikan
            if not isinstance(data_baru, dict) or not any(k in data_baru for k in ("pump", "soil_percent", "temperature")):
                print(f"[MQTT] Payload diabaikan (format tidak sesuai): {data_baru}")
                return

            data_sensor = data_baru
            waktu_update_sensor = datetime.now().strftime("%H:%M:%S")
            timestamp_update_sensor = time.time()
            print(f"[MQTT] Data ESP32 diterima ({waktu_update_sensor}): {data_sensor}")

            pompa_now = data_baru.get("pump", "OFF")
            tandon_now = data_baru.get("water_ok", True)
            mode_now = data_baru.get("mode", "MANUAL")
            event_now = str(data_baru.get("last_event", "-"))
            suhu_now = data_baru.get("temperature", "-")
            soil_now = data_baru.get("soil_percent", "-")
            mode_setting = ambil_pengaturan("mode_aktif", "Belum diatur")

            # 1. Notifikasi saat penyiraman dimulai (OFF -> ON)
            if status_pompa_terakhir == "OFF" and pompa_now == "ON":
                sedang_manual = (time.time() - waktu_siram_manual) <= 10

                if sedang_manual or mode_now == "MANUAL":
                    judul = "💦 *Pompa Kebun Aktif (Manual)*"
                    pemicu = "Perintah Manual Telegram"
                elif mode_now == "JADWAL":
                    judul = "⏰ *Penyiraman Terjadwal Dimulai!*"
                    pemicu = f"Jadwal ({mode_setting})"
                    catat_riwayat(f"Penyiraman Otomatis Jadwal ({waktu_update_sensor} WIB)")
                elif mode_now == "SENSOR_SUHU":
                    judul = "🌡️ *Penyiraman Otomatis (Suhu) Dimulai!*"
                    pemicu = f"Batas Suhu ({mode_setting})"
                    catat_riwayat(f"Penyiraman Otomatis Suhu ({suhu_now}°C)")
                elif mode_now == "SENSOR_TANAH":
                    judul = "🌱 *Penyiraman Otomatis (Tanah Kering) Dimulai!*"
                    pemicu = f"Kelembapan Tanah ({mode_setting})"
                    catat_riwayat(f"Penyiraman Otomatis Tanah ({soil_now}%)")
                else:
                    judul = "💧 *Penyiraman Otomatis Dimulai!*"
                    pemicu = mode_setting
                    catat_riwayat(f"Penyiraman Otomatis ({mode_now})")

                kirim_notif(
                    f"{judul}\n"
                    f"🕒 Waktu: `{waktu_update_sensor} WIB`\n"
                    f"⚙️ Pemicu: `{pemicu}`\n"
                    f"🌱 Kelembapan Tanah: `{soil_now}%`\n"
                    f"🌡️ Suhu Udara: `{suhu_now} °C`"
                )

            # 2. Notifikasi saat penyiraman selesai / berhenti (ON -> OFF)
            elif status_pompa_terakhir == "ON" and pompa_now == "OFF":
                if "TANDON" in event_now:
                    alasan = "⚠️ Dihentikan otomatis karena air tandon rendah/kosong!"
                elif "STOP" in event_now:
                    alasan = "Dihentikan secara manual dari Telegram."
                else:
                    alasan = "Durasi penyiraman selesai."

                kirim_notif(
                    "🛑 *Penyiraman Selesai (Pompa OFF)*\n"
                    f"🕒 Waktu: `{waktu_update_sensor} WIB`\n"
                    f"📌 Keterangan: {alasan}"
                )

            # 3. Notifikasi perubahan kondisi tandon
            if status_tandon_terakhir is True and tandon_now is False:
                kirim_notif(
                    "⚠️ *PERINGATAN: AIR TANDON RENDAH / KOSONG!*\n"
                    "Penyiraman otomatis akan diblokir sampai tandon diisi kembali."
                )
            elif status_tandon_terakhir is False and tandon_now is True:
                kirim_notif("✅ *Info Tandon:* Air tandon sudah terisi kembali (`CUKUP`).")

            # 4. Notifikasi jika penyiraman ditolak ESP32 karena tandon kosong
            if event_terakhir is not None and event_now != event_terakhir and event_now == "DITOLAK_TANDON_RENDAH":
                kirim_notif("🚫 *Penyiraman Ditolak ESP32:* Air tandon sedang kosong/rendah.")

            status_pompa_terakhir = pompa_now
            status_tandon_terakhir = tandon_now
            event_terakhir = event_now

        except Exception as e:
            print(f"[MQTT] Gagal parsing JSON: {e}")

try:
    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1)
except AttributeError:
    mqtt_client = mqtt.Client()

mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message
mqtt_client.connect("broker.hivemq.com", 1883, 60)
mqtt_client.loop_start()

MENU_UTAMA = [
    "💦 Siram Sekarang",
    "🛑 Stop Siram",
    "⚙️ Atur Sistem Penyiraman",
    "📊 Monitoring Sensor",
    "📜 Riwayat Penyiraman",
    "❓ Bantuan"
]

# --- 4. MENU KEYBOARDS ---
def main_menu():
    markup = ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        KeyboardButton("💦 Siram Sekarang"), KeyboardButton("🛑 Stop Siram")
    )
    markup.add(
        KeyboardButton("⚙️ Atur Sistem Penyiraman"), KeyboardButton("📊 Monitoring Sensor")
    )
    markup.add(
        KeyboardButton("📜 Riwayat Penyiraman"), KeyboardButton("❓ Bantuan")
    )
    return markup

def config_menu():
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton("⏱️ Berdasarkan Jadwal (Input Jam)", callback_data="config_jadwal"),
        InlineKeyboardButton("🌡️ Berdasarkan Suhu (Input °C)", callback_data="config_suhu"),
        InlineKeyboardButton("🌱 Berdasarkan Kelembapan Tanah (%)", callback_data="config_tanah"),
        InlineKeyboardButton("❌ Batal", callback_data="config_batal")
    )
    return markup

# --- 5. FUNGSI MONITORING REAL-TIME & LAPORAN 1 JAM ---
def buat_teks_monitoring(judul="📊 *Status Monitoring TaniTepat*"):
    mode_setting = ambil_pengaturan("mode_aktif", "Belum diatur")

    if data_sensor is None:
        return (
            f"{judul}\n\n"
            f"⚙️ *Setting Bot:* `{mode_setting}`\n\n"
            "⚠️ _Belum ada data masuk dari ESP32. Pastikan alat menyala dan terhubung Wi-Fi._"
        )

    selisih_detik = int(time.time() - timestamp_update_sensor)
    info_offline = ""
    if selisih_detik > 120:
        menit_off = selisih_detik // 60
        info_offline = f"⚠️ _Data terakhir masuk {menit_off} menit lalu (ESP32 mungkin offline)._\n\n"

    soil = data_sensor.get("soil_percent", -1)
    soil_txt = f"{soil}%" if soil != -1 else "Sensor Error"

    suhu = data_sensor.get("temperature")
    suhu_txt = f"{suhu} °C" if suhu is not None else "Sensor Error"

    udara = data_sensor.get("humidity")
    udara_txt = f"{udara}%" if udara is not None else "Sensor Error"

    tandon_ok = data_sensor.get("water_ok", False)
    tandon_txt = "✅ CUKUP" if tandon_ok else "⚠️ RENDAH / KOSONG"

    pompa_txt = data_sensor.get("pump", "OFF")
    mode_esp = data_sensor.get("mode", "-")

    return (
        f"{judul}\n"
        f"🕒 _Update terakhir: {waktu_update_sensor} WIB_\n\n"
        f"{info_offline}"
        f"⚙️ *Mode ESP32:* `{mode_esp}`\n"
        f"🎯 *Target Bot:* `{mode_setting}`\n\n"
        "🌱 *Media Tanam (Sensor Kapasitif)*\n"
        f"- Kelembapan Tanah: `{soil_txt}`\n\n"
        "🌡️ *Lingkungan (Sensor DHT22)*\n"
        f"- Suhu Udara: `{suhu_txt}`\n"
        f"- Kelembapan Udara: `{udara_txt}`\n\n"
        "🚰 *Sistem Air & Pompa*\n"
        f"- Status Tandon: `{tandon_txt}`\n"
        f"- Status Pompa: `{pompa_txt}`"
    )

def cek_alat_online(timeout=3.0):
    if not mqtt_client.is_connected():
        return False

    waktu_awal = timestamp_update_sensor
    mqtt_client.publish(TOPIC_KONTROL, "REQ_STATUS")

    batas_waktu = time.time() + timeout
    while time.time() < batas_waktu:
        if timestamp_update_sensor > waktu_awal:
            return True
        time.sleep(0.1)
    return False

def kirim_status_monitoring(chat_id):
    bot.send_chat_action(chat_id, "typing")
    if not cek_alat_online(timeout=3.0):
        mode_setting = ambil_pengaturan("mode_aktif", "Belum diatur")
        bot.send_message(
            chat_id,
            "🔴 *Status Monitoring TaniTepat: ALAT IoT MATI / OFFLINE*\n\n"
            f"⚙️ *Setting Bot:* `{mode_setting}`\n"
            "⚠️ _ESP32 tidak merespons. Pastikan alat menyala dan terhubung Wi-Fi._",
            parse_mode="Markdown"
        )
        return
    bot.send_message(chat_id, buat_teks_monitoring(), parse_mode="Markdown")

def loop_laporan_berkala():
    waktu_terakhir_kirim = time.time()
    while True:
        time.sleep(5)
        if time.time() - waktu_terakhir_kirim >= INTERVAL_LAPORAN_DETIK:
            waktu_terakhir_kirim = time.time()
            if ambil_pengaturan("notif_jam_aktif", "ON") == "ON":
                chat_id_str = ambil_pengaturan("chat_id_notif", "")
                if chat_id_str:
                    if not cek_alat_online(timeout=3.0):
                        mode_setting = ambil_pengaturan("mode_aktif", "Belum diatur")
                        kirim_notif(
                            "🕐 *Laporan Monitoring Berkala (Tiap 1 Jam)*\n\n"
                            "🔴 *Status Alat: MATI / OFFLINE*\n"
                            f"⚙️ *Setting Bot:* `{mode_setting}`\n"
                            "⚠️ _ESP32 tidak merespons. Pastikan alat menyala dan terhubung Wi-Fi._"
                        )
                    else:
                        teks = buat_teks_monitoring("🕐 *Laporan Monitoring Berkala (Tiap 1 Jam)*")
                        kirim_notif(teks)
                    print(f"[NOTIF] Laporan berkala terkirim pada {datetime.now().strftime('%H:%M:%S')}")

threading.Thread(target=loop_laporan_berkala, daemon=True).start()

# --- 6. HANDLER INPUT PENGATURAN ---
def proses_input_jadwal(message):
    teks = (message.text or "").strip()

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        bot.send_message(message.chat.id, "❌ Pengaturan jadwal dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        handle_menu(message)
        return

    try:
        jam_obj = datetime.strptime(teks, "%H:%M")
        jam_valid = jam_obj.strftime("%H:%M")
    except ValueError:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ Format jam tidak valid!\nGunakan format 24 jam `JJ:MM`, contoh: `07:00`, `13:00`, atau `21:00`.\n\nKetik ulang jamnya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_jadwal)
        return

    bot.send_chat_action(message.chat.id, "typing")
    if not cek_alat_online(timeout=3.0):
        bot.send_message(
            message.chat.id,
            "❌ *Gagal menyimpan jadwal!*\nAlat IoT sedang mati atau tidak terhubung ke internet. Pengaturan tidak diubah agar tetap sinkron dengan ESP32.",
            parse_mode="Markdown",
            reply_markup=main_menu()
        )
        return

    mqtt_client.publish(TOPIC_KONTROL, f"MODE_JADWAL:{jam_valid}")
    simpan_pengaturan("mode_aktif", f"Jadwal ({jam_valid} WIB)")
    simpan_pengaturan("jadwal_jam", jam_valid)
    catat_riwayat(f"Ubah Mode: Jadwal Pukul {jam_valid} WIB")

    bot.send_message(
        message.chat.id,
        f"✅ *Jadwal berhasil disimpan!*\nSistem akan menyiram otomatis pada pukul *{jam_valid} WIB*.",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

def proses_input_suhu(message):
    teks = (message.text or "").strip()

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        bot.send_message(message.chat.id, "❌ Pengaturan batas suhu dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        handle_menu(message)
        return

    try:
        suhu = float(teks.replace(",", "."))
        if not (10 <= suhu <= 60):
            raise ValueError("Di luar rentang wajar")
        suhu_str = f"{suhu:g}"
    except ValueError:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ Input tidak valid!\nMasukkan angka suhu antara `10` sampai `60`, contoh: `28` atau `30.5`.\n\nKetik ulang angkanya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_suhu)
        return

    bot.send_chat_action(message.chat.id, "typing")
    if not cek_alat_online(timeout=3.0):
        bot.send_message(
            message.chat.id,
            "❌ *Gagal menyimpan batas suhu!*\nAlat IoT sedang mati atau tidak terhubung ke internet. Pengaturan tidak diubah agar tetap sinkron dengan ESP32.",
            parse_mode="Markdown",
            reply_markup=main_menu()
        )
        return

    mqtt_client.publish(TOPIC_KONTROL, f"MODE_SUHU:{suhu_str}")
    simpan_pengaturan("mode_aktif", f"Sensor Suhu (>= {suhu_str}°C)")
    simpan_pengaturan("batas_suhu", suhu_str)
    catat_riwayat(f"Ubah Mode: Suhu >= {suhu_str}°C")

    bot.send_message(
        message.chat.id,
        f"✅ *Batas suhu berhasil disimpan!*\nSistem akan menyiram otomatis jika suhu mencapai *{suhu_str}°C* atau lebih.",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

def proses_input_tanah(message):
    teks = (message.text or "").strip()

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        bot.send_message(message.chat.id, "❌ Pengaturan kelembapan tanah dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        handle_menu(message)
        return

    try:
        kelembapan = float(teks.replace(",", "."))
        if not (0 <= kelembapan <= 100):
            raise ValueError("Di luar rentang 0-100%")
        kelembapan_str = f"{kelembapan:g}"
    except ValueError:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ Input tidak valid!\nMasukkan angka antara `0` sampai `100`, contoh: `30` atau `40`.\n\nKetik ulang angkanya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_tanah)
        return

    bot.send_chat_action(message.chat.id, "typing")
    if not cek_alat_online(timeout=3.0):
        bot.send_message(
            message.chat.id,
            "❌ *Gagal menyimpan batas kelembapan tanah!*\nAlat IoT sedang mati atau tidak terhubung ke internet. Pengaturan tidak diubah agar tetap sinkron dengan ESP32.",
            parse_mode="Markdown",
            reply_markup=main_menu()
        )
        return

    mqtt_client.publish(TOPIC_KONTROL, f"MODE_TANAH:{kelembapan_str}")
    simpan_pengaturan("mode_aktif", f"Kelembapan Tanah (< {kelembapan_str}%)")
    simpan_pengaturan("batas_tanah", kelembapan_str)
    catat_riwayat(f"Ubah Mode: Kelembapan Tanah < {kelembapan_str}%")

    bot.send_message(
        message.chat.id,
        f"✅ *Batas kelembapan tanah berhasil disimpan!*\nSistem akan menyiram otomatis jika kelembapan tanah di bawah *{kelembapan_str}%*.",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

# --- 7. HANDLERS UTAMA ---
@bot.message_handler(commands=['start', 'stop', 'monitoring', 'status', 'notif_jam'])
def handle_commands(message):
    simpan_pengaturan("chat_id_notif", message.chat.id)
    bot.clear_step_handler_by_chat_id(message.chat.id)
    cmd = (message.text or "").split()[0].split('@')[0]

    if cmd == '/start':
        bot.send_message(
            message.chat.id,
            "Halo! Sistem Otomasi Penyiraman TaniTepat siap digunakan. Pilih menu di bawah:\n\n🔔 _Notifikasi penyiraman & laporan sensor tiap 1 jam sudah aktif untuk chat ini._",
            parse_mode="Markdown",
            reply_markup=main_menu()
        )
    elif cmd == '/stop':
        bot.send_chat_action(message.chat.id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.send_message(
                message.chat.id,
                "❌ *Gagal menghentikan pompa!*\nAlat IoT sedang mati atau tidak terhubung ke internet.",
                parse_mode="Markdown",
                reply_markup=main_menu()
            )
            return
        mqtt_client.publish(TOPIC_KONTROL, "STOP_POMPA")
        waktu = catat_riwayat("Stop Darurat (Command /stop)")
        bot.send_message(message.chat.id, f"❌ Perintah dikirim: Sistem pompa dihentikan pada {waktu}.", reply_markup=main_menu())
    elif cmd in ['/monitoring', '/status']:
        kirim_status_monitoring(message.chat.id)
    elif cmd == '/notif_jam':
        status_lama = ambil_pengaturan("notif_jam_aktif", "ON")
        status_baru = "OFF" if status_lama == "ON" else "ON"
        simpan_pengaturan("notif_jam_aktif", status_baru)
        bot.send_message(
            message.chat.id,
            f"🔔 Laporan monitoring berkala tiap 1 jam sekarang: *{status_baru}*",
            parse_mode="Markdown",
            reply_markup=main_menu()
        )

@bot.message_handler(func=lambda message: message.text in MENU_UTAMA)
def handle_menu(message):
    global waktu_siram_manual
    simpan_pengaturan("chat_id_notif", message.chat.id)
    bot.clear_step_handler_by_chat_id(message.chat.id)

    if message.text == "💦 Siram Sekarang":
        bot.send_chat_action(message.chat.id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.send_message(
                message.chat.id,
                "❌ *Gagal menyiram!*\nAlat IoT sedang mati atau tidak terhubung ke internet. Pastikan ESP32 menyala dan tersambung Wi-Fi.",
                parse_mode="Markdown"
            )
            return

        if data_sensor and data_sensor.get("water_ok") is False:
            bot.send_message(
                message.chat.id,
                "⚠️ *Gagal menyiram!*\nAir tandon sedang rendah/kosong. Isi tandon terlebih dahulu.",
                parse_mode="Markdown"
            )
            return

        waktu_siram_manual = time.time()
        mqtt_client.publish(TOPIC_KONTROL, "SIRAM_MANUAL")
        waktu = catat_riwayat("Penyiraman Manual (Telegram)")
        bot.send_message(message.chat.id, f"✅ Perintah dikirim ke kebun! Katup air dibuka pada {waktu}.")

    elif message.text == "🛑 Stop Siram":
        bot.send_chat_action(message.chat.id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.send_message(
                message.chat.id,
                "❌ *Gagal menghentikan pompa!*\nAlat IoT sedang mati atau tidak terhubung ke internet.",
                parse_mode="Markdown"
            )
            return
        mqtt_client.publish(TOPIC_KONTROL, "STOP_POMPA")
        waktu = catat_riwayat("Stop Penyiraman (Telegram)")
        bot.send_message(message.chat.id, f"❌ Perintah dikirim ke kebun! Katup air DIMATIKAN pada {waktu}.")

    elif message.text == "⚙️ Atur Sistem Penyiraman":
        bot.send_chat_action(message.chat.id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.send_message(
                message.chat.id,
                "❌ *Gagal membuka pengaturan!*\nAlat IoT sedang mati atau tidak terhubung ke internet. Pastikan ESP32 menyala agar pengaturan tersinkron.",
                parse_mode="Markdown"
            )
            return

        mode_sekarang = ambil_pengaturan("mode_aktif", "Belum diatur")
        bot.send_message(
            message.chat.id,
            f"⚙️ *Pengaturan Sistem Penyiraman*\nMode saat ini: `{mode_sekarang}`\n\nPilih metode penyiraman otomatis:",
            parse_mode="Markdown",
            reply_markup=config_menu()
        )

    elif message.text == "📊 Monitoring Sensor":
        kirim_status_monitoring(message.chat.id)

    elif message.text == "📜 Riwayat Penyiraman":
        conn = sqlite3.connect(DB_NAME, timeout=10)
        cursor = conn.cursor()
        cursor.execute("SELECT waktu, aksi FROM tb_riwayat ORDER BY id DESC LIMIT 5")
        hasil = cursor.fetchall()
        conn.close()

        if not hasil:
            bot.send_message(message.chat.id, "Belum ada riwayat penyiraman yang tercatat.")
        else:
            teks_riwayat = "📜 *5 Riwayat Penyiraman Terakhir:*\n\n"
            for baris in hasil:
                teks_riwayat += f"🕒 {baris[0]}\n💧 {baris[1]}\n\n"
            bot.send_message(message.chat.id, teks_riwayat, parse_mode="Markdown")

    elif message.text == "❓ Bantuan":
        status_notif = ambil_pengaturan("notif_jam_aktif", "ON")
        bantuan_teks = (
            "📖 *Panduan Penggunaan Bot*\n\n"
            "- *📊 Monitoring Sensor*: Mengecek suhu, kelembapan, status tandon, dan pompa secara live.\n"
            "- *💦 Siram Sekarang*: Mengirim perintah langsung ke pompa (maks 10 detik aman).\n"
            "- *🛑 Stop Siram*: Mematikan pompa air secara manual.\n"
            "- *⚙️ Atur Sistem Penyiraman*: Mengatur jadwal jam, batas suhu (°C), atau kelembapan tanah (%).\n"
            "- *📜 Riwayat Penyiraman*: Melihat log 5 aktivitas terakhir.\n"
            f"- `/notif_jam`: Matikan/nyalakan laporan sensor otomatis tiap 1 jam (Saat ini: *{status_notif}*)."
        )
        bot.send_message(message.chat.id, bantuan_teks, parse_mode="Markdown")

@bot.callback_query_handler(func=lambda call: call.data.startswith("config_"))
def handle_config(call):
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    simpan_pengaturan("chat_id_notif", chat_id)

    if call.data == "config_jadwal":
        bot.edit_message_text("⏱️ *Mode Jadwal Waktu dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(chat_id, "Masukkan jam penyiraman format 24 jam `JJ:MM` (contoh: `13:00` atau `21:00`).\n_(Ketik `batal` untuk membatalkan)_", parse_mode="Markdown")
        bot.register_next_step_handler(msg, proses_input_jadwal)

    elif call.data == "config_suhu":
        bot.edit_message_text("🌡️ *Mode Sensor Suhu dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(chat_id, "Masukkan batas suhu (°C) untuk menyalakan pompa (contoh: `30` atau `31.5`).\n_(Ketik `batal` untuk membatalkan)_", parse_mode="Markdown")
        bot.register_next_step_handler(msg, proses_input_suhu)

    elif call.data == "config_tanah":
        bot.edit_message_text("🌱 *Mode Kelembapan Tanah dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(chat_id, "Masukkan batas minimum kelembapan tanah (%) untuk menyiram (contoh: `30` atau `40`).\n_(Ketik `batal` untuk membatalkan)_", parse_mode="Markdown")
        bot.register_next_step_handler(msg, proses_input_tanah)

    elif call.data == "config_batal":
        bot.edit_message_text("❌ Pengaturan sistem dibatalkan.", chat_id=chat_id, message_id=msg_id)

print("Bot terhubung ke Database lokal (SQLite), MQTT, dan Laporan Berkala 1 Jam. Sedang berjalan...")
while True:
    try:
        bot.polling(none_stop=True, interval=1, timeout=30)
    except Exception as e:
        print(f"⚠️ Terjadi gangguan koneksi: {e}")
        print("Mencoba menghubungkan ulang dalam 5 detik...")
        time.sleep(5)