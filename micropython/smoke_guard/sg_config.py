# sg_config.py - 烟感降频守夜人配置、状态机常量与安全边界校验

STATE_MONITOR = "MONITOR"
STATE_VERIFY = "VERIFY"
STATE_ALARM_TRANSLATE = "ALARM_TRANSLATE"
STATE_IN_CALL = "IN_CALL"
STATE_ACK_MUTED = "ACK_MUTED"
STATE_SELF_TEST = "SELF_TEST"

ALL_STATES = (
    STATE_MONITOR,
    STATE_VERIFY,
    STATE_ALARM_TRANSLATE,
    STATE_IN_CALL,
    STATE_ACK_MUTED,
    STATE_SELF_TEST,
)

DEFAULT_CONTACTS = [
    {"name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人"},
    {"name": "小区24小时消控室", "phone": "13800001002", "role": "物业安保值班"},
    {"name": "社区网格员李师傅", "phone": "13800001003", "role": "社区独居帮扶"},
]

DEFAULT_CONFIG = {
    "device_id": "smoke_guard_01",
    "home_name": "梧桐社区3栋2单元402",
    "room_label": "张爷爷主卧床头（距顶置烟感 0.8m）",
    "elder_name": "张爷爷",
    "firmware_version": "sg-1.0.0",
    # 声学采样与 STM32 Goertzel 检测参数（8kHz 奈奎斯特 4kHz 完整覆盖 3.1kHz 烟感基频）
    "sample_rate_hz": 8000,
    "listen_window_ms": 2800,
    "listen_interval_ms": 9000,
    "continuous_listen": False,
    "target_freqs_hz": [2960, 3100, 3240],
    "reject_freqs_hz": [1000, 2000],
    "min_rms": 260,
    "min_tone_ratio": 0.40,
    "min_snr_db": 8.5,
    "t3_on_min_ms": 240,
    "t3_on_max_ms": 880,
    "t3_off_min_ms": 180,
    "t3_off_max_ms": 1950,
    "alarm_confidence_threshold": 68,
    "verify_confidence_threshold": 44,
    # AHT20 温升 + GL5528 火光闪烁 + LIS2DH12 移位防呆参数
    "temp_rise_c": 2.0,
    "temp_high_c": 46.0,
    "flame_flicker_vpp": 0.22,
    "light_drop_v": 0.45,
    "dark_threshold_v": 2.35,
    "bright_threshold_v": 2.05,
    "tilt_alarm_deg": 40.0,
    "enable_displacement_guard": True,
    # NFPA 72 520Hz 低频方波降频唤醒 + 中文慢速大音量逃生指引
    "wakeup_freq_hz": 520,
    "wakeup_speaker_vol": 5,
    "normal_speaker_vol": 4,
    "wakeup_tts_vol": 95,
    "wakeup_tts_speed": 44,
    "wakeup_cycles_max": 12,
    "escape_tts_text": "警报！检测到烟雾报警！请立刻起床！用湿毛巾捂住口鼻，弯腰低姿离开房间，不要坐电梯！已通知家人！",
    # 外接失聪辅具引脚（严格使用 STM32 原生引脚名，规避 D8/PD8 串口冲突）
    "ext_shaker_pin": "PE13",
    "ext_escape_light_pin": "PC3",
    "drill_hold_ms": 2000,
    # 4G 网络、双 Broker MQTT 与现场 WAV 录音证据上传（开源默认公共测试 Broker，自建请改为主机 IP/域名）
    "broker": "broker.emqx.io",
    "mqtt_port": 1883,
    "fallback_broker": "test.mosquitto.org",
    "fallback_port": 1883,
    "topic_prefix": "uniknect/smoke_guard",
    "heartbeat_interval_s": 30,
    "upload_wav_evidence": True,
    "wav_chunk_bytes": 960,
    "http_upload_url": "",
    # 脱离断电宽带 4G 语音来电 / 短信 / 家属回拨免提
    "contacts": DEFAULT_CONTACTS,
    "enable_voice_call": True,
    "enable_sms": True,
    "call_ring_timeout_s": 22,
    "auto_answer_enabled": True,
    "auto_answer_rings": 2,
    "auto_answer_whitelist_only": False,
}


