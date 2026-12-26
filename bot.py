import os
import telebot
import sqlite3
import time
import json
import threading
import paho.mqtt.client as mqtt
from telebot.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from datetime import datetime, timedelta
from dotenv import load_dotenv

# --- 1. TOKEN BOT TELEGRAM ---
load_dotenv()
TOKEN = os.getenv("TELEGRAM_TOKEN")
INTERVAL_LAPORAN_DETIK = 3600  # 3600 detik = 1 jam

bot = telebot.TeleBot(TOKEN)

NAMA_HARI = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]

# State sementara saat user input jadwal
pilihan_hari_temp = {}
input_interval_temp = {}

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
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tb_jadwal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipe TEXT,
            jam TEXT,
            hari_list TEXT,
            interval_hari INTEGER,
            tanggal_berikutnya TEXT,
            terakhir_eksekusi TEXT,
            label TEXT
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

def tambah_jadwal_db(tipe, jam, hari_list=None, interval_hari=None, tanggal_berikutnya=None, label=""):
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO tb_jadwal (tipe, jam, hari_list, interval_hari, tanggal_berikutnya, terakhir_eksekusi, label)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (tipe, jam, hari_list, interval_hari, tanggal_berikutnya, "", label))
    conn.commit()
    conn.close()

def ambil_semua_jadwal():
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute("SELECT id, tipe, jam, hari_list, interval_hari, tanggal_berikutnya, label FROM tb_jadwal ORDER BY id ASC")
    hasil = cursor.fetchall()
    conn.close()
    return hasil

def hapus_jadwal_db(jadwal_id):
    conn = sqlite3.connect(DB_NAME, timeout=10)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM tb_jadwal WHERE id = ?", (jadwal_id,))
    conn.commit()
    conn.close()

def ringkasan_jadwal_aktif():
    daftar = ambil_semua_jadwal()
    if not daftar:
        return "Belum ada jadwal"
    return f"{len(daftar)} jadwal aktif"

# --- 3. KONFIGURASI MQTT (DUA ARAH) ---
TOPIC_KONTROL = "tanitepat/kontrol"
TOPIC_DATA = "tanitepat/data"

data_sensor = None
waktu_update_sensor = None
timestamp_update_sensor = 0.0

status_pompa_terakhir = None
status_tandon_terakhir = None
event_terakhir = None
waktu_siram_manual = 0.0
waktu_siram_jadwal_vps = 0.0
label_jadwal_terakhir = ""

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
                sedang_jadwal_vps = (time.time() - waktu_siram_jadwal_vps) <= 10
                sedang_manual = (time.time() - waktu_siram_manual) <= 10

                if sedang_jadwal_vps:
                    judul = "⏰ *Penyiraman Terjadwal Dimulai!*"
                    pemicu = f"Jadwal Bot ({label_jadwal_terakhir})"
                elif sedang_manual or mode_now == "MANUAL":
                    judul = "💦 *Pompa Kebun Aktif (Manual)*"
                    pemicu = "Perintah Manual Telegram"
                elif mode_now == "JADWAL":
                    judul = "⏰ *Penyiraman Terjadwal Dimulai!*"
                    pemicu = f"Jadwal ESP32 ({mode_setting})"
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
        InlineKeyboardButton("⏱️ Kelola Jadwal (Hari / Interval / Tanggal)", callback_data="config_jadwal"),
        InlineKeyboardButton("🌡️ Berdasarkan Suhu (Input °C)", callback_data="config_suhu"),
        InlineKeyboardButton("🌱 Berdasarkan Kelembapan Tanah (%)", callback_data="config_tanah"),
        InlineKeyboardButton("❌ Batal", callback_data="config_batal")
    )
    return markup

def jadwal_menu():
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        InlineKeyboardButton("🔁 Tambah Interval Hari (misal tiap 3 hari)", callback_data="jadwal_interval"),
        InlineKeyboardButton("📆 Tambah Pilih Hari (Senin - Minggu)", callback_data="jadwal_hari"),
        InlineKeyboardButton("📅 Tambah Tanggal Spesifik", callback_data="jadwal_tanggal"),
        InlineKeyboardButton("📋 Lihat & Hapus Jadwal Aktif", callback_data="jadwal_daftar"),
        InlineKeyboardButton("⬅️ Kembali", callback_data="jadwal_kembali")
    )
    return markup

