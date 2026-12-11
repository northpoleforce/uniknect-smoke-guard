# smoke_guard_engine.py - 老年听损友好烟感降频守夜人 SQLite WAL 引擎、WAV 录音重组与服务端高精度频谱复核

import array
import base64
import json
import math
import os
import re
import sqlite3
import struct
import sys
import threading
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
MP_SG_DIR = os.path.abspath(os.path.join(SERVER_DIR, "..", "micropython", "smoke_guard"))
if MP_SG_DIR not in sys.path:
    sys.path.insert(0, MP_SG_DIR)

import sg_config
import sg_dsp
import sg_sensors


NFPA72_SCIENCE_BRIEF = {
    "standard": "NFPA 72 Section 18.4.6 & ISO 8201 / ANSI S3.41",
    "target_wakeup_hz": 520,
    "target_waveform": "520 Hz 低频方波（含 1560/2600/3640 Hz 奇次谐波）",
    "cadence": "ISO 8201 Temporal-3：0.5s 响 / 0.5s 停 × 3 + 1.5s 停（4.0s 周期）",
    "legacy_alarm_hz": 3100,
    "research_source": "Fire Protection Research Foundation (FPRF) · Dr. Dorothy Bruck & Ian Thomas (Victoria University, 2007-2010)",
    "waking_rate_3100hz_30s_pct": 56,
    "waking_rate_520hz_30s_pct": 92,
    "waking_rate_3100hz_180s_pct": 84,
    "waking_rate_520hz_180s_pct": 100,
    "effectiveness_multiplier": "4–12×",
    "presbycusis_curve_db": [
        {"hz": 250, "normal": 5, "age65": 12, "age75": 18},
        {"hz": 520, "normal": 5, "age65": 14, "age75": 22},
        {"hz": 1000, "normal": 6, "age65": 18, "age75": 28},
        {"hz": 2000, "normal": 8, "age65": 32, "age75": 46},
        {"hz": 3100, "normal": 10, "age65": 48, "age75": 64},
        {"hz": 4000, "normal": 12, "age65": 58, "age75": 74},
    ],
}


def _safe_id(raw):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "evt"))
    return cleaned[:72] or "evt"


