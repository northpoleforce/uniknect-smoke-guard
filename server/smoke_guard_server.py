# smoke_guard_server.py - 老年听损友好 4G 非侵入烟感「降频翻译」守夜人云端后端与 HTTPS 看板服务
# 纯 Python 标准库 + 双 Broker MQTT 桥接 + WAV 分块重组/流式播放 + 7 场景交互演练导演台

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SERVER_DIR, ".."))
MP_SG_DIR = os.path.join(ROOT_DIR, "micropython", "smoke_guard")
for p in (SERVER_DIR, MP_SG_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import sg_config
import sg_dsp
import sg_sensors
from mqtt_lite import MQTTLiteClient
from smoke_guard_engine import SmokeGuardStore

WEB_HTML_PATH = os.path.abspath(os.path.join(ROOT_DIR, "web", "smoke_guard.html"))


class SmokeGuardMQTTBridge:
    """双 Broker 4G MQTT 桥接器（私有 Mosquitto + 公网 EMQX），收发告警、WAV 证据分块与远程控制指令。"""

    def __init__(
        self,
        store,
        broker="127.0.0.1",
        port=1883,
        topic_prefix="uniknect/smoke_guard",
        username=None,
        password=None,
        enable_mqtt=True,
        extra_brokers=None,
    ):
        self.store = store
        self.broker = broker
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self._clients = []
        self._broker_states = {}
        self.mqtt_status = {
            "connected": False,
            "detail": "disabled" if not enable_mqtt else "initializing",
            "brokers": {},
        }

        if enable_mqtt:
            endpoints = [(self.broker, self.port)]
            for spec in (extra_brokers or []):
                spec = str(spec).strip()
                if not spec:
                    continue
                if ":" in spec:
                    h, p = spec.rsplit(":", 1)
                    ep = (h.strip(), int(p))
                else:
                    ep = (spec, 1883)
                if ep not in endpoints:
                    endpoints.append(ep)

            base_cid = "smoke_guard_srv_%d" % (int(time.time()) % 100000)
            for idx, (h, p) in enumerate(endpoints):
                label = "%s:%d" % (h, p)
                self._broker_states[label] = {"connected": False, "detail": "initializing"}
                cli = MQTTLiteClient(
                    client_id=base_cid if idx == 0 else "%s_%d" % (base_cid, idx),
                    host=h,
                    port=p,
                    username=username if idx == 0 else None,
                    password=password if idx == 0 else None,
                    keepalive=45,
                )
                cli.on_message = self._on_mqtt_message
                cli.on_status = self._make_status_cb(label)
                self._clients.append((label, cli))

    def _make_status_cb(self, label):
        def _cb(ok, detail):
            self._broker_states[label] = {"connected": bool(ok), "detail": str(detail)}
            any_ok = any(st["connected"] for st in self._broker_states.values())
            connected_labels = [k for k, v in self._broker_states.items() if v["connected"]]
            self.mqtt_status = {
                "connected": any_ok,
                "detail": ", ".join(connected_labels) if connected_labels else str(detail),
                "brokers": dict(self._broker_states),
            }
            print("[SG-MQTT][%s] connected=%s (%s)" % (label, ok, detail))
        return _cb

    def start(self):
        if not self._clients:
            return
        topics = [
            "%s/+/heartbeat" % self.topic_prefix,
            "%s/+/alarm" % self.topic_prefix,
            "%s/+/acoustic" % self.topic_prefix,
            "%s/+/audio_chunk" % self.topic_prefix,
            "%s/+/state" % self.topic_prefix,
            "%s/+/ack" % self.topic_prefix,
            "%s/+/call_log" % self.topic_prefix,
            "%s/+/alert" % self.topic_prefix,
        ]
        for _, cli in self._clients:
            cli.start_background(topics)

    def stop(self):
        for _, cli in self._clients:
            cli.stop()

    def _on_mqtt_message(self, topic, payload):
        parts = topic.split("/")
        if len(parts) < 3:
            return
        kind = parts[-1]
        device_id = parts[-2]
        try:
            data = json.loads(payload.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                return
        except Exception:
            return

        if kind == "heartbeat":
            self.store.upsert_heartbeat(device_id, data, is_demo=False)
        elif kind in ("alarm", "alert"):
            self.store.record_alarm(device_id, data)
        elif kind == "acoustic":
            self.store.record_acoustic_sample(device_id, data)
        elif kind == "audio_chunk":
            res = self.store.ingest_audio_chunk(device_id, data)
            if res.get("complete"):
                ev = res["evidence"]
                print("[SG-EVIDENCE] Reassembled %s (%d bytes, peak=%dHz)" % (
                    ev["event_id"], ev["wav_bytes"], ev["peak_freq_hz"]
                ))
        elif kind == "state":
            self.store.record_state_change(device_id, data)
        elif kind == "ack":
            self.store.record_ack(device_id, data)
        elif kind == "call_log":
            self.store.record_call_log(device_id, data)

    def send_command(self, device_id, payload):
        topic = "%s/%s/cmd" % (self.topic_prefix, device_id)
        body = json.dumps(payload, ensure_ascii=False)
        delivered = []
        for label, cli in self._clients:
            if not cli.connected:
                continue
            try:
                cli.publish(topic, body)
                delivered.append(label)
            except Exception as e:
                print("[SG-MQTT] publish cmd err %s: %s" % (label, e))
        return delivered


def run_demo_scenario(store, device_id, scenario):
    """7 场景交互演练导演台（在真实生成的 8kHz WAV 上运行 Goertzel DSP 并入库可播放证据）。"""
    now = time.time()
    ev_id = "%s_sc_%d" % (device_id, int(now * 10) % 1000000)
    cfg = sg_config.merge_config({"device_id": device_id})

    if scenario == "normal_night":
        wav = sg_dsp.generate_synthetic_wav_bytes(kind="ambient_quiet", duration_s=2.8)
        dsp = sg_dsp.analyze_wav_bytes(wav, cfg=cfg)
        env = {"temp_c": 23.6, "humidity_rh": 48.0, "temp_baseline_c": 23.5, "temp_delta_c": 0.1, "light_v": 2.74, "flicker_vpp": 0.02, "is_dark": True, "tilt_deg": 1.0}
        store.upsert_heartbeat(device_id, dict(env, state=sg_config.STATE_MONITOR, last_acoustic=dsp, ts=now), is_demo=(device_id.startswith("demo_")))
        store.record_acoustic_sample(device_id, {"event_id": ev_id, "sample_type": "remote_listen", "acoustic": dsp, "env": env, "verdict": {"confidence": 0, "severity": "normal", "reasons": ["夜间卧室环境静谧，Goertzel 各频点能量均低于底噪门限"]}, "ts": now})
        store.ingest_wav_bytes(device_id, ev_id, wav, sample_type="remote_listen", meta={"confidence": 0})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "夜间安静守夜采样完成（底噪平稳）"}

    if scenario == "kitchen_noise_reject":
        wav = sg_dsp.generate_synthetic_wav_bytes(kind="kitchen_noise", duration_s=2.8)
        dsp = sg_dsp.analyze_wav_bytes(wav, cfg=cfg)
        env = {"temp_c": 24.4, "humidity_rh": 53.0, "temp_baseline_c": 23.8, "temp_delta_c": 0.6, "light_v": 1.18, "flicker_vpp": 0.05, "is_dark": False, "tilt_deg": 1.2}
        verdict = sg_sensors.compute_fusion_verdict(dsp, env, cfg)
        store.record_acoustic_sample(device_id, {"event_id": ev_id, "sample_type": "noise_rejected", "acoustic": dsp, "env": env, "verdict": verdict, "ts": now})
        store.ingest_wav_bytes(device_id, ev_id, wav, sample_type="noise_rejected", meta={"confidence": verdict["confidence"]})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "厨房炒菜与电视人声已被 Goertzel 带外抑制拦截，零误报"}

    if scenario == "smoke_t3_translate":
        wav = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=3100, duration_s=2.8, tone_amp=16500)
        dsp = sg_dsp.analyze_wav_bytes(wav, cfg=cfg)
        env = {"temp_c": 24.5, "humidity_rh": 46.2, "temp_baseline_c": 23.7, "temp_delta_c": 0.8, "thermal_alert": False, "light_v": 2.65, "flicker_vpp": 0.04, "flame_flicker_alert": False, "is_dark": True}
        verdict = sg_sensors.compute_fusion_verdict(dsp, env, cfg, consecutive_hits=1)
        store.record_alarm(device_id, {
            "event_id": ev_id, "type": "smoke_alarm_translated", "trigger_source": "scenario_t3_3100",
            "severity": verdict["severity"], "confidence": verdict["confidence"], "reasons": verdict["reasons"],
            "acoustic": dsp, "env": env, "wakeup_freq_hz": 520,
            "sms_records": [{"name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人", "mode": "cellular_sms", "ok": True, "text": "检测到3100Hz T-3烟感报警，已启动520Hz降频唤醒与中文逃生指引！"}],
            "ts": now,
        })
        store.ingest_wav_bytes(device_id, ev_id, wav, sample_type="alarm_evidence", meta={"confidence": verdict["confidence"]})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "3.1kHz T-3 烟感命中 -> 本地 520Hz 方波降频唤醒 + 录音证据上云"}

    if scenario == "critical_fusion_fire":
        wav = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=3120, duration_s=2.8, tone_amp=18500)
        dsp = sg_dsp.analyze_wav_bytes(wav, cfg=cfg)
        env = {"temp_c": 31.8, "humidity_rh": 37.0, "temp_baseline_c": 23.8, "temp_delta_c": 8.0, "thermal_alert": True, "light_v": 1.35, "flicker_vpp": 0.48, "flame_flicker_alert": True, "is_dark": True}
        verdict = sg_sensors.compute_fusion_verdict(dsp, env, cfg, consecutive_hits=1)
        store.record_alarm(device_id, {
            "event_id": ev_id, "type": "smoke_alarm_translated", "trigger_source": "scenario_critical_fusion",
            "severity": "critical", "confidence": verdict["confidence"], "reasons": verdict["reasons"],
            "acoustic": dsp, "env": env, "wakeup_freq_hz": 520,
            "sms_records": [
                {"name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人", "mode": "cellular_sms", "ok": True, "text": "【极危火情】3120Hz T-3 + AHT20温升+8℃ + GL5528火光闪烁！已全音量520Hz唤醒！"},
                {"name": "小区24小时消控室", "phone": "13800001002", "role": "物业安保值班", "mode": "cellular_sms", "ok": True, "text": "【极危火情】梧桐社区3栋402多源火情确认，请立刻上门救援！"},
            ],
            "ts": now,
        })
        store.ingest_wav_bytes(device_id, ev_id, wav, sample_type="alarm_evidence", meta={"confidence": verdict["confidence"]})
        store.record_call_log(device_id, {"event_id": ev_id, "action": "dial_attempt", "seq": 1, "name": "张女士（女儿）", "phone": "13800001001", "role": "第一紧急联系人", "mode": "cellular_volte", "ok": True, "detail": "断电断宽带 4G VoLTE 紧急外呼中", "ts": now + 1})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "多源融合极危火情确认（置信度 %d%%）" % verdict["confidence"]}

    if scenario == "family_callback_intercom":
        store.record_call_log(device_id, {"event_id": ev_id, "action": "callback_answered", "seq": 1, "name": "张女士（女儿）", "phone": "13800001001", "role": "家属回拨免提", "mode": "auto_answer_intercom", "ok": True, "detail": "家属回拨响铃满 2 声，设备自动接通免提听现场并远程喊话", "ts": now})
        store.record_state_change(device_id, {"to_state": sg_config.STATE_IN_CALL, "event_id": ev_id})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "家属回拨 2 声自动接通免提对讲"}

    if scenario == "elder_ack_safe":
        store.record_ack(device_id, {"event_id": "", "by": "elder_button", "note": "老人听见 520Hz 低频方波与中文逃生指引，按下确认安全键并撤离", "ts": now})
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "已确认老人安全并静音结案"}

    if scenario == "device_displaced":
        store.record_alarm(device_id, {
            "event_id": ev_id, "type": "device_displaced", "trigger_source": "imu_tilt_guard",
            "severity": "medium", "confidence": 70,
            "reasons": ["LIS2DH12 检测到守夜设备倾角 58.4°（超 40° 阈值），可能滑落床底导致离烟感过远"],
            "acoustic": {}, "env": {"tilt_deg": 58.4, "displaced_alert": True}, "ts": now,
        })
        return {"ok": True, "scenario": scenario, "event_id": ev_id, "summary": "设备移位跌落防呆告警已上报"}

    return {"ok": False, "error": "unknown_scenario"}


