# sg_comms.py - 脱离断电宽带 4G 语音来电/回拨自动免提 + SMS 镜像 + 双 Broker MQTT + WAV 证据分块流式上传

import json
import sg_clock

try:
    import ubinascii as binascii
except ImportError:
    import binascii

try:
    import gc
except Exception:
    gc = None


class FamilyAlertComms:
    """
    管理脱离家庭 Wi-Fi / 断电宽带的独立 4G 紧急通联：
    1. 顺位 4G VoLTE 语音外呼（quectel.Voice）：首位 22s 无人接听自动挂断拨下一位；
    2. 家属回拨 2 声自动免提接听（DIR_MT + STATE_INCOMING >= 2 -> voice.answer()），隔空听现场与喊话；
    3. 动态探测 quectel.SMS（有模块+USIM 即直发短信，纯数据 eSIM 或旧版固件自动镜像至云端看板）；
    4. 4G MQTT 分块流式上传真实 8kHz WAV 录音证据（单块 960B 原字节 -> 1280B Base64，零 OOM）。
    """

    def __init__(self, cfg, voice_cls=None, sms_cls=None):
        self.cfg = cfg
        self._voice_cls = voice_cls
        self._sms_cls = sms_cls
        self._voice = None
        self._sms = None
        self.voice_ready = False
        self.sms_ready = False

        self.call_state = "IDLE"
        self.rr_active = False
        self.rr_event_id = None
        self.rr_contacts = []
        self.rr_index = 0
        self.rr_dial_ms = 0
        self.incoming_rings = 0
        self.incoming_number = ""
        self.pending_events = []

    def init_modules(self):
        try:
            if self._voice_cls is None:
                from quectel import Voice
                self._voice_cls = Voice
            self._voice = self._voice_cls()
            self.voice_ready = bool(self._voice.init(self._on_voice_cb))
        except Exception as e:
            print("[VOICE] init skip:", e)
            self.voice_ready = False

        try:
            if self._sms_cls is None:
                from quectel import SMS
                self._sms_cls = SMS
            self._sms = self._sms_cls()
            self.sms_ready = True
        except Exception:
            self.sms_ready = False

        return {"voice_ready": self.voice_ready, "sms_ready": self.sms_ready}

    def _phone_in_whitelist(self, number):
        clean = "".join(ch for ch in str(number or "") if ch.isdigit())
        if not clean:
            return False
        for c in self.cfg.get("contacts", []):
            p = "".join(ch for ch in str(c.get("phone", "")) if ch.isdigit())
            if p and (clean.endswith(p[-8:]) or p.endswith(clean[-8:])):
                return True
        return False

    def _on_voice_cb(self, call_id, direction, state, number):
        dir_mt = getattr(self._voice_cls, "DIR_MT", 1)
        st_incoming = getattr(self._voice_cls, "STATE_INCOMING", 4)
        st_connect = getattr(self._voice_cls, "STATE_CONNECT", 3)
        st_end = getattr(self._voice_cls, "STATE_END", 6)

        if direction == dir_mt and state == st_incoming:
            self.incoming_number = str(number or "")
            self.incoming_rings += 1
            self.call_state = "INCOMING"
            need_rings = int(self.cfg.get("auto_answer_rings", 2))
            if self.cfg.get("auto_answer_enabled", True) and self.incoming_rings >= need_rings:
                wl_only = bool(self.cfg.get("auto_answer_whitelist_only", False))
                if (not wl_only) or self._phone_in_whitelist(self.incoming_number):
                    try:
                        self._voice.answer()
                        self.call_state = "CONNECT"
                        self.incoming_rings = 0
                        self.pending_events.append({
                            "action": "callback_answered",
                            "phone": self.incoming_number,
                            "name": "家属回拨免提",
                            "ok": True,
                            "mode": "auto_answer_intercom",
                            "ts": sg_clock.unix_now(),
                        })
                    except Exception as e:
                        print("[VOICE] auto-answer err:", e)
        elif state == st_connect:
            self.call_state = "CONNECT"
            self.rr_active = False
            self.pending_events.append({
                "action": "call_connected",
                "phone": str(number or ""),
                "ok": True,
                "mode": "volte_live",
                "ts": sg_clock.unix_now(),
            })
        elif state == st_end:
            self.call_state = "IDLE"
            self.incoming_rings = 0
            self.pending_events.append({
                "action": "call_ended",
                "phone": str(number or ""),
                "ok": True,
                "mode": "ended",
                "ts": sg_clock.unix_now(),
            })

    def send_emergency_sms(self, event_id, verdict, acoustic_res, env_res):
        contacts = self.cfg.get("contacts", [])
        msg = "【烟感降频守夜人紧急警报】%s(%s)检测到%dHz烟感报警(置信度%d%%)，已启动520Hz低频唤醒与逃生播报！室温%s度，请立刻回拨设备免提确认老人安全。" % (
            self.cfg.get("home_name", ""),
            self.cfg.get("room_label", ""),
            int(acoustic_res.get("peak_freq_hz") or 3100),
            int(verdict.get("confidence", 0)),
            str(env_res.get("temp_c") if env_res.get("temp_c") is not None else "--"),
        )
        records = []
        for c in contacts:
            phone = c.get("phone", "")
            name = c.get("name", "")
            ok = False
            mode = "mqtt_mirror"
            if self.cfg.get("enable_sms", True) and self.sms_ready and self._sms is not None:
                try:
                    ok = bool(self._sms.send(phone, msg))
                    mode = "cellular_sms" if ok else "sms_failed_mirrored"
                except Exception:
                    ok = False
                    mode = "sms_failed_mirrored"
            records.append({
                "event_id": event_id,
                "action": "sms_alert",
                "name": name,
                "phone": phone,
                "role": c.get("role", ""),
                "text": msg,
                "ok": ok,
                "mode": mode,
                "ts": sg_clock.unix_now(),
            })
        return records

    def start_round_robin_call(self, event_id, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        contacts = list(self.cfg.get("contacts", []))
        if not contacts or not self.cfg.get("enable_voice_call", True):
            return []
        self.rr_active = True
        self.rr_event_id = event_id
        self.rr_contacts = contacts
        self.rr_index = 0
        return self._dial_current(now_ms)

    def _dial_current(self, now_ms):
        if self.rr_index >= len(self.rr_contacts):
            self.rr_active = False
            return []
        c = self.rr_contacts[self.rr_index]
        phone = c.get("phone", "")
        name = c.get("name", "")
        ok = False
        mode = "sim_mirror_esim"
        if self.voice_ready and self._voice is not None:
            try:
                ok = bool(self._voice.dial(phone))
                mode = "cellular_volte" if ok else "dial_rejected_esim"
            except Exception:
                ok = False
                mode = "dial_rejected_esim"
        self.rr_dial_ms = now_ms
        self.call_state = "DIALING" if ok else "IDLE"
        evt = {
            "event_id": self.rr_event_id,
            "action": "dial_attempt",
            "seq": self.rr_index + 1,
            "name": name,
            "phone": phone,
            "role": c.get("role", ""),
            "ok": ok,
            "mode": mode,
            "ts": sg_clock.unix_now(),
        }
        self.pending_events.append(evt)
        return [evt]

    def step_round_robin(self, now_ms=None):
        if not self.rr_active:
            return
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        timeout_ms = int(self.cfg.get("call_ring_timeout_s", 22)) * 1000
        # 纯数据卡拨号未成功时 3s 后轮询下一位记录完整告警尝试
        wait_ms = timeout_ms if self.call_state == "DIALING" else 2500
        if sg_clock.ticks_diff(now_ms, self.rr_dial_ms) >= wait_ms:
            if self.voice_ready and self._voice is not None and self.call_state == "DIALING":
                try:
                    self._voice.hangup()
                except Exception:
                    pass
            self.rr_index += 1
            if self.rr_index < len(self.rr_contacts):
                self._dial_current(now_ms)
            else:
                self.rr_active = False
                self.call_state = "IDLE"

    def hangup_all(self):
        self.rr_active = False
        if self.voice_ready and self._voice is not None:
            try:
                self._voice.hangup()
            except Exception:
                pass
        self.call_state = "IDLE"

    def pop_events(self):
        if not self.pending_events:
            return []
        out = list(self.pending_events)
        self.pending_events = []
        return out

    def deinit(self):
        self.hangup_all()
        if self._voice is not None and self.voice_ready:
            try:
                self._voice.deinit()
            except Exception:
                pass
        if self._sms is not None and self.sms_ready:
            try:
                self._sms.deinit()
            except Exception:
                pass


class CellularMqttLink:
    """
    4G 蜂窝注网 + 非阻塞 umqtt.simple 双 Broker 客户端 + 现场 WAV 录音分块流式上传器。
    """

    def __init__(self, cfg, net_cls=None, mqtt_cls=None):
        self.cfg = cfg
        self._net_cls = net_cls
        self._mqtt_cls = mqtt_cls
        self._net = None
        self._client = None
        self.net_online = False
        self.mqtt_online = False
        self.active_broker = ""
        self.ip_addr = ""
        self.rsrp = None
        self.sinr = None
        self._last_ping_ms = 0
        self._last_reconnect_ms = 0
        self._cmd_handler = None
        self._broker_idx = 0

    def attach_network(self):
        if self._net_cls is None:
            try:
                from quectel import Network
                self._net_cls = Network
            except Exception:
                self.net_online = True
                return True
        try:
            self._net = self._net_cls()
            self._net.init()
            if not self._net.query_usim():
                print("[NET] USIM/eSIM not detected")
                self.net_online = False
                return False
            self._net.attach()
            self.net_online = bool(self._net.is_connected())
            self._refresh_net_info()
            return self.net_online
        except Exception as e:
            print("[NET] attach err:", e)
            self.net_online = False
            return False

    def _refresh_net_info(self):
        if self._net is None:
            return
        for fn_name, attr in (("get_ip", "ip_addr"), ("ifconfig", "ip_addr")):
            fn = getattr(self._net, fn_name, None)
            if fn is not None:
                try:
                    val = fn()
                    if isinstance(val, (tuple, list)) and val:
                        self.ip_addr = str(val[0])
                    elif val:
                        self.ip_addr = str(val)
                    break
                except Exception:
                    pass
        self.read_rf_metrics()

    def read_rf_metrics(self):
        if self._net is None:
            return self.rsrp, self.sinr
        if hasattr(self._net, "get_signal"):
            try:
                sig = self._net.get_signal()
                if sig and len(sig) >= 2:
                    if sig[0] is not None:
                        self.rsrp = int(sig[0])
                    if sig[1] is not None:
                        v = float(sig[1])
                        self.sinr = round(v / 2.0 - 23.5, 1) if v > 30.0 else round(v, 1)
                    return self.rsrp, self.sinr
            except Exception:
                pass
        for fn_name in ("get_signal_quality", "csq", "get_csq"):
            fn = getattr(self._net, fn_name, None)
            if fn is not None:
                try:
                    res = fn()
                    if isinstance(res, dict):
                        self.rsrp = res.get("rsrp", self.rsrp)
                        self.sinr = res.get("sinr", self.sinr)
                    elif isinstance(res, (tuple, list)) and len(res) >= 1:
                        csq = int(res[0])
                        if 0 <= csq <= 31:
                            self.rsrp = -113 + csq * 2
                    break
                except Exception:
                    pass
        return self.rsrp, self.sinr

    def set_command_handler(self, handler):
        self._cmd_handler = handler

    def _on_mqtt_msg(self, topic, msg):
        if self._cmd_handler is None:
            return
        try:
            t_str = topic.decode("utf-8", "ignore") if isinstance(topic, bytes) else str(topic)
            body = msg.decode("utf-8", "ignore") if isinstance(msg, bytes) else str(msg)
            data = json.loads(body)
            if isinstance(data, dict):
                self._cmd_handler(t_str, data)
        except Exception as e:
            print("[MQTT] cmd parse err:", e)

    def connect_mqtt(self, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        if self._last_reconnect_ms and sg_clock.ticks_diff(now_ms, self._last_reconnect_ms) < 8000:
            return False
        self._last_reconnect_ms = now_ms

        if self._mqtt_cls is None:
            try:
                from umqtt.simple import MQTTClient
                self._mqtt_cls = MQTTClient
            except Exception as e:
                print("[MQTT] umqtt.simple unavailable:", e)
                return False

        endpoints = [(self.cfg["broker"], int(self.cfg["mqtt_port"]))]
        fb = self.cfg.get("fallback_broker")
        if fb and fb != self.cfg["broker"]:
            endpoints.append((fb, int(self.cfg.get("fallback_port", 1883))))

        for i in range(len(endpoints)):
            host, port = endpoints[(self._broker_idx + i) % len(endpoints)]
            cid = "%s_%d" % (self.cfg["device_id"], sg_clock.unix_now() % 100000)
            try:
                cli = self._mqtt_cls(cid, host, port=port, keepalive=45)
                cli.set_callback(self._on_mqtt_msg)
                cli.connect()
                cmd_topic = "%s/%s/cmd" % (self.cfg["topic_prefix"], self.cfg["device_id"])
                cli.subscribe(cmd_topic.encode("utf-8"))
                self._client = cli
                self.mqtt_online = True
                self.active_broker = "%s:%d" % (host, port)
                self._last_ping_ms = now_ms
                self._broker_idx = (self._broker_idx + i) % len(endpoints)
                print("[MQTT] Connected:", self.active_broker, "sub:", cmd_topic)
                return True
            except Exception as e:
                print("[MQTT] connect fail %s:%d -> %s" % (host, port, e))
        self.mqtt_online = False
        return False

    def publish_json(self, kind, payload):
        if not self.mqtt_online or self._client is None:
            return False
        topic = "%s/%s/%s" % (self.cfg["topic_prefix"], self.cfg["device_id"], kind)
        try:
            raw = json.dumps(payload).encode("utf-8")
            self._client.publish(topic.encode("utf-8"), raw)
            return True
        except Exception as e:
            print("[MQTT] publish fail:", e)
            self._drop_mqtt()
            return False

    def _drop_mqtt(self):
        self.mqtt_online = False
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:
                pass
            self._client = None

    def poll(self, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        if not self.mqtt_online or self._client is None:
            self.connect_mqtt(now_ms=now_ms)
            return
        try:
            self._client.check_msg()
            if sg_clock.ticks_diff(now_ms, self._last_ping_ms) >= 22000:
                self._client.ping()
                self._last_ping_ms = now_ms
        except Exception as e:
            print("[MQTT] poll error:", e)
            self._drop_mqtt()

    def stream_wav_evidence_mqtt(self, storage, wav_path, event_id, meta=None, yield_fn=None):
        """
        分块流式上传真实 8kHz WAV 现场录音证据（单块 <= 960B 原始字节 -> 1280B Base64，适配单 MTU <= 1460B），
        每块上传后自动 yield 保持 LED 与按键响应，零 OOM！
        """
        if not self.mqtt_online:
            return False, 0
        total_size = storage.audio_file_size(wav_path)
        if total_size <= 44:
            return False, 0
        chunk_bytes = int(self.cfg.get("wav_chunk_bytes", 960))
        total_chunks = (total_size + chunk_bytes - 1) // chunk_bytes
        sent = 0
        try:
            with storage.open_audio(wav_path, "r") as f:
                seq = 0
                while True:
                    raw = f.read(chunk_bytes)
                    if not raw:
                        break
                    b64 = binascii.b2a_base64(raw).decode("ascii").strip()
                    pkt = {
                        "event_id": event_id,
                        "device_id": self.cfg["device_id"],
                        "seq": seq,
                        "total": total_chunks,
                        "size": total_size,
                        "b64": b64,
                        "ts": sg_clock.unix_now(),
                    }
                    if seq == 0 and isinstance(meta, dict):
                        pkt["meta"] = meta
                    ok = self.publish_json("audio_chunk", pkt)
                    if not ok:
                        return False, sent
                    sent += len(raw)
                    seq += 1
                    if yield_fn is not None:
                        yield_fn()
                    sg_clock.sleep_ms(35)
                    if gc is not None and (seq % 8 == 0):
                        gc.collect()
            return True, sent
        except Exception as e:
            print("[EVIDENCE] stream wav err:", e)
            return False, sent

    def deinit(self):
        self._drop_mqtt()
        if self._net is not None:
            try:
                self._net.deinit()
            except Exception:
                pass