def buat_keyboard_pilih_hari(hari_terpilih):
    markup = InlineKeyboardMarkup(row_width=4)
    tombol_hari = []
    for idx, nama in enumerate(NAMA_HARI):
        tanda = f"✅ {nama}" if idx in hari_terpilih else nama
        tombol_hari.append(InlineKeyboardButton(tanda, callback_data=f"hari_toggle_{idx}"))
    markup.add(*tombol_hari[:4])
    markup.add(*tombol_hari[4:])
    markup.add(
        InlineKeyboardButton("➡️ Lanjut Isi Jam", callback_data="hari_lanjut"),
        InlineKeyboardButton("❌ Batal", callback_data="hari_batal")
    )
    return markup

def buat_tampilan_daftar_jadwal():
    daftar = ambil_semua_jadwal()
    if not daftar:
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("⬅️ Kembali ke Menu Jadwal", callback_data="config_jadwal"))
        return "📋 *Daftar Jadwal Penyiraman*\n\nBelum ada jadwal yang tersimpan.", markup

    teks = "📋 *Daftar Jadwal Penyiraman Aktif:*\n\n"
    markup = InlineKeyboardMarkup(row_width=1)
    for row in daftar:
        j_id, tipe, jam, hari_list, interval_hari, tgl_next, label = row
        info_next = ""
        if tipe in ("INTERVAL", "TANGGAL") and tgl_next:
            try:
                tgl_fmt = datetime.strptime(tgl_next, "%Y-%m-%d").strftime("%d-%m-%Y")
                info_next = f"\n   ↳ Berikutnya: `{tgl_fmt} {jam} WIB`"
            except ValueError:
                pass
        teks += f"• *#{j_id}* — {label}{info_next}\n"
        markup.add(InlineKeyboardButton(f"🗑️ Hapus #{j_id} ({label})", callback_data=f"jadwal_hapus_{j_id}"))

    markup.add(InlineKeyboardButton("⬅️ Kembali ke Menu Jadwal", callback_data="config_jadwal"))
    return teks, markup