def create_server(host, port, store, bridge, public_url=""):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _send_bytes(self, status, body, content_type, extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _read_json(self):
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": "Content-Type must be application/json"}, status=415)
                return None
            try:
                ln = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
                return None
            if ln < 0 or ln > 65536:
                self._send_json({"ok": False, "error": "request body too large"}, status=413)
                return None
            if ln == 0:
                return {}
            raw = self.rfile.read(ln)
            try:
                val = json.loads(raw.decode("utf-8"))
            except Exception as e:
                self._send_json({"ok": False, "error": f"invalid json: {e}"}, status=400)
                return None
            if not isinstance(val, dict):
                self._send_json({"ok": False, "error": "JSON object required"}, status=400)
                return None
            return val

        def do_OPTIONS(self):
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD, POST")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_wav_with_range(self, wav_bytes):
            total = len(wav_bytes)
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                spec = rng[6:].split(",")[0].strip()
                parts = spec.split("-", 1)
                try:
                    start = int(parts[0]) if parts[0] else 0
                    end = int(parts[1]) if (len(parts) > 1 and parts[1]) else total - 1
                    start = max(0, min(start, total - 1))
                    end = max(start, min(end, total - 1))
                    chunk = wav_bytes[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                except Exception:
                    pass
            self._send_bytes(200, wav_bytes, "audio/wav", extra_headers={"Accept-Ranges": "bytes"})

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/smoke_guard.html"):
                if os.path.isfile(WEB_HTML_PATH):
                    sz = os.path.getsize(WEB_HTML_PATH)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(sz))
                    self.end_headers()
                    return
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html", "/smoke_guard.html"):
                if not os.path.isfile(WEB_HTML_PATH):
                    self._send_json({"ok": False, "error": "web/smoke_guard.html missing"}, status=404)
                    return
                with open(WEB_HTML_PATH, "rb") as f:
                    self._send_bytes(200, f.read(), "text/html; charset=utf-8")
                return

            if path == "/api/health":
                snap = store.get_snapshot()
                self._send_json({
                    "ok": True,
                    "service": "quectel-smoke-guard",
                    "public_url": public_url,
                    "mqtt_connected": bridge.mqtt_status.get("connected", False),
                    "mqtt": bridge.mqtt_status,
                    "devices_total": snap["totals"]["devices_total"],
                    "devices_online": snap["totals"]["devices_online"],
                    "evidence_count": snap["totals"]["evidence_count"],
                    "server_ts": time.time(),
                })
                return

            if path == "/api/snapshot":
                dev = (qs.get("device_id") or [None])[0]
                snap = store.get_snapshot(selected_device_id=dev)
                snap["mqtt"] = bridge.mqtt_status
                snap["public_url"] = public_url
                self._send_json(snap)
                return

            if path.startswith("/api/evidence/") and path.endswith(".wav"):
                ev_id = path[len("/api/evidence/") : -4]
                fpath = store.get_evidence_wav_path(ev_id)
                if not fpath:
                    self._send_json({"ok": False, "error": "evidence_not_found"}, status=404)
                    return
                with open(fpath, "rb") as f:
                    self._send_wav_with_range(f.read())
                return

            if path.startswith("/api/reference/") and path.endswith(".wav"):
                name = path[len("/api/reference/") : -4]
                wav = store.get_reference_wav(name)
                if not wav:
                    self._send_json({"ok": False, "error": "reference_not_found"}, status=404)
                    return
                self._send_wav_with_range(wav)
                return

            self._send_json({"ok": False, "error": "not_found", "path": path}, status=404)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            # 直接接收二进制 WAV 上传（支持板端 HTTP 流式上传或网页上传自定义 WAV 进行 Goertzel 测试）
            if path == "/api/evidence/upload":
                try:
                    ln = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    self._send_json({"ok": False, "error": "invalid Content-Length"}, status=400)
                    return
                if ln > 2 * 1024 * 1024:
                    self._send_json({"ok": False, "error": "request body too large", "size": ln}, status=413)
                    return
                if ln <= 44:
                    self._send_json({"ok": False, "error": "invalid_wav_size", "size": ln}, status=400)
                    return
                wav_bytes = self.rfile.read(ln)
                device_id = (qs.get("device_id") or ["smoke_guard_01"])[0]
                event_id = (qs.get("event_id") or ["%s_up_%d" % (device_id, int(time.time()))])[0]
                sample_type = (qs.get("sample_type") or ["uploaded_wav"])[0]
                rec = store.ingest_wav_bytes(device_id, event_id, wav_bytes, sample_type=sample_type)
                self._send_json({"ok": True, "evidence": rec})
                return

            body = self._read_json()
            if body is None:
                return

            if path == "/api/demo/scenario":
                dev_id = str(body.get("device_id") or "demo_elder_room_01")
                scenario = str(body.get("scenario") or "smoke_t3_translate")
                res = run_demo_scenario(store, dev_id, scenario)
                self._send_json(res, status=200 if res.get("ok") else 400)
                return

            # 设备下行控制路由: /api/devices/<device_id>/<action>
            if path.startswith("/api/devices/"):
                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "devices":
                    dev_id, action = parts[2], parts[3]
                    if action == "ping":
                        delivered = bridge.send_command(dev_id, {"cmd": "ping", "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "test_520hz":
                        delivered = bridge.send_command(dev_id, {"cmd": "test_520hz", "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "test_tts":
                        text = str(body.get("text") or "张爷爷您好，烟感降频守夜人远程安抚语音正常。").strip()
                        delivered = bridge.send_command(dev_id, {"cmd": "test_tts", "text": text, "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "text": text, "delivered_brokers": delivered})
                        return
                    if action == "listen_now":
                        delivered = bridge.send_command(dev_id, {"cmd": "listen_now", "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "drill":
                        delivered = bridge.send_command(dev_id, {"cmd": "trigger_drill", "ts": int(time.time())})
                        if dev_id.startswith("demo_") and not delivered:
                            run_demo_scenario(store, dev_id, "smoke_t3_translate")
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "ack":
                        by = str(body.get("by") or "family_web")
                        note = str(body.get("note") or "家属通过远程看板确认安全并消音")
                        store.record_ack(dev_id, {"event_id": body.get("event_id", ""), "by": by, "note": note})
                        delivered = bridge.send_command(dev_id, {"cmd": "ack_alarm", "by": by, "note": note, "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "recalibrate":
                        delivered = bridge.send_command(dev_id, {"cmd": "recalibrate", "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "delivered_brokers": delivered})
                        return
                    if action == "config":
                        patch = body.get("config") if isinstance(body.get("config"), dict) else body
                        merged = store.update_device_config(dev_id, patch)
                        delivered = bridge.send_command(dev_id, {"cmd": "update_config", "config": patch, "ts": int(time.time())})
                        self._send_json({"ok": True, "action": action, "config": merged, "delivered_brokers": delivered})
                        return

            self._send_json({"ok": False, "error": "not_found", "path": path}, status=404)

    return ThreadingHTTPServer((host, int(port)), Handler)


def main():
    parser = argparse.ArgumentParser(description="UniKnect 老年听损友好烟感降频守夜人云端后端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--extra-broker", action="append", default=[])
    parser.add_argument("--topic-prefix", default="uniknect/smoke_guard")
    parser.add_argument("--db", default=os.path.join(SERVER_DIR, "smoke_guard.db"))
    parser.add_argument("--public-url", default="")
    parser.add_argument("--no-mqtt", action="store_true")
    parser.add_argument("--seed-demo", action="store_true")
    args = parser.parse_args()

    store = SmokeGuardStore(args.db)
    if args.seed_demo:
        store.seed_demo_data()

    bridge = SmokeGuardMQTTBridge(
        store=store,
        broker=args.broker,
        port=args.mqtt_port,
        topic_prefix=args.topic_prefix,
        enable_mqtt=not args.no_mqtt,
        extra_brokers=args.extra_broker,
    )
    bridge.start()

    httpd = create_server(args.host, args.port, store, bridge, public_url=args.public_url)
    print("[SG-SERVER] Listening http://%s:%d (public=%s)" % (args.host, args.port, args.public_url or "local"))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[SG-SERVER] Stopping...")
    finally:
        httpd.server_close()
        bridge.stop()


if __name__ == "__main__":
    main()
