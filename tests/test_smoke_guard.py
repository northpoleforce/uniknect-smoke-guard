# test_smoke_guard.py - 老年听损友好 4G 烟感降频守夜人全链路自动化单元测试与端到端集成测试

import json
import os
import sys
import tempfile
import threading
import time
import urllib.request

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MP_SG_DIR = os.path.join(ROOT_DIR, "micropython", "smoke_guard")
SERVER_DIR = os.path.join(ROOT_DIR, "server")
for p in (MP_SG_DIR, SERVER_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import sg_app
import sg_audio
import sg_comms
import sg_config
import sg_dsp
import sg_sensors
import sg_storage
from smoke_guard_engine import SmokeGuardStore, compute_detailed_wav_profile
from smoke_guard_server import SmokeGuardMQTTBridge, create_server


class _FakeVoice:
    DIR_MO = 0
    DIR_MT = 1
    STATE_CONNECT = 3
    STATE_INCOMING = 4
    STATE_END = 6

    def __init__(self):
        self.cb = None
        self.dialed = []
        self.answered = 0
        self.hungup = 0

    def init(self, cb):
        self.cb = cb
        return True

    def dial(self, num):
        self.dialed.append(num)
        return True

    def answer(self):
        self.answered += 1
        return True

    def hangup(self):
        self.hungup += 1

    def deinit(self):
        pass


class _FakeAudio:
    PLAY_END = 0
    PLAY_STOP = 1
    TTS_END = 2
    TTS_STOP = 3

    def __init__(self):
        self.cb = None
        self.recorded = []
        self.played = []
        self.tts = []

    def init(self, cb):
        self.cb = cb
        return True

    def set_speaker_volume(self, v):
        self.spk_vol = v

    def tts_set_volume(self, v):
        self.tts_vol = v

    def tts_set_speed(self, s):
        self.tts_spd = s

    def record_start(self, path):
        self.recorded.append(("start", path))

    def record_stop(self):
        self.recorded.append(("stop", ""))

    def play_local(self, path, repeat=False):
        self.played.append(path)

    def play_stop(self):
        pass

    def tts_play(self, seg):
        self.tts.append(seg)

    def tts_stop(self):
        pass

    def deinit(self):
        pass


class _FakeMqtt:
    published = []

    def __init__(self, cid, host, port=1883, keepalive=45):
        self.cb = None

    def set_callback(self, cb):
        self.cb = cb

    def connect(self):
        pass

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload):
        _FakeMqtt.published.append((topic.decode("utf-8"), json.loads(payload.decode("utf-8"))))

    def check_msg(self):
        pass

    def ping(self):
        pass

    def disconnect(self):
        pass


def test_01_520hz_square_wav_synthesis_and_no_self_trigger(tmp_path):
    wav_path = str(tmp_path / "sg_520hz.wav")
    sz = sg_dsp.generate_520hz_t3_wav_file(lambda p, m: open(p, "wb"), wav_path, freq_hz=520)
    assert sz == sg_dsp.expected_520hz_wav_size() == 64044
    raw = open(wav_path, "rb").read()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    # 验证 520Hz 低频方波自身绝不会误触发 3.1kHz 烟感检测器（防声学自激）
    res = sg_dsp.analyze_wav_bytes(raw)
    assert res["ok"] is True
    assert res["acoustic_score"] == 0
    assert res["spectrum_bands"]["520"] > 50.0


def test_02_goertzel_3100hz_t3_zero_blindspot_across_band():
    # 覆盖压电烟感离散偏差及两频点中点（3050Hz / 3150Hz），验证零盲区捕获
    for freq in (2980, 3050, 3100, 3150, 3220):
        wav = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=freq, duration_s=2.8, tone_amp=14000)
        res = sg_dsp.analyze_wav_bytes(wav)
        assert res["cadence_type"] == "t3_cadence", f"freq={freq} res={res}"
        assert res["pulse_count"] >= 2
        assert res["acoustic_score"] >= 70
        assert 2950 <= res["peak_freq_hz"] <= 3250