def _clamp(val, lo, hi, default):
    try:
        v = float(val)
    except Exception:
        return default
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def _clamp_int(val, lo, hi, default):
    try:
        v = int(float(val))
    except Exception:
        return default
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def _clean_text(val, default, max_len=140):
    if val is None:
        return default
    s = str(val).strip()
    if not s:
        return default
    return s[:max_len]


def _sanitize_contacts(raw):
    if not isinstance(raw, list):
        return [dict(c) for c in DEFAULT_CONTACTS]
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        phone = str(item.get("phone", "")).strip()
        digits = "".join(ch for ch in phone if ch in "+0123456789-")
        if len(digits) < 3:
            continue
        out.append({
            "name": _clean_text(item.get("name"), "紧急联系人", 32),
            "phone": digits[:24],
            "role": _clean_text(item.get("role"), "家属", 24),
        })
        if len(out) >= 5:
            break
    return out if out else [dict(c) for c in DEFAULT_CONTACTS]


def merge_config(base, overrides=None):
    cfg = {}
    for k, v in DEFAULT_CONFIG.items():
        if isinstance(v, list):
            cfg[k] = [dict(x) if isinstance(x, dict) else x for x in v]
        else:
            cfg[k] = v
    if isinstance(base, dict):
        for k, v in base.items():
            if k in DEFAULT_CONFIG:
                cfg[k] = v
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if k in DEFAULT_CONFIG:
                cfg[k] = v

    cfg["device_id"] = _clean_text(cfg.get("device_id"), DEFAULT_CONFIG["device_id"], 48)
    cfg["home_name"] = _clean_text(cfg.get("home_name"), DEFAULT_CONFIG["home_name"], 64)
    cfg["room_label"] = _clean_text(cfg.get("room_label"), DEFAULT_CONFIG["room_label"], 64)
    cfg["elder_name"] = _clean_text(cfg.get("elder_name"), DEFAULT_CONFIG["elder_name"], 24)
    cfg["escape_tts_text"] = _clean_text(cfg.get("escape_tts_text"), DEFAULT_CONFIG["escape_tts_text"], 180)
    cfg["broker"] = _clean_text(cfg.get("broker"), DEFAULT_CONFIG["broker"], 96)
    cfg["fallback_broker"] = _clean_text(cfg.get("fallback_broker"), DEFAULT_CONFIG["fallback_broker"], 96)
    cfg["topic_prefix"] = _clean_text(cfg.get("topic_prefix"), DEFAULT_CONFIG["topic_prefix"], 64).rstrip("/")

    cfg["sample_rate_hz"] = 8000
    cfg["listen_window_ms"] = _clamp_int(cfg.get("listen_window_ms"), 1500, 4500, 2800)
    cfg["listen_interval_ms"] = _clamp_int(cfg.get("listen_interval_ms"), 2000, 60000, 9000)
    cfg["continuous_listen"] = bool(cfg.get("continuous_listen", False))
    cfg["min_rms"] = _clamp_int(cfg.get("min_rms"), 60, 4000, 260)
    cfg["min_tone_ratio"] = round(_clamp(cfg.get("min_tone_ratio"), 0.20, 0.90, 0.40), 3)
    cfg["min_snr_db"] = round(_clamp(cfg.get("min_snr_db"), 3.0, 25.0, 8.5), 2)
    cfg["t3_on_min_ms"] = _clamp_int(cfg.get("t3_on_min_ms"), 120, 600, 240)
    cfg["t3_on_max_ms"] = _clamp_int(cfg.get("t3_on_max_ms"), 550, 1400, 880)
    cfg["t3_off_min_ms"] = _clamp_int(cfg.get("t3_off_min_ms"), 120, 500, 180)
    cfg["t3_off_max_ms"] = _clamp_int(cfg.get("t3_off_max_ms"), 800, 2500, 1950)
    cfg["alarm_confidence_threshold"] = _clamp_int(cfg.get("alarm_confidence_threshold"), 45, 95, 68)
    cfg["verify_confidence_threshold"] = _clamp_int(cfg.get("verify_confidence_threshold"), 25, 80, 44)

    cfg["temp_rise_c"] = round(_clamp(cfg.get("temp_rise_c"), 0.8, 15.0, 2.0), 2)
    cfg["temp_high_c"] = round(_clamp(cfg.get("temp_high_c"), 32.0, 75.0, 46.0), 1)
    cfg["flame_flicker_vpp"] = round(_clamp(cfg.get("flame_flicker_vpp"), 0.08, 1.5, 0.22), 3)
    cfg["light_drop_v"] = round(_clamp(cfg.get("light_drop_v"), 0.15, 2.0, 0.45), 3)
    cfg["dark_threshold_v"] = round(_clamp(cfg.get("dark_threshold_v"), 1.0, 3.1, 2.35), 2)
    cfg["bright_threshold_v"] = round(_clamp(cfg.get("bright_threshold_v"), 0.5, 2.9, 2.05), 2)
    if cfg["bright_threshold_v"] >= cfg["dark_threshold_v"]:
        cfg["bright_threshold_v"] = round(cfg["dark_threshold_v"] - 0.25, 2)
    cfg["tilt_alarm_deg"] = round(_clamp(cfg.get("tilt_alarm_deg"), 15.0, 80.0, 40.0), 1)
    cfg["enable_displacement_guard"] = bool(cfg.get("enable_displacement_guard", True))

    cfg["wakeup_freq_hz"] = _clamp_int(cfg.get("wakeup_freq_hz"), 470, 570, 520)
    cfg["wakeup_speaker_vol"] = _clamp_int(cfg.get("wakeup_speaker_vol"), 1, 5, 5)
    cfg["normal_speaker_vol"] = _clamp_int(cfg.get("normal_speaker_vol"), 1, 5, 4)
    cfg["wakeup_tts_vol"] = _clamp_int(cfg.get("wakeup_tts_vol"), 30, 100, 95)
    cfg["wakeup_tts_speed"] = _clamp_int(cfg.get("wakeup_tts_speed"), 25, 80, 44)
    cfg["wakeup_cycles_max"] = _clamp_int(cfg.get("wakeup_cycles_max"), 1, 30, 12)
    cfg["drill_hold_ms"] = _clamp_int(cfg.get("drill_hold_ms"), 800, 5000, 2000)

    cfg["mqtt_port"] = _clamp_int(cfg.get("mqtt_port"), 1, 65535, 1883)
    cfg["fallback_port"] = _clamp_int(cfg.get("fallback_port"), 1, 65535, 1883)
    cfg["heartbeat_interval_s"] = _clamp_int(cfg.get("heartbeat_interval_s"), 10, 300, 30)
    cfg["upload_wav_evidence"] = bool(cfg.get("upload_wav_evidence", True))
    cfg["wav_chunk_bytes"] = _clamp_int(cfg.get("wav_chunk_bytes"), 480, 1800, 960)
    cfg["call_ring_timeout_s"] = _clamp_int(cfg.get("call_ring_timeout_s"), 10, 45, 22)
    cfg["auto_answer_rings"] = _clamp_int(cfg.get("auto_answer_rings"), 1, 6, 2)
    cfg["enable_voice_call"] = bool(cfg.get("enable_voice_call", True))
    cfg["enable_sms"] = bool(cfg.get("enable_sms", True))
    cfg["auto_answer_enabled"] = bool(cfg.get("auto_answer_enabled", True))
    cfg["auto_answer_whitelist_only"] = bool(cfg.get("auto_answer_whitelist_only", False))
    cfg["contacts"] = _sanitize_contacts(cfg.get("contacts"))

    tf = cfg.get("target_freqs_hz")
    if not isinstance(tf, list) or not tf:
        cfg["target_freqs_hz"] = list(DEFAULT_CONFIG["target_freqs_hz"])
    else:
        cfg["target_freqs_hz"] = [_clamp_int(x, 2400, 3700, 3100) for x in tf[:4]]
    rf = cfg.get("reject_freqs_hz")
    if not isinstance(rf, list) or not rf:
        cfg["reject_freqs_hz"] = list(DEFAULT_CONFIG["reject_freqs_hz"])
    else:
        cfg["reject_freqs_hz"] = [_clamp_int(x, 400, 2500, 1000) for x in rf[:3]]

    return cfg