def compute_detailed_wav_profile(wav_bytes):
    """
    云端对真实 8kHz / 16-bit WAV 录音进行独立复核分析：
    - 调用与 STM32 完全同源的 sg_dsp.analyze_wav_bytes()
    - 额外计算 20 频点高分辨率频谱（260Hz ~ 3800Hz）与 80 点峰值波形包络，供 Web Canvas 呈现。
    """
    dsp_res = sg_dsp.analyze_wav_bytes(wav_bytes)
    if len(wav_bytes) <= 44 or wav_bytes[:4] != b"RIFF":
        return {
            "dsp": dsp_res,
            "detailed_spectrum": [],
            "waveform_80": [],
            "duration_ms": 0,
            "sample_rate": 8000,
        }

    sr = 8000
    try:
        wav_sr = struct.unpack("<I", wav_bytes[24:28])[0]
        if 4000 <= wav_sr <= 48000:
            sr = wav_sr
    except Exception:
        pass

    pcm = wav_bytes[44:]
    n_samples = len(pcm) // 2
    if n_samples < 80:
        return {
            "dsp": dsp_res,
            "detailed_spectrum": [],
            "waveform_80": [],
            "duration_ms": 0,
            "sample_rate": sr,
        }

    samples = array.array("h", pcm[: n_samples * 2])
    duration_ms = int(round(1000.0 * n_samples / float(sr)))

    # 80 点峰值波形包络（0..100）
    bins = 80
    step = max(1, n_samples // bins)
    waveform_80 = []
    for b in range(bins):
        s0 = b * step
        s1 = min(n_samples, s0 + step)
        if s0 >= n_samples:
            waveform_80.append(0)
            continue
        pk = 0
        for idx in range(s0, s1):
            v = abs(samples[idx])
            if v > pk:
                pk = v
        waveform_80.append(int(min(100, round((pk / 22000.0) * 100.0))))

    # 在能量最强的 160ms 窗口计算 20 频点 Goertzel 细致频谱
    win_n = min(320, n_samples)
    best_pos = 0
    best_e = -1.0
    stride = max(160, n_samples // 24)
    for pos in range(0, max(1, n_samples - win_n), stride):
        e = 0.0
        for idx in range(pos, pos + win_n, 4):
            v = float(samples[idx])
            e += v * v
        if e > best_e:
            best_e = e
            best_pos = pos

    seg = [float(samples[best_pos + i]) for i in range(win_n)]
    mean_v = sum(seg) / float(win_n)
    seg = [x - mean_v for x in seg]
    tot_e = sum(x * x for x in seg) + 1.0

    freq_grid = [
        260, 400, 520, 680, 850, 1000, 1250, 1560, 1800, 2000,
        2250, 2500, 2750, 2900, 3000, 3100, 3200, 3350, 3550, 3750,
    ]
    detailed = []
    two_pi = 2.0 * math.pi
    for f in freq_grid:
        if f >= sr * 0.49:
            continue
        coeff = 2.0 * math.cos(two_pi * float(f) / float(sr))
        s1 = 0.0
        s2 = 0.0
        for x in seg:
            s0 = x + coeff * s1 - s2
            s2 = s1
            s1 = s0
        p = max(0.0, s1 * s1 + s2 * s2 - coeff * s1 * s2)
        ratio = min(1.0, (2.0 * p) / (win_n * tot_e))
        detailed.append({"hz": f, "pct": round(ratio * 100.0, 1)})

    return {
        "dsp": dsp_res,
        "detailed_spectrum": detailed,
        "waveform_80": waveform_80,
        "duration_ms": duration_ms,
        "sample_rate": sr,
    }


class SmokeGuardStore:
    """SQLite WAL 持久化引擎 + WAV 录音分块重组器 + 参考音频生成器。"""

    def __init__(self, db_path, evidence_dir=None):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        if evidence_dir is None:
            evidence_dir = os.path.join(os.path.dirname(self.db_path), "evidence")
        self.evidence_dir = os.path.abspath(evidence_dir)
        os.makedirs(self.evidence_dir, exist_ok=True)

        self._lock = threading.Lock()
        self._chunk_buffers = {}
        self._ref_wavs = {}
        self._init_db()
        self._build_reference_wavs()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS devices (
                        device_id TEXT PRIMARY KEY,
                        home_name TEXT,
                        room_label TEXT,
                        elder_name TEXT,
                        firmware_version TEXT,
                        state TEXT DEFAULT 'MONITOR',
                        last_seen REAL DEFAULT 0,
                        rsrp REAL,
                        sinr REAL,
                        ip_addr TEXT,
                        active_broker TEXT,
                        audio_backend TEXT,
                        audio_free_bytes INTEGER DEFAULT 0,
                        temp_c REAL,
                        humidity_rh REAL,
                        temp_baseline_c REAL,
                        temp_delta_c REAL DEFAULT 0,
                        light_v REAL,
                        flicker_vpp REAL DEFAULT 0,
                        is_dark INTEGER DEFAULT 0,
                        tilt_deg REAL DEFAULT 0,
                        displaced_alert INTEGER DEFAULT 0,
                        voltage_v REAL DEFAULT 3.3,
                        listen_count INTEGER DEFAULT 0,
                        false_alarms_blocked INTEGER DEFAULT 0,
                        alarms_triggered INTEGER DEFAULT 0,
                        queue_size INTEGER DEFAULT 0,
                        mem_free INTEGER DEFAULT 0,
                        active_event_id TEXT,
                        capabilities_json TEXT DEFAULT '{}',
                        config_json TEXT DEFAULT '{}',
                        last_acoustic_json TEXT DEFAULT '{}',
                        is_demo INTEGER DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS incidents (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        event_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        trigger_source TEXT,
                        severity TEXT DEFAULT 'normal',
                        status TEXT DEFAULT 'active',
                        confidence INTEGER DEFAULT 0,
                        peak_freq_hz INTEGER DEFAULT 0,
                        cadence_type TEXT DEFAULT 'ambient',
                        wakeup_freq_hz INTEGER DEFAULT 520,
                        reasons_json TEXT DEFAULT '[]',
                        acoustic_json TEXT DEFAULT '{}',
                        env_json TEXT DEFAULT '{}',
                        wav_file TEXT DEFAULT '',
                        wav_bytes INTEGER DEFAULT 0,
                        ack_by TEXT DEFAULT '',
                        ack_note TEXT DEFAULT '',
                        ack_ts REAL DEFAULT 0,
                        created_ts REAL NOT NULL,
                        UNIQUE(device_id, event_id)
                    );

                    CREATE TABLE IF NOT EXISTS call_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        event_id TEXT,
                        action TEXT NOT NULL,
                        seq INTEGER DEFAULT 0,
                        name TEXT DEFAULT '',
                        phone TEXT DEFAULT '',
                        role TEXT DEFAULT '',
                        mode TEXT DEFAULT '',
                        ok INTEGER DEFAULT 0,
                        detail TEXT DEFAULT '',
                        created_ts REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS evidence_files (
                        event_id TEXT PRIMARY KEY,
                        device_id TEXT NOT NULL,
                        sample_type TEXT DEFAULT 'alarm_evidence',
                        wav_file TEXT NOT NULL,
                        wav_bytes INTEGER DEFAULT 0,
                        duration_ms INTEGER DEFAULT 0,
                        peak_freq_hz INTEGER DEFAULT 0,
                        cadence_type TEXT DEFAULT 'ambient',
                        confidence INTEGER DEFAULT 0,
                        spectrum_json TEXT DEFAULT '[]',
                        waveform_json TEXT DEFAULT '[]',
                        dsp_json TEXT DEFAULT '{}',
                        created_ts REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS telemetry_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        temp_c REAL,
                        humidity_rh REAL,
                        light_v REAL,
                        flicker_vpp REAL DEFAULT 0,
                        rms_peak INTEGER DEFAULT 0,
                        peak_freq_hz INTEGER DEFAULT 0,
                        confidence INTEGER DEFAULT 0,
                        state TEXT DEFAULT 'MONITOR',
                        created_ts REAL NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_inc_dev_ts ON incidents(device_id, created_ts DESC);
                    CREATE INDEX IF NOT EXISTS idx_call_dev_ts ON call_logs(device_id, created_ts DESC);
                    CREATE INDEX IF NOT EXISTS idx_ev_dev_ts ON evidence_files(device_id, created_ts DESC);
                    CREATE INDEX IF NOT EXISTS idx_tel_dev_ts ON telemetry_history(device_id, created_ts DESC);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _build_reference_wavs(self):
        # 1. 标准 NFPA 72 520Hz 低频方波 T-3（4.0s 完整周期）
        tmp_520 = os.path.join(self.evidence_dir, "_ref_520hz.wav")
        sg_dsp.generate_520hz_t3_wav_file(lambda p, m: open(p, "wb"), tmp_520, freq_hz=520)
        with open(tmp_520, "rb") as f:
            self._ref_wavs["520hz"] = f.read()
        # 2. 传统 3100Hz 高频纯音 T-3（4.0s 完整周期，可用于听感对比或靠近开发板 MIC1 实机触发！）
        self._ref_wavs["3100hz"] = sg_dsp.generate_synthetic_wav_bytes(
            kind="t3_3100", freq_hz=3100, duration_s=4.0, tone_amp=19000, noise_amp=80
        )
        # 3. 模拟厨房炒菜/电视宽带噪声（演示 Goertzel 抗误报拦截）
        self._ref_wavs["kitchen"] = sg_dsp.generate_synthetic_wav_bytes(
            kind="kitchen_noise", duration_s=2.8, noise_amp=350
        )

    def get_reference_wav(self, name):
        return self._ref_wavs.get(str(name).lower())

    def upsert_heartbeat(self, device_id, data, is_demo=False):
        recv_now = time.time()
        now = float(data.get("ts") or recv_now)
        if now < 1700000000 or abs(now - recv_now) > 3600:
            now = recv_now
        caps = {
            "tone_520_ready": bool(data.get("tone_520_ready", True)),
            "audio_ready": bool(data.get("audio_ready", True)),
            "voice_ready": bool(data.get("voice_ready", True)),
            "sms_ready": bool(data.get("sms_ready", False)),
            "has_aht": bool(data.get("has_aht", True)),
            "has_imu": bool(data.get("has_imu", True)),
            "has_ldr": bool(data.get("has_ldr", True)),
        }
        last_ac = data.get("last_acoustic")
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT config_json, is_demo FROM devices WHERE device_id=?", (device_id,)).fetchone()
                cfg_json = row["config_json"] if row and row["config_json"] else json.dumps(
                    sg_config.merge_config({"device_id": device_id}), ensure_ascii=False
                )
                demo_flag = 1 if is_demo else (0 if row is None else (0 if not is_demo else int(row["is_demo"])))
                conn.execute(
                    """
                    INSERT INTO devices (
                        device_id, home_name, room_label, elder_name, firmware_version, state, last_seen,
                        rsrp, sinr, ip_addr, active_broker, audio_backend, audio_free_bytes,
                        temp_c, humidity_rh, temp_baseline_c, temp_delta_c, light_v, flicker_vpp,
                        is_dark, tilt_deg, displaced_alert, voltage_v, listen_count,
                        false_alarms_blocked, alarms_triggered, queue_size, mem_free, active_event_id,
                        capabilities_json, config_json, last_acoustic_json, is_demo
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id) DO UPDATE SET
                        home_name=COALESCE(excluded.home_name, devices.home_name),
                        room_label=COALESCE(excluded.room_label, devices.room_label),
                        elder_name=COALESCE(excluded.elder_name, devices.elder_name),
                        firmware_version=COALESCE(excluded.firmware_version, devices.firmware_version),
                        state=excluded.state,
                        last_seen=excluded.last_seen,
                        rsrp=COALESCE(excluded.rsrp, devices.rsrp),
                        sinr=COALESCE(excluded.sinr, devices.sinr),
                        ip_addr=COALESCE(excluded.ip_addr, devices.ip_addr),
                        active_broker=COALESCE(excluded.active_broker, devices.active_broker),
                        audio_backend=COALESCE(excluded.audio_backend, devices.audio_backend),
                        audio_free_bytes=excluded.audio_free_bytes,
                        temp_c=COALESCE(excluded.temp_c, devices.temp_c),
                        humidity_rh=COALESCE(excluded.humidity_rh, devices.humidity_rh),
                        temp_baseline_c=COALESCE(excluded.temp_baseline_c, devices.temp_baseline_c),
                        temp_delta_c=excluded.temp_delta_c,
                        light_v=COALESCE(excluded.light_v, devices.light_v),
                        flicker_vpp=excluded.flicker_vpp,
                        is_dark=excluded.is_dark,
                        tilt_deg=excluded.tilt_deg,
                        displaced_alert=excluded.displaced_alert,
                        voltage_v=excluded.voltage_v,
                        listen_count=excluded.listen_count,
                        false_alarms_blocked=excluded.false_alarms_blocked,
                        alarms_triggered=excluded.alarms_triggered,
                        queue_size=excluded.queue_size,
                        mem_free=excluded.mem_free,
                        active_event_id=excluded.active_event_id,
                        capabilities_json=excluded.capabilities_json,
                        last_acoustic_json=CASE WHEN excluded.last_acoustic_json != '{}' THEN excluded.last_acoustic_json ELSE devices.last_acoustic_json END,
                        is_demo=excluded.is_demo
                    """,
                    (
                        device_id,
                        data.get("home_name") or sg_config.DEFAULT_CONFIG["home_name"],
                        data.get("room_label") or sg_config.DEFAULT_CONFIG["room_label"],
                        data.get("elder_name") or sg_config.DEFAULT_CONFIG["elder_name"],
                        data.get("firmware_version") or "sg-1.0.0",
                        data.get("state") or sg_config.STATE_MONITOR,
                        now,
                        data.get("rsrp"),
                        data.get("sinr"),
                        data.get("ip_addr") or "",
                        data.get("active_broker") or "",
                        data.get("audio_backend") or "UFS",
                        int(data.get("audio_free_bytes") or 0),
                        data.get("temp_c"),
                        data.get("humidity_rh"),
                        data.get("temp_baseline_c"),
                        float(data.get("temp_delta_c") or 0.0),
                        data.get("light_v"),
                        float(data.get("flicker_vpp") or 0.0),
                        1 if data.get("is_dark") else 0,
                        float(data.get("tilt_deg") or 0.0),
                        1 if data.get("displaced_alert") else 0,
                        float(data.get("voltage_v") or 3.3),
                        int(data.get("listen_count") or 0),
                        int(data.get("false_alarms_blocked") or 0),
                        int(data.get("alarms_triggered") or 0),
                        int(data.get("queue_size") or 0),
                        int(data.get("mem_free") or 0),
                        data.get("active_event_id") or "",
                        json.dumps(caps, ensure_ascii=False),
                        cfg_json,
                        json.dumps(last_ac, ensure_ascii=False) if isinstance(last_ac, dict) else "{}",
                        demo_flag,
                    ),
                )
                rms_pk = int((last_ac or {}).get("rms_peak") or 0) if isinstance(last_ac, dict) else 0
                pk_hz = int((last_ac or {}).get("peak_freq_hz") or 0) if isinstance(last_ac, dict) else 0
                conn.execute(
                    """
                    INSERT INTO telemetry_history (device_id, temp_c, humidity_rh, light_v, flicker_vpp, rms_peak, peak_freq_hz, confidence, state, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        data.get("temp_c"),
                        data.get("humidity_rh"),
                        data.get("light_v"),
                        float(data.get("flicker_vpp") or 0.0),
                        rms_pk,
                        pk_hz,
                        0,
                        data.get("state") or sg_config.STATE_MONITOR,
                        now,
                    ),
                )
                # 仅保留最近 160 条历史趋势
                conn.execute(
                    """
                    DELETE FROM telemetry_history WHERE device_id=? AND id NOT IN (
                        SELECT id FROM telemetry_history WHERE device_id=? ORDER BY id DESC LIMIT 160
                    )
                    """,
                    (device_id, device_id),
                )
                conn.commit()
            finally:
                conn.close()

    def record_state_change(self, device_id, data):
        to_state = str(data.get("to_state") or sg_config.STATE_MONITOR)
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE devices SET state=?, last_seen=?, active_event_id=COALESCE(?, active_event_id) WHERE device_id=?",
                    (to_state, now, data.get("event_id"), device_id),
                )
                conn.commit()
            finally:
                conn.close()

    def record_alarm(self, device_id, data):
        recv_now = time.time()
        now = float(data.get("ts") or recv_now)
        if now < 1700000000 or abs(now - recv_now) > 3600:
            now = recv_now
        event_id = str(data.get("event_id") or ("%s_%d" % (device_id, int(now))))
        acoustic = data.get("acoustic") if isinstance(data.get("acoustic"), dict) else {}
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        reasons = data.get("reasons") if isinstance(data.get("reasons"), list) else []
        severity = str(data.get("severity") or "high")
        confidence = int(data.get("confidence") or 0)
        ev_type = str(data.get("type") or "smoke_alarm_translated")
        status = "active" if ev_type in ("smoke_alarm_translated", "device_displaced") else "sample"

        with self._lock:
            conn = self._connect()
            try:
                # 若设备尚未注册，先初始化记录
                exists = conn.execute("SELECT 1 FROM devices WHERE device_id=?", (device_id,)).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO devices (device_id, home_name, room_label, elder_name, state, last_seen, config_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            device_id,
                            data.get("home_name") or sg_config.DEFAULT_CONFIG["home_name"],
                            data.get("room_label") or sg_config.DEFAULT_CONFIG["room_label"],
                            data.get("elder_name") or sg_config.DEFAULT_CONFIG["elder_name"],
                            sg_config.STATE_ALARM_TRANSLATE if status == "active" else sg_config.STATE_MONITOR,
                            now,
                            json.dumps(sg_config.merge_config({"device_id": device_id}), ensure_ascii=False),
                        ),
                    )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO incidents (
                        device_id, event_id, event_type, trigger_source, severity, status,
                        confidence, peak_freq_hz, cadence_type, wakeup_freq_hz,
                        reasons_json, acoustic_json, env_json, created_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        event_id,
                        ev_type,
                        str(data.get("trigger_source") or "goertzel_auto"),
                        severity,
                        status,
                        confidence,
                        int(acoustic.get("peak_freq_hz") or 0),
                        str(acoustic.get("cadence_type") or "ambient"),
                        int(data.get("wakeup_freq_hz") or 520),
                        json.dumps(reasons, ensure_ascii=False),
                        json.dumps(acoustic, ensure_ascii=False),
                        json.dumps(env, ensure_ascii=False),
                        now,
                    ),
                )
                inserted = cur.rowcount > 0
                if ev_type == "smoke_alarm_translated":
                    conn.execute(
                        """
                        UPDATE devices SET state=?, active_event_id=?, last_seen=?,
                            temp_c=COALESCE(?, temp_c), humidity_rh=COALESCE(?, humidity_rh),
                            light_v=COALESCE(?, light_v), flicker_vpp=COALESCE(?, flicker_vpp),
                            last_acoustic_json=?, alarms_triggered=alarms_triggered + ?
                        WHERE device_id=?
                        """,
                        (
                            sg_config.STATE_ALARM_TRANSLATE,
                            event_id,
                            now,
                            env.get("temp_c"),
                            env.get("humidity_rh"),
                            env.get("light_v"),
                            env.get("flicker_vpp"),
                            json.dumps(acoustic, ensure_ascii=False),
                            1 if inserted else 0,
                            device_id,
                        ),
                    )
                # 同步插入短信联动流水
                sms_records = data.get("sms_records") if isinstance(data.get("sms_records"), list) else []
                if inserted and sms_records:
                    for idx, rec in enumerate(sms_records):
                        conn.execute(
                            """
                            INSERT INTO call_logs (device_id, event_id, action, seq, name, phone, role, mode, ok, detail, created_ts)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                device_id,
                                event_id,
                                str(rec.get("action") or "sms_alert"),
                                idx + 1,
                                str(rec.get("name") or ""),
                                str(rec.get("phone") or ""),
                                str(rec.get("role") or ""),
                                str(rec.get("mode") or "mqtt_mirror"),
                                1 if rec.get("ok") else 0,
                                str(rec.get("text") or ""),
                                now,
                            ),
                        )
                conn.execute(
                    """
                    INSERT INTO telemetry_history (device_id, temp_c, humidity_rh, light_v, flicker_vpp, rms_peak, peak_freq_hz, confidence, state, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        env.get("temp_c"),
                        env.get("humidity_rh"),
                        env.get("light_v"),
                        float(env.get("flicker_vpp") or 0.0),
                        int(acoustic.get("rms_peak") or 0),
                        int(acoustic.get("peak_freq_hz") or 0),
                        confidence,
                        sg_config.STATE_ALARM_TRANSLATE if ev_type == "smoke_alarm_translated" else sg_config.STATE_MONITOR,
                        now,
                    ),
                )
                conn.commit()
                return inserted
            finally:
                conn.close()

    def record_acoustic_sample(self, device_id, data):
        sample_type = str(data.get("sample_type") or "remote_listen")
        acoustic = data.get("acoustic") if isinstance(data.get("acoustic"), dict) else {}
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        verdict = data.get("verdict") if isinstance(data.get("verdict"), dict) else {}
        event_id = str(data.get("event_id") or ("%s_ac_%d" % (device_id, int(time.time()))))
        recv_now = time.time()
        now = float(data.get("ts") or recv_now)
        if now < 1700000000 or abs(now - recv_now) > 3600:
            now = recv_now

        status = "rejected_noise" if sample_type == "noise_rejected" else ("verify" if sample_type == "verify_suspicious" else "sample")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO incidents (
                        device_id, event_id, event_type, trigger_source, severity, status,
                        confidence, peak_freq_hz, cadence_type, wakeup_freq_hz,
                        reasons_json, acoustic_json, env_json, created_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        event_id,
                        sample_type,
                        sample_type,
                        str(verdict.get("severity") or "normal"),
                        status,
                        int(verdict.get("confidence") or 0),
                        int(acoustic.get("peak_freq_hz") or 0),
                        str(acoustic.get("cadence_type") or "ambient"),
                        520,
                        json.dumps(verdict.get("reasons") or [], ensure_ascii=False),
                        json.dumps(acoustic, ensure_ascii=False),
                        json.dumps(env, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute(
                    """
                    UPDATE devices SET last_seen=?, last_acoustic_json=?,
                        false_alarms_blocked=false_alarms_blocked + ?
                    WHERE device_id=?
                    """,
                    (now, json.dumps(acoustic, ensure_ascii=False), 1 if sample_type == "noise_rejected" else 0, device_id),
                )
                conn.commit()
            finally:
                conn.close()

    def record_ack(self, device_id, data):
        recv_now = time.time()
        now = float(data.get("ts") or recv_now)
        if now < 1700000000 or abs(now - recv_now) > 3600:
            now = recv_now
        event_id = str(data.get("event_id") or "")
        by = str(data.get("by") or "family_web")
        note = str(data.get("note") or "已确认老人安全并静音")
        with self._lock:
            conn = self._connect()
            try:
                if event_id:
                    conn.execute(
                        "UPDATE incidents SET status='acked', ack_by=?, ack_note=?, ack_ts=? WHERE device_id=? AND event_id=?",
                        (by, note, now, device_id, event_id),
                    )
                else:
                    conn.execute(
                        "UPDATE incidents SET status='acked', ack_by=?, ack_note=?, ack_ts=? WHERE device_id=? AND status='active'",
                        (by, note, now, device_id),
                    )
                conn.execute(
                    "UPDATE devices SET state=?, active_event_id='', last_seen=? WHERE device_id=?",
                    (sg_config.STATE_ACK_MUTED, now, device_id),
                )
                conn.commit()
            finally:
                conn.close()

    def record_call_log(self, device_id, data):
        recv_now = time.time()
        now = float(data.get("ts") or recv_now)
        if now < 1700000000 or abs(now - recv_now) > 3600:
            now = recv_now
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO call_logs (device_id, event_id, action, seq, name, phone, role, mode, ok, detail, created_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        str(data.get("event_id") or ""),
                        str(data.get("action") or "dial_attempt"),
                        int(data.get("seq") or 0),
                        str(data.get("name") or ""),
                        str(data.get("phone") or ""),
                        str(data.get("role") or ""),
                        str(data.get("mode") or ""),
                        1 if data.get("ok") else 0,
                        str(data.get("detail") or data.get("text") or ""),
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def ingest_audio_chunk(self, device_id, data):
        """接收 STM32 经 4G MQTT 分块流式上传的 WAV 证据片段，齐包后落盘并做独立频谱复核。"""
        event_id = str(data.get("event_id") or "").strip()
        if not event_id:
            return {"complete": False, "error": "missing_event_id"}
        seq = int(data.get("seq", -1))
        total = int(data.get("total", 0))
        b64 = data.get("b64", "")
        if seq < 0 or total <= 0 or total > 256 or not b64:
            return {"complete": False, "error": "invalid_chunk"}
        try:
            raw = base64.b64decode(b64)
        except Exception:
            return {"complete": False, "error": "bad_base64"}

        key = (device_id, event_id)
        assembled = None
        meta = {}
        with self._lock:
            # 清理超过 180 秒的过期半包
            now = time.time()
            stale = [k for k, v in self._chunk_buffers.items() if now - v["updated"] > 180]
            for k in stale:
                self._chunk_buffers.pop(k, None)

            buf = self._chunk_buffers.get(key)
            if buf is None or buf["total"] != total:
                buf = {"total": total, "chunks": {}, "meta": {}, "updated": now}
                self._chunk_buffers[key] = buf
            buf["chunks"][seq] = raw
            buf["updated"] = now
            if isinstance(data.get("meta"), dict):
                buf["meta"].update(data["meta"])

            if len(buf["chunks"]) >= total:
                parts = []
                ok_all = True
                for i in range(total):
                    if i not in buf["chunks"]:
                        ok_all = False
                        break
                    parts.append(buf["chunks"][i])
                if ok_all:
                    assembled = b"".join(parts)
                    meta = dict(buf["meta"])
                    self._chunk_buffers.pop(key, None)

        if assembled is not None:
            rec = self.ingest_wav_bytes(
                device_id=device_id,
                event_id=event_id,
                wav_bytes=assembled,
                sample_type=str(meta.get("sample_type") or "alarm_evidence"),
                meta=meta,
            )
            return {"complete": True, "evidence": rec}
        return {"complete": False, "received_seq": seq, "total": total}

    def ingest_wav_bytes(self, device_id, event_id, wav_bytes, sample_type="alarm_evidence", meta=None):
        """落盘真实 WAV 现场录音文件，运行服务端高分辨率频谱与 Goertzel 复核，并回写数据库。"""
        safe_ev = _safe_id(event_id)
        fname = safe_ev + ".wav"
        fpath = os.path.join(self.evidence_dir, fname)
        with open(fpath, "wb") as f:
            f.write(wav_bytes)

        profile = compute_detailed_wav_profile(wav_bytes)
        dsp = profile["dsp"]
        meta = meta or {}
        confidence = int(meta.get("confidence") if meta.get("confidence") is not None else dsp.get("acoustic_score", 0))
        peak_hz = int(dsp.get("peak_freq_hz") or meta.get("peak_freq_hz") or 0)
        cadence = str(dsp.get("cadence_type") or meta.get("cadence_type") or "ambient")
        now = time.time()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO evidence_files (
                        event_id, device_id, sample_type, wav_file, wav_bytes, duration_ms,
                        peak_freq_hz, cadence_type, confidence, spectrum_json, waveform_json, dsp_json, created_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        wav_file=excluded.wav_file,
                        wav_bytes=excluded.wav_bytes,
                        duration_ms=excluded.duration_ms,
                        peak_freq_hz=excluded.peak_freq_hz,
                        cadence_type=excluded.cadence_type,
                        confidence=excluded.confidence,
                        spectrum_json=excluded.spectrum_json,
                        waveform_json=excluded.waveform_json,
                        dsp_json=excluded.dsp_json,
                        created_ts=excluded.created_ts
                    """,
                    (
                        event_id,
                        device_id,
                        sample_type,
                        fname,
                        len(wav_bytes),
                        profile["duration_ms"],
                        peak_hz,
                        cadence,
                        confidence,
                        json.dumps(profile["detailed_spectrum"], ensure_ascii=False),
                        json.dumps(profile["waveform_80"], ensure_ascii=False),
                        json.dumps(dsp, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE incidents SET wav_file=?, wav_bytes=? WHERE device_id=? AND event_id=?",
                    (fname, len(wav_bytes), device_id, event_id),
                )
                conn.commit()
            finally:
                conn.close()

        return {
            "event_id": event_id,
            "device_id": device_id,
            "sample_type": sample_type,
            "wav_file": fname,
            "wav_bytes": len(wav_bytes),
            "duration_ms": profile["duration_ms"],
            "peak_freq_hz": peak_hz,
            "cadence_type": cadence,
            "confidence": confidence,
            "detailed_spectrum": profile["detailed_spectrum"],
            "waveform_80": profile["waveform_80"],
            "dsp": dsp,
        }

    def get_evidence_wav_path(self, event_id):
        safe = _safe_id(event_id)
        if safe.endswith(".wav"):
            safe = safe[:-4]
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT wav_file FROM evidence_files WHERE event_id=? OR wav_file=?",
                    (event_id, safe + ".wav"),
                ).fetchone()
            finally:
                conn.close()
        if row and row["wav_file"]:
            p = os.path.join(self.evidence_dir, os.path.basename(row["wav_file"]))
            if os.path.isfile(p):
                return p
        p2 = os.path.join(self.evidence_dir, safe + ".wav")
        return p2 if os.path.isfile(p2) else None

    def update_device_config(self, device_id, patch):
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT config_json FROM devices WHERE device_id=?", (device_id,)).fetchone()
                cur = json.loads(row["config_json"]) if (row and row["config_json"]) else {}
                merged = sg_config.merge_config(cur, patch)
                merged["device_id"] = device_id
                conn.execute(
                    """
                    UPDATE devices SET config_json=?, home_name=?, room_label=?, elder_name=?
                    WHERE device_id=?
                    """,
                    (
                        json.dumps(merged, ensure_ascii=False),
                        merged["home_name"],
                        merged["room_label"],
                        merged["elder_name"],
                        device_id,
                    ),
                )
                conn.commit()
                return merged
            finally:
                conn.close()

    def seed_demo_data(self):
        """植入一台演示守夜人（含真实 3.1kHz 烟感与炒菜误报过滤 WAV 录音文件），绝不覆盖实机数据。"""
        demo_id = "demo_elder_room_01"
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT 1 FROM devices WHERE device_id=?", (demo_id,)).fetchone()
            finally:
                conn.close()
        if existing:
            return

        now = time.time()
        demo_hb = {
            "device_id": demo_id,
            "home_name": "梧桐社区3栋2单元402（演示样板）",
            "room_label": "张爷爷主卧床头 · 距传统烟感 0.7m",
            "elder_name": "张爷爷（78岁·高频听损）",
            "firmware_version": "sg-1.0.0",
            "state": sg_config.STATE_MONITOR,
            "rsrp": -84,
            "sinr": 16.5,
            "ip_addr": "10.209.24.162",
            "active_broker": "broker.emqx.io:1883",
            "audio_backend": "UFS",
            "audio_free_bytes": 502400,
            "temp_c": 23.8,
            "humidity_rh": 48.2,
            "temp_baseline_c": 23.6,
            "temp_delta_c": 0.2,
            "light_v": 2.68,
            "flicker_vpp": 0.03,
            "is_dark": True,
            "tilt_deg": 1.2,
            "displaced_alert": False,
            "voltage_v": 3.30,
            "listen_count": 312,
            "false_alarms_blocked": 14,
            "alarms_triggered": 1,
            "queue_size": 0,
            "mem_free": 91240,
            "tone_520_ready": True,
            "audio_ready": True,
            "voice_ready": True,
            "sms_ready": True,
            "has_aht": True,
            "has_imu": True,
            "has_ldr": True,
            "ts": now,
        }
        self.upsert_heartbeat(demo_id, demo_hb, is_demo=True)

        # 生成 2 段真实 WAV 证据：1) 厨房炒菜+电视噪声拦截；2) 3.1kHz T-3 烟感触发降频演练
        noise_wav = sg_dsp.generate_synthetic_wav_bytes(kind="kitchen_noise", duration_s=2.8)
        noise_dsp = sg_dsp.analyze_wav_bytes(noise_wav)
        noise_ev = demo_id + "_noise_001"
        self.record_acoustic_sample(demo_id, {
            "event_id": noise_ev,
            "sample_type": "noise_rejected",
            "acoustic": noise_dsp,
            "env": {"temp_c": 24.1, "humidity_rh": 51.0, "temp_delta_c": 0.3, "light_v": 1.25, "flicker_vpp": 0.04},
            "verdict": {
                "confidence": 12,
                "severity": "normal",
                "reasons": ["厨房炒菜宽带噪声与 1.0kHz 电视人声已被 Goertzel 带外抑制拦截（SNR < 0 dB）"],
            },
            "ts": now - 1800,
        })
        self.ingest_wav_bytes(demo_id, noise_ev, noise_wav, sample_type="noise_rejected", meta={"confidence": 12})

        fire_wav = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=3100, duration_s=2.8, tone_amp=16500)
        fire_dsp = sg_dsp.analyze_wav_bytes(fire_wav)
        fire_env = {
            "temp_c": 26.4,
            "humidity_rh": 44.5,
            "temp_baseline_c": 23.6,
            "temp_delta_c": 2.8,
            "thermal_alert": True,
            "light_v": 1.82,
            "flicker_vpp": 0.34,
            "flame_flicker_alert": True,
            "is_dark": True,
        }
        fire_ev = demo_id + "_drill_001"
        self.record_alarm(demo_id, {
            "event_id": fire_ev,
            "home_name": demo_hb["home_name"],
            "room_label": demo_hb["room_label"],
            "elder_name": demo_hb["elder_name"],
            "type": "smoke_alarm_translated",
            "trigger_source": "demo_drill",
            "severity": "critical",
            "confidence": 96,
            "reasons": [
                "检测到 3100Hz 标准 ISO 8201 T-3 烟感脉冲节拍（3 脉冲，0.5s 响/0.5s 停）",
                "AHT20 监测异常温升（26.4°C，ΔT=+2.8°C）",
                "GL5528 捕捉暗室火光闪烁（Vpp=0.34V）",
                "已立刻本地播放 NFPA 72 520Hz 低频方波唤醒音与中文逃生指引",
            ],
            "acoustic": fire_dsp,
            "env": fire_env,
            "wakeup_freq_hz": 520,
            "sms_records": [
                {"name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人", "mode": "cellular_sms", "ok": True, "text": "【烟感降频守夜人紧急警报】梧桐社区3栋402检测到3100Hz烟感，已启动520Hz低频唤醒！"},
                {"name": "小区24小时消控室", "phone": "13800001002", "role": "物业安保值班", "mode": "cellular_sms", "ok": True, "text": "【烟感降频守夜人紧急警报】3栋2单元402烟感触发，请联动核查。"},
            ],
            "ts": now - 600,
        })
        self.ingest_wav_bytes(demo_id, fire_ev, fire_wav, sample_type="alarm_evidence", meta={"confidence": 96})
        self.record_call_log(demo_id, {
            "event_id": fire_ev, "action": "dial_attempt", "seq": 1,
            "name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人",
            "mode": "cellular_volte", "ok": True, "detail": "脱离断电宽带直接 4G VoLTE 呼出，振铃 6 秒接通", "ts": now - 595,
        })
        self.record_call_log(demo_id, {
            "event_id": fire_ev, "action": "callback_answered", "seq": 2,
            "name": "张女士（女儿）", "phone": "13800001001", "role": "家属回拨免提",
            "mode": "auto_answer_intercom", "ok": True, "detail": "家属回拨响铃 2 声自动接通免提对讲，隔空喊醒老人", "ts": now - 560,
        })
        self.record_ack(demo_id, {"event_id": fire_ev, "by": "elder_button", "note": "演练验证：老人听见 520Hz 唤醒音后按下确认安全键", "ts": now - 540})
        # 恢复演示设备至 MONITOR 状态
        self.upsert_heartbeat(demo_id, dict(demo_hb, last_acoustic=fire_dsp, ts=now), is_demo=True)

    def get_snapshot(self, selected_device_id=None):
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                dev_rows = conn.execute(
                    "SELECT * FROM devices ORDER BY is_demo ASC, last_seen DESC"
                ).fetchall()
                devices = []
                for r in dev_rows:
                    d = dict(r)
                    d["online"] = bool(d["is_demo"]) or ((now - float(d["last_seen"] or 0)) <= 120.0)
                    d["capabilities"] = json.loads(d.pop("capabilities_json") or "{}")
                    d["config"] = json.loads(d.pop("config_json") or "{}")
                    d["last_acoustic"] = json.loads(d.pop("last_acoustic_json") or "{}")
                    devices.append(d)

                active_dev = None
                if selected_device_id:
                    for d in devices:
                        if d["device_id"] == selected_device_id:
                            active_dev = d
                            break
                if active_dev is None and devices:
                    active_dev = devices[0]

                dev_id = active_dev["device_id"] if active_dev else ""
                inc_rows = conn.execute(
                    "SELECT * FROM incidents WHERE device_id=? ORDER BY created_ts DESC LIMIT 30",
                    (dev_id,),
                ).fetchall() if dev_id else []
                incidents = []
                for r in inc_rows:
                    item = dict(r)
                    item["reasons"] = json.loads(item.pop("reasons_json") or "[]")
                    item["acoustic"] = json.loads(item.pop("acoustic_json") or "{}")
                    item["env"] = json.loads(item.pop("env_json") or "{}")
                    incidents.append(item)

                call_rows = conn.execute(
                    "SELECT * FROM call_logs WHERE device_id=? ORDER BY created_ts DESC LIMIT 40",
                    (dev_id,),
                ).fetchall() if dev_id else []
                call_logs = [dict(r) for r in call_rows]

                ev_rows = conn.execute(
                    "SELECT * FROM evidence_files WHERE device_id=? ORDER BY created_ts DESC LIMIT 20",
                    (dev_id,),
                ).fetchall() if dev_id else []
                evidences = []
                for r in ev_rows:
                    item = dict(r)
                    item["detailed_spectrum"] = json.loads(item.pop("spectrum_json") or "[]")
                    item["waveform_80"] = json.loads(item.pop("waveform_json") or "[]")
                    item["dsp"] = json.loads(item.pop("dsp_json") or "{}")
                    evidences.append(item)

                tel_rows = conn.execute(
                    "SELECT * FROM telemetry_history WHERE device_id=? ORDER BY id DESC LIMIT 48",
                    (dev_id,),
                ).fetchall() if dev_id else []
                telemetry = [dict(r) for r in reversed(tel_rows)]

                totals = {
                    "devices_total": len(devices),
                    "devices_online": sum(1 for d in devices if d["online"]),
                    "active_alarms": sum(1 for i in incidents if i["status"] == "active"),
                    "evidence_count": len(evidences),
                    "false_alarms_blocked": int((active_dev or {}).get("false_alarms_blocked") or 0),
                    "listen_count": int((active_dev or {}).get("listen_count") or 0),
                }
            finally:
                conn.close()

        return {
            "ok": True,
            "server_ts": now,
            "nfpa72": NFPA72_SCIENCE_BRIEF,
            "totals": totals,
            "devices": devices,
            "active_device": active_dev,
            "incidents": incidents,
            "call_logs": call_logs,
            "evidences": evidences,
            "telemetry": telemetry,
        }