def test_03_anti_false_alarm_kitchen_noise_and_ambient():
    kitchen = sg_dsp.generate_synthetic_wav_bytes(kind="kitchen_noise", duration_s=2.8)
    k_res = sg_dsp.analyze_wav_bytes(kitchen)
    assert k_res["acoustic_score"] < 20
    assert k_res["cadence_type"] == "ambient"

    cfg = sg_config.merge_config({})
    verdict = sg_sensors.compute_fusion_verdict(k_res, {"thermal_alert": False, "flame_flicker_alert": False}, cfg)
    assert verdict["action"] == "ignore"
    assert verdict["false_alarm_rejected"] is True

    quiet = sg_dsp.generate_synthetic_wav_bytes(kind="ambient_quiet", duration_s=2.8)
    q_res = sg_dsp.analyze_wav_bytes(quiet)
    assert q_res["acoustic_score"] == 0


def test_04_multi_sensor_fusion_and_thermal_flicker_escalation():
    cfg = sg_config.merge_config({})
    sens = sg_sensors.SmokeGuardSensors(cfg)
    sens.evaluate_readings(temp_c=24.0, humidity_rh=50.0, light_v=2.70, flicker_vpp=0.02, accel=(0.0, 0.0, 9.81), update_baseline=True)
    # 模拟室温骤升 +3.2°C、暗室火光闪烁 Vpp=0.36V、设备倾倒 55°
    env = sens.evaluate_readings(temp_c=27.2, humidity_rh=44.0, light_v=1.80, flicker_vpp=0.36, accel=(8.0, 0.0, 5.6), update_baseline=False)
    assert env["thermal_alert"] is True
    assert env["flame_flicker_alert"] is True
    assert env["displaced_alert"] is True

    # 即使仅检测到连续单频（非标准 T-3），叠加温升与火光也立刻提权为 critical 极危告警
    cont_wav = sg_dsp.generate_synthetic_wav_bytes(kind="continuous_3100", freq_hz=3100, duration_s=2.8)
    c_res = sg_dsp.analyze_wav_bytes(cont_wav)
    verdict = sg_sensors.compute_fusion_verdict(c_res, env, cfg)
    assert verdict["action"] == "trigger_alarm"
    assert verdict["severity"] == "critical"
    assert verdict["confidence"] >= 88


def test_05_tts_safe_chunking_and_audio_mutex(tmp_path):
    long_text = "警报！检测到卧室烟雾报警！张爷爷请立刻起床，用湿毛巾捂住口鼻，弯腰低姿迅速离开房间，千万不要乘坐电梯！系统已经通过4G电话通知女儿和物业消控室！"
    chunks = sg_audio.split_tts_chunks(long_text)
    assert len(chunks) >= 2
    for seg in chunks:
        assert len(seg) <= 36
        assert len(seg.encode("utf-8")) <= 110

    st = sg_storage.SmokeGuardStorage(base_dir=str(tmp_path))
    aud = sg_audio.SmokeGuardAudio(sg_config.merge_config({}), st, audio_cls=_FakeAudio)
    aud.init_audio()
    aud.ensure_520hz_wav()
    aud.start_alarm_translation_loop("注意！检测到烟雾报警，请立刻离开房间！")
    aud.poll(now_ms=1000)
    assert aud.mode == aud.MODE_PLAYING_520
    assert len(aud._audio.played) == 1
    # 520Hz 播放未结束时绝不能并发调用 TTS
    aud.poll(now_ms=1500)
    assert len(aud._audio.tts) == 0
    # 收到 PLAY_END 后再自动切入中文逃生 TTS
    aud._on_audio_event(_FakeAudio.PLAY_END)
    aud._last_end_ms = 1600
    aud.poll(now_ms=2500)
    assert aud.mode == aud.MODE_PLAYING_TTS
    assert len(aud._audio.tts) == 1


def test_06_voice_round_robin_and_callback_auto_answer():
    cfg = sg_config.merge_config({"call_ring_timeout_s": 10, "auto_answer_rings": 2})
    fam = sg_comms.FamilyAlertComms(cfg, voice_cls=_FakeVoice)
    fam.init_modules()
    fam.start_round_robin_call("ev_001", now_ms=1000)
    assert len(fam._voice.dialed) == 1
    # 首位超时未接听自动挂断拨第二位
    fam.step_round_robin(now_ms=12000)
    assert fam._voice.hungup == 1
    assert len(fam._voice.dialed) == 2

    # 模拟家属回拨响铃 2 声自动接听免提对讲
    fam._on_voice_cb(1, _FakeVoice.DIR_MT, _FakeVoice.STATE_INCOMING, "13800001001")
    assert fam._voice.answered == 0
    fam._on_voice_cb(1, _FakeVoice.DIR_MT, _FakeVoice.STATE_INCOMING, "13800001001")
    assert fam._voice.answered == 1
    assert fam.call_state == "CONNECT"


