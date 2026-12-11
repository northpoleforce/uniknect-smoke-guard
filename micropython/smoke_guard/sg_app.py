# sg_app.py - 老年听损友好 4G 非侵入烟感「降频翻译」守夜人主控状态机

import sg_audio
import sg_clock
import sg_comms
import sg_config
import sg_dsp
import sg_sensors
import sg_storage

try:
    import gc
except Exception:
    gc = None


class SmokeGuardApp:
    """
    核心状态机（MONITOR -> VERIFY -> ALARM_TRANSLATE -> IN_CALL -> ACK_MUTED / SELF_TEST）：
    1. 非侵入周期监听：MIC1 8kHz 录音 2.8s -> STM32 Cortex-M4 Goertzel 3.0~3.2kHz + ISO 8201 T-3 检测
       -> 融合 AHT20 温升与 GL5528 火光闪烁防误报打分；
    2. 本地降频翻译救命唤醒：立刻全音量播放 NFPA 72 520Hz 低频方波 T-3 音频，并交替播报适老化慢速中文逃生指引，
       同步驱动红灯爆闪、外接枕下震动马达/强光爆闪灯 (PE13) 及应急照明 (PC3)；
    3. 脱离断电宽带 4G 直报：秒级上报声学包络/频谱与融合证据 -> 异步分块流式上传真实 8kHz 现场录音 WAV
       -> 启动 4G 语音顺位来电与 SMS 通知，并支持子女随时回拨响铃 2 声自动免提对讲。
    """

    def __init__(
        self,
        cfg_overrides=None,
        storage_dir=None,
        qfile_cls=None,
        audio_cls=None,
        voice_cls=None,
        sms_cls=None,
        net_cls=None,
        mqtt_cls=None,
    ):
        self.storage = sg_storage.SmokeGuardStorage(base_dir=storage_dir, qfile_cls=qfile_cls)
        saved = self.storage.load_config_overrides()
        self.cfg = sg_config.merge_config(saved, cfg_overrides)
        self.sensors = sg_sensors.SmokeGuardSensors(self.cfg)
        self.audio = sg_audio.SmokeGuardAudio(self.cfg, self.storage, audio_cls=audio_cls)
        self.family = sg_comms.FamilyAlertComms(self.cfg, voice_cls=voice_cls, sms_cls=sms_cls)
        self.link = sg_comms.CellularMqttLink(self.cfg, net_cls=net_cls, mqtt_cls=mqtt_cls)
        self.link.set_command_handler(self.handle_remote_command)

        self.state = sg_config.STATE_MONITOR
        self.active_event_id = None
        self.consecutive_hits = 0
        self.listen_count = 0
        self.false_alarms_blocked = 0
        self.alarms_triggered = 0
        self.last_acoustic = None
        self.last_verdict = None
        self.pending_upload = None  # (event_id, wav_path, meta)

        self._running = True
        self._last_listen_end_ms = 0
        self._rec_start_ms = 0
        self._last_hb_ms = 0
        self._last_queue_flush_ms = 0
        self._last_sensor_poll_ms = 0
        self._ack_start_ms = 0
        self._force_listen_upload = False
        self._sim_next_wav_bytes = None

    def boot_init(self):
        print("[SMOKE-GUARD] Device:", self.cfg["device_id"], "Room:", self.cfg["room_label"])
        self.audio.init_audio()
        self.audio.ensure_520hz_wav()
        mods = self.family.init_modules()
        net_ok = self.link.attach_network()
        if net_ok:
            if not sg_clock.is_clock_valid():
                sg_clock.sync_rtc_via_http()
            self.link.connect_mqtt()
        self.sensors.sample_environment(update_baseline=True, burst_light=True)
        self.audio.speak("烟感降频守夜人已开机，正在守护卧室安全。", interrupt=False, urgent=False)
        self._publish_heartbeat(reason="boot_ready")
        print(
            "[SMOKE-GUARD] Ready | storage=%s(%dB) | audio=%s | tone520=%s | voice=%s | net=%s"
            % (
                self.storage.audio_backend,
                self.storage.audio_free_bytes,
                self.audio.audio_ready,
                self.audio.tone_520_ready,
                mods.get("voice_ready"),
                net_ok,
            )
        )

    def _set_state(self, new_state, reason="", now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        old = self.state
        self.state = new_state
        if old != new_state:
            print("[FSM]", old, "->", new_state, "(%s)" % reason)
            self._emit_or_queue("state", {
                "device_id": self.cfg["device_id"],
                "event_id": self.active_event_id,
                "from_state": old,
                "to_state": new_state,
                "reason": reason,
                "ts": sg_clock.unix_now(),
            })

    def _emit_or_queue(self, kind, payload):
        if self.link.publish_json(kind, payload):
            return True
        self.storage.enqueue(kind, payload)
        return False

    def _flush_offline_queue(self, now_ms):
        if not self.link.mqtt_online or self.storage.queue_size() <= 0:
            return
        if sg_clock.ticks_diff(now_ms, self._last_queue_flush_ms) < 5000:
            return
        self._last_queue_flush_ms = now_ms
        items = self.storage.load_queue()
        rem = []
        sent = 0
        for item in items:
            if sent < 6 and self.link.publish_json(item["kind"], item["payload"]):
                sent += 1
            else:
                rem.append(item)
        if sent > 0:
            self.storage.save_queue(rem)

    def _publish_heartbeat(self, reason="periodic"):
        env = self.sensors.last_env
        rsrp, sinr = self.link.read_rf_metrics()
        mem_free = gc.mem_free() if (gc is not None and hasattr(gc, "mem_free")) else 0
        payload = {
            "device_id": self.cfg["device_id"],
            "home_name": self.cfg["home_name"],
            "room_label": self.cfg["room_label"],
            "elder_name": self.cfg["elder_name"],
            "firmware_version": self.cfg["firmware_version"],
            "state": self.state,
            "reason": reason,
            "active_event_id": self.active_event_id,
            "temp_c": env.get("temp_c"),
            "humidity_rh": env.get("humidity_rh"),
            "temp_baseline_c": env.get("temp_baseline_c"),
            "temp_delta_c": env.get("temp_delta_c"),
            "light_v": env.get("light_v"),
            "flicker_vpp": env.get("flicker_vpp"),
            "is_dark": env.get("is_dark"),
            "tilt_deg": env.get("tilt_deg"),
            "displaced_alert": env.get("displaced_alert"),
            "voltage_v": env.get("voltage_v"),
            "rsrp": rsrp,
            "sinr": sinr,
            "ip_addr": self.link.ip_addr,
            "active_broker": self.link.active_broker,
            "audio_backend": self.storage.audio_backend,
            "audio_free_bytes": self.storage.audio_free_bytes,
            "tone_520_ready": self.audio.tone_520_ready,
            "audio_ready": self.audio.audio_ready,
            "voice_ready": self.family.voice_ready,
            "sms_ready": self.family.sms_ready,
            "has_aht": self.sensors.has_aht,
            "has_imu": self.sensors.has_imu,
            "has_ldr": self.sensors.ldr_adc is not None,
            "listen_count": self.listen_count,
            "false_alarms_blocked": self.false_alarms_blocked,
            "alarms_triggered": self.alarms_triggered,
            "queue_size": self.storage.queue_size(),
            "mem_free": mem_free,
            "last_acoustic": self.last_acoustic,
            "ts": sg_clock.unix_now(),
        }
        self._emit_or_queue("heartbeat", payload)

    def _run_dsp_on_current_wav(self):
        if self._sim_next_wav_bytes is not None:
            raw = self._sim_next_wav_bytes
            self._sim_next_wav_bytes = None
            # 同步落盘便于仿真模式下也测试真实分块证据上传
            with self.storage.open_audio(self.audio.listen_wav_path, "w") as f:
                f.write(raw)
            return sg_dsp.analyze_wav_bytes(raw, cfg=self.cfg)

        path = self.audio.listen_wav_path
        total = self.storage.audio_file_size(path)
        if total <= 44:
            return {"ok": False, "acoustic_score": 0, "cadence_type": "ambient", "peak_freq_hz": 0, "rms_peak": 0, "tone_ratio_peak": 0.0, "snr_db_peak": 0.0, "pulse_count": 0, "envelope_rms": [], "envelope_3k": [], "spectrum_bands": {}}
        with self.storage.open_audio(path, "r") as f:
            return sg_dsp.analyze_wav_stream(f.read, total, cfg=self.cfg)

    def _finish_listen_window(self, now_ms):
        self.audio.stop_record_window()
        self._last_listen_end_ms = now_ms
        self.listen_count += 1

        acoustic = self._run_dsp_on_current_wav()
        env = self.sensors.sample_environment(update_baseline=(acoustic.get("acoustic_score", 0) < 25), burst_light=True)
        verdict = sg_sensors.compute_fusion_verdict(acoustic, env, self.cfg, consecutive_hits=self.consecutive_hits)
        self.last_acoustic = acoustic
        self.last_verdict = verdict

        if verdict.get("false_alarm_rejected"):
            self.false_alarms_blocked += 1

        # 主动听音采样指令：无论是否火警，立即上报频谱并流式上传真实 WAV 录音供远程听证
        if self._force_listen_upload:
            self._force_listen_upload = False
            ev_id = self.storage.next_event_id(self.cfg["device_id"])
            self._emit_or_queue("acoustic", {
                "event_id": ev_id,
                "device_id": self.cfg["device_id"],
                "sample_type": "remote_listen",
                "acoustic": acoustic,
                "env": env,
                "verdict": verdict,
                "ts": sg_clock.unix_now(),
            })
            if self.cfg.get("upload_wav_evidence", True):
                self.pending_upload = (ev_id, self.audio.listen_wav_path, {
                    "sample_type": "remote_listen",
                    "peak_freq_hz": acoustic.get("peak_freq_hz"),
                    "confidence": verdict.get("confidence"),
                    "cadence_type": acoustic.get("cadence_type"),
                })

        action = verdict.get("action")
        if action == "trigger_alarm":
            self.consecutive_hits = 0
            self.trigger_fire_alarm(acoustic, env, verdict, trigger_source="goertzel_auto", now_ms=now_ms)
        elif action == "verify_window":
            self.consecutive_hits += 1
            if self.state != sg_config.STATE_VERIFY:
                self._set_state(sg_config.STATE_VERIFY, reason="acoustic_verify_needed", now_ms=now_ms)
            self._emit_or_queue("acoustic", {
                "event_id": self.storage.next_event_id(self.cfg["device_id"]),
                "device_id": self.cfg["device_id"],
                "sample_type": "verify_suspicious",
                "acoustic": acoustic,
                "env": env,
                "verdict": verdict,
                "ts": sg_clock.unix_now(),
            })
        else:
            self.consecutive_hits = 0
            if self.state == sg_config.STATE_VERIFY:
                self._set_state(sg_config.STATE_MONITOR, reason="verify_cleared", now_ms=now_ms)
            # 若拦截了强噪声误报，向看板同步拦截统计便于观察抗误报能力
            if verdict.get("false_alarm_rejected"):
                self._emit_or_queue("acoustic", {
                    "event_id": self.storage.next_event_id(self.cfg["device_id"]),
                    "device_id": self.cfg["device_id"],
                    "sample_type": "noise_rejected",
                    "acoustic": acoustic,
                    "env": env,
                    "verdict": verdict,
                    "ts": sg_clock.unix_now(),
                })

        if env.get("displaced_alert"):
            self._emit_or_queue("alert", {
                "event_id": self.storage.next_event_id(self.cfg["device_id"]),
                "device_id": self.cfg["device_id"],
                "type": "device_displaced",
                "severity": "medium",
                "tilt_deg": env.get("tilt_deg"),
                "reasons": ["守夜设备倾角 %.1f°，可能滑落或偏离烟感位置，请检查摆放" % float(env.get("tilt_deg") or 0.0)],
                "ts": sg_clock.unix_now(),
            })

    def trigger_fire_alarm(self, acoustic, env, verdict, trigger_source="goertzel_auto", now_ms=None):
        """执行完整救命联动：520Hz 低频方波 T-3 唤醒 + 适老逃生 TTS + 4G 告警 + 录音上传 + 顺位来电。"""
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        self.alarms_triggered += 1
        event_id = self.storage.next_event_id(self.cfg["device_id"])
        self.active_event_id = event_id
        self._set_state(sg_config.STATE_ALARM_TRANSLATE, reason=trigger_source, now_ms=now_ms)

        # 1. 本地零延迟立刻启动 520Hz 低频方波 T-3 + 中文逃生指引循环
        self.audio.start_alarm_translation_loop(self.cfg.get("escape_tts_text"))
        self.audio.poll(now_ms=now_ms)

        # 2. 发送紧急短信/镜像并上报 4G 告警事件（带 60 点声学包络与 6 频段频谱）
        sms_records = self.family.send_emergency_sms(event_id, verdict, acoustic, env)
        alarm_payload = {
            "event_id": event_id,
            "device_id": self.cfg["device_id"],
            "home_name": self.cfg["home_name"],
            "room_label": self.cfg["room_label"],
            "elder_name": self.cfg["elder_name"],
            "type": "smoke_alarm_translated",
            "trigger_source": trigger_source,
            "severity": verdict.get("severity", "high"),
            "confidence": verdict.get("confidence", 80),
            "reasons": verdict.get("reasons", []),
            "acoustic": acoustic,
            "env": env,
            "wakeup_freq_hz": self.cfg.get("wakeup_freq_hz", 520),
            "escape_tts_text": self.cfg.get("escape_tts_text"),
            "sms_records": sms_records,
            "wav_pending": bool(self.cfg.get("upload_wav_evidence", True)),
            "ts": sg_clock.unix_now(),
        }
        self._emit_or_queue("alarm", alarm_payload)

        # 3. 排队异步分块上传现场真实 8kHz WAV 录音证据
        if self.cfg.get("upload_wav_evidence", True):
            self.pending_upload = (event_id, self.audio.listen_wav_path, {
                "sample_type": "alarm_evidence",
                "trigger_source": trigger_source,
                "peak_freq_hz": acoustic.get("peak_freq_hz"),
                "confidence": verdict.get("confidence"),
                "cadence_type": acoustic.get("cadence_type"),
            })

        # 4. 启动脱离断电宽带的 4G 语音顺位来电
        self.family.start_round_robin_call(event_id, now_ms=now_ms)
        return event_id

    def trigger_drill(self, source="remote_drill", now_ms=None):
        """一键全链路消防降频演练：400B 分块流式合成标准 3.1kHz T-3 写入监听文件，走完整 Goertzel -> 520Hz -> 上传闭环！"""
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        self.audio.stop_all_audio()
        if self._sim_next_wav_bytes is None:
            self.storage.remove_audio(self.audio.listen_wav_path)
            sg_dsp.generate_synthetic_wav_file(
                self.storage.open_audio,
                self.audio.listen_wav_path,
                kind="t3_3100",
                freq_hz=3100,
                duration_s=2.8,
            )
        acoustic = self._run_dsp_on_current_wav()
        env = self.sensors.sample_environment(update_baseline=False, burst_light=True)
        verdict = sg_sensors.compute_fusion_verdict(acoustic, env, self.cfg, consecutive_hits=1)
        verdict["reasons"].insert(0, "由%s发起 3.1kHz->520Hz 全链路演练" % ("物理按键" if source == "button_drill" else "远程看板"))
        return self.trigger_fire_alarm(acoustic, env, verdict, trigger_source=source, now_ms=now_ms)

    def acknowledge_safe(self, by="elder_button", note="", now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        ev_id = self.active_event_id
        self.audio.stop_alarm_translation_loop()
        self.family.hangup_all()
        self.consecutive_hits = 0
        self._set_state(sg_config.STATE_ACK_MUTED, reason="ack_" + str(by), now_ms=now_ms)
        self._ack_start_ms = now_ms
        self.audio.speak("已确认安全，降频警报已静音，守夜人将继续守护。", interrupt=True, urgent=False)
        self._emit_or_queue("ack", {
            "event_id": ev_id,
            "device_id": self.cfg["device_id"],
            "by": str(by),
            "note": str(note or ""),
            "ts": sg_clock.unix_now(),
        })
        self.active_event_id = None

    def handle_remote_command(self, topic, data):
        cmd = str(data.get("cmd", "")).strip()
        now_ms = sg_clock.ticks_ms()
        print("[CMD] recv:", cmd)
        if cmd == "ping":
            self.sensors.sample_environment(update_baseline=False, burst_light=False)
            self._publish_heartbeat(reason="remote_ping")
        elif cmd == "test_520hz":
            self.audio.stop_all_audio()
            self._set_state(sg_config.STATE_SELF_TEST, reason="test_520hz", now_ms=now_ms)
            self.audio.play_520hz_once(urgent=True, now_ms=now_ms)
            self.audio.speak("520赫兹低频方波唤醒音测试完毕。", interrupt=False, urgent=False)
        elif cmd == "test_tts":
            text = str(data.get("text") or "张爷爷您好，烟感降频守夜人远程安抚语音正常。")
            self.audio.speak(text, interrupt=True, urgent=False)
        elif cmd == "listen_now":
            self._force_listen_upload = True
            if self.audio.mode != self.audio.MODE_RECORDING:
                self.audio.stop_all_audio()
                sg_clock.sleep_ms(120)
                if self.audio.start_record_window(now_ms=sg_clock.ticks_ms()):
                    self._rec_start_ms = sg_clock.ticks_ms()
        elif cmd == "trigger_drill":
            self.trigger_drill(source="remote_drill", now_ms=now_ms)
        elif cmd in ("ack_alarm", "silence"):
            self.acknowledge_safe(by=data.get("by", "family_web"), note=data.get("note", ""), now_ms=now_ms)
        elif cmd == "recalibrate":
            self.sensors.calibrate_baselines()
            self.audio.speak("温湿度、光敏与安装姿态基线已重新校准。", interrupt=False, urgent=False)
            self._publish_heartbeat(reason="recalibrated")
        elif cmd == "update_config":
            patch = data.get("config")
            if isinstance(patch, dict):
                self.cfg = sg_config.merge_config(self.cfg, patch)
                self.sensors.cfg = self.cfg
                self.audio.cfg = self.cfg
                self.family.cfg = self.cfg
                self.link.cfg = self.cfg
                self.storage.save_config_overrides(patch)
                if "wakeup_freq_hz" in patch:
                    self.audio.ensure_520hz_wav(force=True)
                self._publish_heartbeat(reason="config_updated")

    def step(self, now_ms=None, pressed_override=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()

        # 1. 物理按键处理（短按自检/消音，长按 2s 消防演练）
        btn = self.sensors.poll_button(now_ms=now_ms, pressed_override=pressed_override)
        if btn == "short_press":
            if self.state in (sg_config.STATE_ALARM_TRANSLATE, sg_config.STATE_IN_CALL, sg_config.STATE_VERIFY):
                self.acknowledge_safe(by="elder_button", note="老人按下物理键确认安全", now_ms=now_ms)
            else:
                self._set_state(sg_config.STATE_SELF_TEST, reason="button_self_test", now_ms=now_ms)
                self.audio.stop_all_audio()
                self.audio.play_520hz_once(urgent=False, now_ms=now_ms)
                self.audio.speak("守夜人自检正常，520赫兹低频唤醒音就绪。", interrupt=False, urgent=False)
        elif btn == "long_press":
            self.trigger_drill(source="button_drill", now_ms=now_ms)

        # 2. 录音窗口到期 -> 立刻跑 Goertzel + 传感器融合
        if self.audio.mode == self.audio.MODE_RECORDING:
            win_ms = int(self.cfg.get("listen_window_ms", 2800))
            if sg_clock.ticks_diff(now_ms, self._rec_start_ms) >= win_ms:
                self._finish_listen_window(now_ms)
        else:
            # 音频互斥调度（520Hz <-> TTS 交替）
            self.audio.poll(now_ms=now_ms)
            if self.state == sg_config.STATE_SELF_TEST and self.audio.mode == self.audio.MODE_IDLE and not self.audio._tts_queue:
                self._set_state(sg_config.STATE_MONITOR, reason="self_test_done", now_ms=now_ms)

        # 3. 消音保护期满后自动恢复守护监听
        if self.state == sg_config.STATE_ACK_MUTED and sg_clock.ticks_diff(now_ms, self._ack_start_ms) >= 30000:
            self._set_state(sg_config.STATE_MONITOR, reason="ack_cooldown_done", now_ms=now_ms)

        # 4. 异步分块流式上传真实 WAV 证据（优先级高于新录音，防覆写 sg_listen.wav）
        if self.pending_upload is not None and self.link.mqtt_online:
            ev_id, wav_path, meta = self.pending_upload
            self.pending_upload = None
            ok, sent_b = self.link.stream_wav_evidence_mqtt(
                self.storage,
                wav_path,
                ev_id,
                meta=meta,
                yield_fn=lambda: self.audio.update_indicators(self.state, self.link.net_online, self.sensors.is_dark),
            )
            print("[EVIDENCE] Upload %s -> ok=%s bytes=%d" % (ev_id, ok, sent_b))

        # 5. 周期性非侵入 MIC1 8kHz 听音监听（不与播音/通话/上传冲突）
        if self.audio.mode == self.audio.MODE_IDLE and self.pending_upload is None and not self.audio._tts_queue:
            if self.state == sg_config.STATE_VERIFY:
                if self.audio.start_record_window(now_ms=now_ms):
                    self._rec_start_ms = now_ms
            elif self.state == sg_config.STATE_MONITOR:
                interval = 1200 if self.cfg.get("continuous_listen") else int(self.cfg.get("listen_interval_ms", 9000))
                if sg_clock.ticks_diff(now_ms, self._last_listen_end_ms) >= interval:
                    if self.audio.start_record_window(now_ms=now_ms):
                        self._rec_start_ms = now_ms

        # 6. 4G 语音轮询与来电免提事件
        self.family.step_round_robin(now_ms=now_ms)
        if self.family.call_state == "CONNECT" and self.state != sg_config.STATE_IN_CALL:
            self.audio.stop_alarm_translation_loop()
            self._set_state(sg_config.STATE_IN_CALL, reason="voice_connected", now_ms=now_ms)
        elif self.family.call_state == "IDLE" and self.state == sg_config.STATE_IN_CALL:
            self._set_state(sg_config.STATE_MONITOR, reason="voice_ended", now_ms=now_ms)

        for ev in self.family.pop_events():
            ev["device_id"] = self.cfg["device_id"]
            if not ev.get("event_id"):
                ev["event_id"] = self.active_event_id
            self._emit_or_queue("call_log", ev)

        # 7. MQTT 收发保活 + 离线补传 + 周期心跳
        self.link.poll(now_ms=now_ms)
        self._flush_offline_queue(now_ms)
        hb_ms = int(self.cfg.get("heartbeat_interval_s", 30)) * 1000
        if sg_clock.ticks_diff(now_ms, self._last_hb_ms) >= hb_ms:
            self._last_hb_ms = now_ms
            if self.audio.mode == self.audio.MODE_IDLE:
                self.sensors.sample_environment(update_baseline=True, burst_light=False)
            self._publish_heartbeat(reason="periodic")
            if gc is not None:
                gc.collect()

        # 8. 声光振状态灯与外接辅具更新
        self.audio.update_indicators(self.state, self.link.net_online, self.sensors.is_dark, now_ms=now_ms)

    def run_forever(self):
        self.boot_init()
        self._last_hb_ms = sg_clock.ticks_ms()
        self._last_listen_end_ms = sg_clock.ticks_ms()
        try:
            while self._running:
                self.step()
                sg_clock.sleep_ms(60)
        finally:
            self.deinit()

    def deinit(self):
        self._running = False
        self.audio.deinit()
        self.family.deinit()
        self.link.deinit()