# --- 5. FUNGSI MONITORING, PING ONLINE, & SCHEDULER VPS ---
def buat_teks_monitoring(judul="📊 *Status Monitoring TaniTepat*"):
    mode_setting = ambil_pengaturan("mode_aktif", "Belum diatur")
    info_jadwal = ringkasan_jadwal_aktif()

    if data_sensor is None:
        return (
            f"{judul}\n\n"
            f"⚙️ *Setting Sensor:* `{mode_setting}`\n"
            f"📅 *Jadwal Bot:* `{info_jadwal}`\n\n"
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
        f"🎯 *Target Sensor:* `{mode_setting}`\n"
        f"📅 *Jadwal Bot:* `{info_jadwal}`\n\n"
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
        info_jadwal = ringkasan_jadwal_aktif()
        bot.send_message(
            chat_id,
            "🔴 *Status Monitoring TaniTepat: ALAT IoT MATI / OFFLINE*\n\n"
            f"⚙️ *Setting Sensor:* `{mode_setting}`\n"
            f"📅 *Jadwal Bot:* `{info_jadwal}`\n"
            "⚠️ _ESP32 tidak merespons. Pastikan alat menyala dan terhubung Wi-Fi._",
            parse_mode="Markdown"
        )
        return
    bot.send_message(chat_id, buat_teks_monitoring(), parse_mode="Markdown")

def eksekusi_jadwal_vps(label):
    global waktu_siram_jadwal_vps, label_jadwal_terakhir

    if not cek_alat_online(timeout=3.0):
        catat_riwayat(f"Jadwal Gagal - Alat Offline ({label})")
        kirim_notif(
            "❌ *Penyiraman Terjadwal Gagal!*\n"
            f"📅 Jadwal: `{label}`\n"
            "⚠️ Alat IoT sedang mati/offline saat waktu penyiraman tiba."
        )
        return

    if data_sensor and data_sensor.get("water_ok") is False:
        catat_riwayat(f"Jadwal Gagal - Tandon Kosong ({label})")
        kirim_notif(
            "⚠️ *Penyiraman Terjadwal Dibatalkan!*\n"
            f"📅 Jadwal: `{label}`\n"
            "🚰 Air tandon sedang rendah/kosong. Isi tandon terlebih dahulu."
        )
        return

    waktu_siram_jadwal_vps = time.time()
    label_jadwal_terakhir = label
    mqtt_client.publish(TOPIC_KONTROL, "SIRAM_MANUAL")
    catat_riwayat(f"Penyiraman Jadwal ({label})")
    print(f"[SCHEDULER] Menjalankan jadwal: {label}")

def loop_scheduler_jadwal():
    while True:
        time.sleep(15)
        try:
            sekarang = datetime.now()
            tgl_now = sekarang.strftime("%Y-%m-%d")
            jam_now = sekarang.strftime("%H:%M")
            menit_now = sekarang.strftime("%Y-%m-%d %H:%M")
            hari_now = str(sekarang.weekday())

            conn = sqlite3.connect(DB_NAME, timeout=10)
            cursor = conn.cursor()
            cursor.execute("SELECT id, tipe, jam, hari_list, interval_hari, tanggal_berikutnya, terakhir_eksekusi, label FROM tb_jadwal")
            semua_jadwal = cursor.fetchall()

            jadwal_untuk_jalan = []

            for row in semua_jadwal:
                j_id, tipe, jam, hari_list, interval_hari, tgl_next, terakhir_eks, label = row

                if terakhir_eks == menit_now:
                    continue

                # Jika interval sempat terlewat (misal VPS restart), majukan tanggalnya
                if tipe == "INTERVAL" and tgl_next and tgl_next < tgl_now:
                    tgl_dt = datetime.strptime(tgl_next, "%Y-%m-%d").date()
                    while tgl_dt < sekarang.date():
                        tgl_dt += timedelta(days=interval_hari)
                    tgl_next = tgl_dt.strftime("%Y-%m-%d")
                    cursor.execute("UPDATE tb_jadwal SET tanggal_berikutnya = ? WHERE id = ?", (tgl_next, j_id))

                # Bersihkan jadwal tanggal spesifik yang sudah terlewat
                if tipe == "TANGGAL" and tgl_next and (tgl_next < tgl_now or (tgl_next == tgl_now and jam < jam_now)):
                    cursor.execute("DELETE FROM tb_jadwal WHERE id = ?", (j_id,))
                    continue

                cocok = False
                if tipe == "HARI":
                    daftar_hari = (hari_list or "").split(",")
                    if hari_now in daftar_hari and jam == jam_now:
                        cocok = True
                elif tipe == "INTERVAL":
                    if tgl_next == tgl_now and jam == jam_now:
                        cocok = True
                elif tipe == "TANGGAL":
                    if tgl_next == tgl_now and jam == jam_now:
                        cocok = True

                if cocok:
                    if tipe == "TANGGAL":
                        cursor.execute("DELETE FROM tb_jadwal WHERE id = ?", (j_id,))
                    elif tipe == "INTERVAL":
                        tgl_berikut = (sekarang.date() + timedelta(days=interval_hari)).strftime("%Y-%m-%d")
                        cursor.execute(
                            "UPDATE tb_jadwal SET terakhir_eksekusi = ?, tanggal_berikutnya = ? WHERE id = ?",
                            (menit_now, tgl_berikut, j_id)
                        )
                    else:
                        cursor.execute("UPDATE tb_jadwal SET terakhir_eksekusi = ? WHERE id = ?", (menit_now, j_id))

                    jadwal_untuk_jalan.append(label)

            conn.commit()
            conn.close()

            for label in jadwal_untuk_jalan:
                eksekusi_jadwal_vps(label)

        except Exception as e:
            print(f"[SCHEDULER] Error pengecekan jadwal: {e}")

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
                        info_jadwal = ringkasan_jadwal_aktif()
                        kirim_notif(
                            "🕐 *Laporan Monitoring Berkala (Tiap 1 Jam)*\n\n"
                            "🔴 *Status Alat: MATI / OFFLINE*\n"
                            f"⚙️ *Setting Sensor:* `{mode_setting}`\n"
                            f"📅 *Jadwal Bot:* `{info_jadwal}`\n"
                            "⚠️ _ESP32 tidak merespons. Pastikan alat menyala dan terhubung Wi-Fi._"
                        )
                    else:
                        teks = buat_teks_monitoring("🕐 *Laporan Monitoring Berkala (Tiap 1 Jam)*")
                        kirim_notif(teks)
                    print(f"[NOTIF] Laporan berkala terkirim pada {datetime.now().strftime('%H:%M:%S')}")

threading.Thread(target=loop_scheduler_jadwal, daemon=True).start()
threading.Thread(target=loop_laporan_berkala, daemon=True).start()

# --- 6. HANDLER INPUT PENGATURAN ---
def proses_input_interval_hari(message):
    teks = (message.text or "").strip()
    chat_id = message.chat.id

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        bot.send_message(chat_id, "❌ Penambahan jadwal interval dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        handle_menu(message)
        return

    try:
        hari = int(teks)
        if not (1 <= hari <= 30):
            raise ValueError("Di luar rentang")
    except ValueError:
        msg = bot.send_message(
            chat_id,
            "⚠️ Masukkan angka bulat antara `1` sampai `30` hari (contoh: `3` untuk 3 hari sekali).\n\nKetik ulang angkanya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_interval_hari)
        return

    input_interval_temp[chat_id] = hari
    msg = bot.send_message(
        chat_id,
        f"🔁 Interval dipilih: *Tiap {hari} hari sekali*.\n\nSekarang masukkan jam penyiraman format 24 jam `JJ:MM` (contoh: `07:00` atau `16:30`):",
        parse_mode="Markdown"
    )
    bot.register_next_step_handler(msg, proses_input_interval_jam)

def proses_input_interval_jam(message):
    teks = (message.text or "").strip()
    chat_id = message.chat.id

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        input_interval_temp.pop(chat_id, None)
        bot.send_message(chat_id, "❌ Penambahan jadwal interval dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        input_interval_temp.pop(chat_id, None)
        handle_menu(message)
        return

    try:
        jam_obj = datetime.strptime(teks, "%H:%M")
        jam_valid = jam_obj.strftime("%H:%M")
    except ValueError:
        msg = bot.send_message(
            chat_id,
            "⚠️ Format jam tidak valid! Gunakan `JJ:MM`, contoh: `07:00` atau `17:30`.\n\nKetik ulang jamnya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_interval_jam)
        return

    interval = input_interval_temp.pop(chat_id, 1)
    sekarang = datetime.now()
    if jam_valid > sekarang.strftime("%H:%M"):
        tgl_pertama = sekarang.date()
    else:
        tgl_pertama = sekarang.date() + timedelta(days=1)

    tgl_db = tgl_pertama.strftime("%Y-%m-%d")
    tgl_tampil = tgl_pertama.strftime("%d-%m-%Y")
    label = f"Tiap {interval} hari jam {jam_valid}"

    tambah_jadwal_db("INTERVAL", jam_valid, interval_hari=interval, tanggal_berikutnya=tgl_db, label=label)
    catat_riwayat(f"Tambah Jadwal: {label}")

    bot.send_message(
        chat_id,
        f"✅ *Jadwal interval berhasil ditambahkan!*\n"
        f"🔁 Pola: *{label} WIB*\n"
        f"📅 Mulai penyiraman pertama: `{tgl_tampil} {jam_valid} WIB` (lalu berulang tiap {interval} hari).",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

def proses_input_jam_pilih_hari(message):
    teks = (message.text or "").strip()
    chat_id = message.chat.id

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        pilihan_hari_temp.pop(chat_id, None)
        bot.send_message(chat_id, "❌ Penambahan jadwal hari dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        pilihan_hari_temp.pop(chat_id, None)
        handle_menu(message)
        return

    try:
        jam_obj = datetime.strptime(teks, "%H:%M")
        jam_valid = jam_obj.strftime("%H:%M")
    except ValueError:
        msg = bot.send_message(
            chat_id,
            "⚠️ Format jam tidak valid! Gunakan `JJ:MM`, contoh: `07:00` atau `16:00`.\n\nKetik ulang jamnya (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_jam_pilih_hari)
        return

    hari_set = sorted(pilihan_hari_temp.pop(chat_id, set()))
    if not hari_set:
        bot.send_message(chat_id, "⚠️ Pilihan hari kosong, silakan ulangi dari menu pengaturan.", reply_markup=main_menu())
        return

    hari_str = ",".join(str(i) for i in hari_set)
    nama_terpilih = ", ".join(NAMA_HARI[i] for i in hari_set)
    label = f"{nama_terpilih} jam {jam_valid}"

    tambah_jadwal_db("HARI", jam_valid, hari_list=hari_str, label=label)
    catat_riwayat(f"Tambah Jadwal: {label}")

    bot.send_message(
        chat_id,
        f"✅ *Jadwal mingguan berhasil ditambahkan!*\n"
        f"📆 Hari: *{nama_terpilih}*\n"
        f"🕒 Pukul: *{jam_valid} WIB*",
        parse_mode="Markdown",
        reply_markup=main_menu()
    )

def proses_input_tanggal(message):
    teks = (message.text or "").strip()
    chat_id = message.chat.id

    if teks.lower().split('@')[0] in ['/stop', 'batal']:
        bot.send_message(chat_id, "❌ Penambahan jadwal tanggal dibatalkan.", reply_markup=main_menu())
        return
    if teks in MENU_UTAMA:
        handle_menu(message)
        return

    try:
        dt_target = datetime.strptime(teks, "%d-%m-%Y %H:%M")
    except ValueError:
        msg = bot.send_message(
            chat_id,
            "⚠️ Format tidak valid!\nGunakan format `DD-MM-YYYY JJ:MM`, contoh: `29-12-2026 07:00`.\n\nKetik ulang (atau ketik `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_tanggal)
        return

    if dt_target <= datetime.now():
        msg = bot.send_message(
            chat_id,
            "⚠️ Waktu tersebut sudah terlewat!\nMasukkan tanggal & jam di masa depan (contoh: `29-12-2026 07:00`), atau ketik `batal`:",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_tanggal)
        return

    tgl_db = dt_target.strftime("%Y-%m-%d")
    jam_valid = dt_target.strftime("%H:%M")
    tgl_tampil = dt_target.strftime("%d-%m-%Y")
    label = f"Tgl {tgl_tampil} jam {jam_valid}"

    tambah_jadwal_db("TANGGAL", jam_valid, tanggal_berikutnya=tgl_db, label=label)
    catat_riwayat(f"Tambah Jadwal: {label}")

    bot.send_message(
        chat_id,
        f"✅ *Jadwal tanggal spesifik berhasil ditambahkan!*\n"
        f"📅 Waktu eksekusi: *{tgl_tampil} pukul {jam_valid} WIB*\n"
        "_(Jadwal ini otomatis terhapus setelah selesai dijalankan)_.",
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
        mode_sekarang = ambil_pengaturan("mode_aktif", "Belum diatur")
        info_jadwal = ringkasan_jadwal_aktif()
        bot.send_message(
            message.chat.id,
            f"⚙️ *Pengaturan Sistem Penyiraman*\n"
            f"🎯 Target Sensor: `{mode_sekarang}`\n"
            f"📅 Jadwal Bot: `{info_jadwal}`\n\n"
            "Pilih metode penyiraman otomatis:",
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
            "- *💦 Siram Sekarang*: Mengirim perintah langsung ke pompa.\n"
            "- *🛑 Stop Siram*: Mematikan pompa air secara manual.\n"
            "- *⚙️ Atur Sistem Penyiraman*: Mengatur multi-jadwal (interval hari, pilih hari, tanggal spesifik), batas suhu (°C), atau kelembapan tanah (%).\n"
            "- *📜 Riwayat Penyiraman*: Melihat log 5 aktivitas terakhir.\n"
            f"- `/notif_jam`: Matikan/nyalakan laporan sensor otomatis tiap 1 jam (Saat ini: *{status_notif}*)."
        )
        bot.send_message(message.chat.id, bantuan_teks, parse_mode="Markdown")

@bot.callback_query_handler(func=lambda call: call.data.startswith(("config_", "jadwal_", "hari_")))
def handle_callbacks(call):
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    simpan_pengaturan("chat_id_notif", chat_id)
    bot.clear_step_handler_by_chat_id(chat_id)

    # --- Menu Pengaturan Utama ---
    if call.data == "config_jadwal":
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            f"⏱️ *Kelola Multi-Jadwal Penyiraman*\nStatus saat ini: `{ringkasan_jadwal_aktif()}`\n\nPilih tipe jadwal yang ingin diatur:",
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="Markdown",
            reply_markup=jadwal_menu()
        )

    elif call.data == "config_suhu":
        bot.answer_callback_query(call.id)
        bot.send_chat_action(chat_id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.edit_message_text(
                "❌ *Gagal membuka pengaturan suhu!*\nAlat IoT sedang mati/offline. Pastikan ESP32 menyala agar batas suhu tersinkron.",
                chat_id=chat_id,
                message_id=msg_id,
                parse_mode="Markdown"
            )
            return
        bot.edit_message_text("🌡️ *Mode Sensor Suhu dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(chat_id, "Masukkan batas suhu (°C) untuk menyalakan pompa (contoh: `30` atau `31.5`).\n_(Ketik `batal` untuk membatalkan)_", parse_mode="Markdown")
        bot.register_next_step_handler(msg, proses_input_suhu)

    elif call.data == "config_tanah":
        bot.answer_callback_query(call.id)
        bot.send_chat_action(chat_id, "typing")
        if not cek_alat_online(timeout=3.0):
            bot.edit_message_text(
                "❌ *Gagal membuka pengaturan tanah!*\nAlat IoT sedang mati/offline. Pastikan ESP32 menyala agar batas kelembapan tersinkron.",
                chat_id=chat_id,
                message_id=msg_id,
                parse_mode="Markdown"
            )
            return
        bot.edit_message_text("🌱 *Mode Kelembapan Tanah dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(chat_id, "Masukkan batas minimum kelembapan tanah (%) untuk menyiram (contoh: `30` atau `40`).\n_(Ketik `batal` untuk membatalkan)_", parse_mode="Markdown")
        bot.register_next_step_handler(msg, proses_input_tanah)

    elif call.data == "config_batal":
        bot.answer_callback_query(call.id)
        bot.edit_message_text("❌ Pengaturan sistem dibatalkan.", chat_id=chat_id, message_id=msg_id)

    # --- Submenu Kelola Jadwal ---
    elif call.data == "jadwal_interval":
        bot.answer_callback_query(call.id)
        bot.edit_message_text("🔁 *Tambah Jadwal Interval Hari dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(
            chat_id,
            "Berapa hari sekali tanaman disiram?\nKetik angka `1` sampai `30` (contoh: ketik `3` untuk *3 hari sekali*, atau `batal`):",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_interval_hari)

    elif call.data == "jadwal_hari":
        bot.answer_callback_query(call.id)
        pilihan_hari_temp[chat_id] = set()
        bot.edit_message_text(
            "📆 *Pilih Hari Penyiraman*\nKetuk hari yang diinginkan (bisa lebih dari satu), lalu tekan *Lanjut Isi Jam*:",
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="Markdown",
            reply_markup=buat_keyboard_pilih_hari(pilihan_hari_temp[chat_id])
        )

    elif call.data == "jadwal_tanggal":
        bot.answer_callback_query(call.id)
        bot.edit_message_text("📅 *Tambah Jadwal Tanggal Spesifik dipilih.*", chat_id=chat_id, message_id=msg_id, parse_mode="Markdown")
        msg = bot.send_message(
            chat_id,
            "Masukkan tanggal & jam format `DD-MM-YYYY JJ:MM`\nContoh: `29-12-2026 07:00`\n_(Ketik `batal` untuk membatalkan)_",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_tanggal)

    elif call.data == "jadwal_daftar":
        bot.answer_callback_query(call.id)
        teks, markup = buat_tampilan_daftar_jadwal()
        bot.edit_message_text(teks, chat_id=chat_id, message_id=msg_id, parse_mode="Markdown", reply_markup=markup)

    elif call.data.startswith("jadwal_hapus_"):
        jadwal_id = int(call.data.replace("jadwal_hapus_", ""))
        hapus_jadwal_db(jadwal_id)
        catat_riwayat(f"Hapus Jadwal #{jadwal_id}")
        bot.answer_callback_query(call.id, f"Jadwal #{jadwal_id} dihapus.")
        teks, markup = buat_tampilan_daftar_jadwal()
        bot.edit_message_text(teks, chat_id=chat_id, message_id=msg_id, parse_mode="Markdown", reply_markup=markup)

    elif call.data == "jadwal_kembali":
        bot.answer_callback_query(call.id)
        mode_sekarang = ambil_pengaturan("mode_aktif", "Belum diatur")
        bot.edit_message_text(
            f"⚙️ *Pengaturan Sistem Penyiraman*\n"
            f"🎯 Target Sensor: `{mode_sekarang}`\n"
            f"📅 Jadwal Bot: `{ringkasan_jadwal_aktif()}`\n\n"
            "Pilih metode penyiraman otomatis:",
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="Markdown",
            reply_markup=config_menu()
        )

    # --- Toggle Pilih Hari (Senin - Minggu) ---
    elif call.data.startswith("hari_toggle_"):
        idx = int(call.data.replace("hari_toggle_", ""))
        hari_set = pilihan_hari_temp.setdefault(chat_id, set())
        if idx in hari_set:
            hari_set.remove(idx)
        else:
            hari_set.add(idx)
        bot.answer_callback_query(call.id)
        bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg_id, reply_markup=buat_keyboard_pilih_hari(hari_set))

    elif call.data == "hari_lanjut":
        hari_set = sorted(pilihan_hari_temp.get(chat_id, set()))
        if not hari_set:
            bot.answer_callback_query(call.id, "Pilih minimal 1 hari dulu!", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        nama_terpilih = ", ".join(NAMA_HARI[i] for i in hari_set)
        bot.edit_message_text(
            f"📆 *Hari dipilih:* `{nama_terpilih}`",
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="Markdown"
        )
        msg = bot.send_message(
            chat_id,
            f"Sekarang masukkan jam penyiraman untuk hari *{nama_terpilih}* (format 24 jam `JJ:MM`, contoh: `07:00` atau `16:30`).\n_(Ketik `batal` untuk membatalkan)_",
            parse_mode="Markdown"
        )
        bot.register_next_step_handler(msg, proses_input_jam_pilih_hari)

    elif call.data == "hari_batal":
        pilihan_hari_temp.pop(chat_id, None)
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            f"⏱️ *Kelola Multi-Jadwal Penyiraman*\nStatus saat ini: `{ringkasan_jadwal_aktif()}`\n\nPilih tipe jadwal yang ingin diatur:",
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="Markdown",
            reply_markup=jadwal_menu()
        )

print("Bot terhubung ke SQLite (Multi-Jadwal), MQTT, dan Laporan Berkala 1 Jam. Sedang berjalan...")
while True:
    try:
        bot.polling(none_stop=True, interval=1, timeout=30)
    except Exception as e:
        print(f"⚠️ Terjadi gangguan koneksi: {e}")
        print("Mencoba menghubungkan ulang dalam 5 detik...")
        time.sleep(5)