def test_07_end_to_end_fsm_drill_and_chunked_wav_reassembly(tmp_path):
    _FakeMqtt.published = []
    app = sg_app.SmokeGuardApp(
        cfg_overrides={"device_id": "sg_test_01", "upload_wav_evidence": True, "wav_chunk_bytes": 960},
        storage_dir=str(tmp_path / "dev"),
        audio_cls=_FakeAudio,
        voice_cls=_FakeVoice,
        mqtt_cls=_FakeMqtt,
    )
    app.boot_init()
    ev_id = app.trigger_drill(source="unit_test_drill", now_ms=5000)
    app.step(now_ms=5200)
    assert app.state == sg_config.STATE_ALARM_TRANSLATE

    # 将固件发出的真实 MQTT 报文灌入云端 Store 验证 WAV 分块重组字节级一致
    store = SmokeGuardStore(str(tmp_path / "srv.db"))
    chunk_count = 0
    reassembled = None
    for topic, payload in _FakeMqtt.published:
        kind = topic.split("/")[-1]
        if kind == "heartbeat":
            store.upsert_heartbeat("sg_test_01", payload)
        elif kind == "alarm":
            store.record_alarm("sg_test_01", payload)
        elif kind == "audio_chunk":
            chunk_count += 1
            res = store.ingest_audio_chunk("sg_test_01", payload)
            if res.get("complete"):
                reassembled = res["evidence"]

    assert chunk_count >= 40
    assert reassembled is not None
    assert reassembled["event_id"] == ev_id
    assert reassembled["cadence_type"] == "t3_cadence"
    assert 3000 <= reassembled["peak_freq_hz"] <= 3200
    wav_disk = store.get_evidence_wav_path(ev_id)
    assert wav_disk is not None and os.path.getsize(wav_disk) == reassembled["wav_bytes"]

    # 幂等去重测试：重复写入同一 event_id 不会生成重复工单
    dup = store.record_alarm("sg_test_01", {"event_id": ev_id, "type": "smoke_alarm_translated", "confidence": 90})
    assert dup is False

    # 老人按短键确认安全消音
    app.acknowledge_safe(by="elder_button", now_ms=6000)
    assert app.state == sg_config.STATE_ACK_MUTED


def test_08_http_server_api_range_audio_and_upload(tmp_path):
    store = SmokeGuardStore(str(tmp_path / "api.db"))
    store.seed_demo_data()
    bridge = SmokeGuardMQTTBridge(store=store, enable_mqtt=False)
    httpd = create_server("127.0.0.1", 0, store, bridge, public_url="http://127.0.0.1/smoke/")
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Health & Snapshot
        health = json.loads(urllib.request.urlopen(base + "/api/health", timeout=5).read().decode("utf-8"))
        assert health["ok"] is True and health["devices_total"] >= 1
        snap = json.loads(urllib.request.urlopen(base + "/api/snapshot", timeout=5).read().decode("utf-8"))
        assert snap["ok"] is True and len(snap["evidences"]) >= 2

        # 2. Reference 520Hz & 3100Hz WAV + HTTP Range 206
        req_rng = urllib.request.Request(base + "/api/reference/520hz.wav", headers={"Range": "bytes=0-1023"})
        with urllib.request.urlopen(req_rng, timeout=5) as resp:
            assert resp.status == 206
            data = resp.read()
            assert len(data) == 1024 and data[:4] == b"RIFF"

        # 3. Direct WAV binary upload & server-side Goertzel verification
        test_wav = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=3100, duration_s=2.8)
        req_up = urllib.request.Request(
            base + "/api/evidence/upload?device_id=demo_elder_room_01&event_id=upload_test_01",
            data=test_wav,
            headers={"Content-Type": "audio/wav"},
            method="POST",
        )
        up_res = json.loads(urllib.request.urlopen(req_up, timeout=5).read().decode("utf-8"))
        assert up_res["ok"] is True
        assert up_res["evidence"]["cadence_type"] == "t3_cadence"
        assert len(up_res["evidence"]["detailed_spectrum"]) >= 15

        # 4. Demo scenario director
        req_sc = urllib.request.Request(
            base + "/api/demo/scenario",
            data=json.dumps({"device_id": "demo_elder_room_01", "scenario": "critical_fusion_fire"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        sc_res = json.loads(urllib.request.urlopen(req_sc, timeout=5).read().decode("utf-8"))
        assert sc_res["ok"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
