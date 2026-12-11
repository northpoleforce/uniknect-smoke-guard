# sg_audio.py - EC200U 互斥音频调度（MIC1 8kHz 录音 / 520Hz 低频方波 T-3 本地播放 / 适老慢速中文 TTS + 声光振辅具）

import sg_clock
import sg_config
import sg_dsp

try:
    import machine
except ImportError:
    machine = None


def split_tts_chunks(text, max_chars=36, max_bytes=110):
    """EC200U 单次 tts_play() 文本上限约 160 UTF-8 字节，按标点安全分句并合并短段。"""
    if not text:
        return []
    cleaned = str(text).replace("\r", " ").replace("\n", "。").strip()
    if not cleaned:
        return []

    def _fits(s):
        return len(s) <= max_chars and len(s.encode("utf-8")) <= max_bytes

    if _fits(cleaned):
        return [cleaned]

    seps = ("。", "！", "？", "；", "，", ".", "!", "?", ";", ",")
    chunks = []
    buf = ""
    for ch in cleaned:
        cand = buf + ch
        if not _fits(cand) and buf.strip():
            chunks.append(buf.strip())
            buf = ch
        else:
            buf = cand
            if ch in seps and len(buf) >= 10:
                chunks.append(buf.strip())
                buf = ""
    if buf.strip():
        chunks.append(buf.strip())

    merged = []
    for seg in chunks:
        if merged and _fits(merged[-1] + seg):
            merged[-1] = merged[-1] + seg
        else:
            merged.append(seg)
    return merged


class SmokeGuardAudio:
    """
    严格维护 EC200U 单工音频互斥状态机（IDLE / RECORDING / PLAYING_520 / PLAYING_TTS）：
    1. 保证 record_stop() 完成后才发起 play_local() 或 tts_play()，避免 EC200U 音频底层 -3 冲突；
    2. 首次开机自动在 SD/UFS 合成标准 NFPA 72 520Hz 低频方波 T-3 音频 (sg_520hz.wav) 并复用；
    3. 报警期交替执行「520Hz 低频方波 T-3 唤醒音 → 适老化慢速大音量中文逃生指引 TTS」循环，直至确认安全；
    4. 同步驱动板载三色 LED、外接枕下震动马达/强光爆闪灯 (PE13) 及夜间应急逃生照明灯 (PC3)。
    """

    MODE_IDLE = "IDLE"
    MODE_RECORDING = "RECORDING"
    MODE_PLAYING_520 = "PLAYING_520"
    MODE_PLAYING_TTS = "PLAYING_TTS"

    def __init__(self, cfg, storage, audio_cls=None):
        self.cfg = cfg
        self.storage = storage
        self._audio_cls = audio_cls
        self._audio = None
        self.audio_ready = False
        self.mode = self.MODE_IDLE
        self._mode_start_ms = 0
        self._last_end_ms = 0

        self.tone_520_path = storage.audio_path("sg_520hz.wav")
        self.listen_wav_path = storage.audio_path("sg_listen.wav")
        self.tone_520_ready = False

        self._tts_queue = []
        self.spoken_log = []
        self.tone_play_count = 0

        # 告警交替循环状态（520Hz 方波 T-3 <-> 中文逃生 TTS）
        self.alarm_loop_active = False
        self.alarm_cycles_done = 0
        self._next_alarm_phase = "tone"

        self.led_g = None
        self.led_b = None
        self.led_r = None
        self.ext_shaker = None
        self.ext_escape_light = None
        self._blink_phase = False
        self._last_blink_ms = 0

        if machine is not None:
            self._init_pins()

    def _init_pins(self):
        for attr, name in (("led_g", "LED_GREEN"), ("led_b", "LED_BLUE"), ("led_r", "LED_RED")):
            try:
                setattr(self, attr, machine.Pin(name, machine.Pin.OUT, value=0))
            except Exception:
                pass
        shaker_pin = self.cfg.get("ext_shaker_pin", "PE13")
        if shaker_pin:
            try:
                self.ext_shaker = machine.Pin(shaker_pin, machine.Pin.OUT, value=0)
            except Exception:
                pass
        light_pin = self.cfg.get("ext_escape_light_pin", "PC3")
        if light_pin:
            try:
                self.ext_escape_light = machine.Pin(light_pin, machine.Pin.OUT, value=0)
            except Exception:
                pass

    def init_audio(self):
        try:
            if self._audio_cls is None:
                from quectel import Audio
                self._audio_cls = Audio
            self._audio = self._audio_cls()
            ok = bool(self._audio.init(self._on_audio_event))
            self.audio_ready = ok
            if ok:
                self._apply_volumes(urgent=False)
            return ok
        except Exception as e:
            print("[AUDIO] init skip:", e)
            self.audio_ready = False
            return False

    def ensure_520hz_wav(self, force=False):
        self.tone_520_path = self.storage.audio_path("sg_520hz.wav")
        self.listen_wav_path = self.storage.audio_path("sg_listen.wav")
        expected = sg_dsp.expected_520hz_wav_size()
        if not force:
            cur = self.storage.audio_file_size(self.tone_520_path)
            if cur == expected:
                self.tone_520_ready = True
                return True
        try:
            self.storage.remove_audio(self.tone_520_path)
            freq = int(self.cfg.get("wakeup_freq_hz", 520))
            sz = sg_dsp.generate_520hz_t3_wav_file(
                self.storage.open_audio, self.tone_520_path, freq_hz=freq
            )
            self.tone_520_ready = sz == expected
            print("[AUDIO] Generated %dHz T-3 square WAV: %s (%d bytes)" % (freq, self.tone_520_path, sz))
            return self.tone_520_ready
        except Exception as e:
            print("[AUDIO] Generate 520Hz WAV failed:", e)
            self.tone_520_ready = False
            return False

    def _apply_volumes(self, urgent=False):
        if not self.audio_ready or self._audio is None:
            return
        spk = int(self.cfg.get("wakeup_speaker_vol" if urgent else "normal_speaker_vol", 5))
        tvol = int(self.cfg.get("wakeup_tts_vol", 95))
        tspd = int(self.cfg.get("wakeup_tts_speed", 44))
        try:
            self._audio.set_speaker_volume(spk)
            self._audio.tts_set_volume(tvol)
            self._audio.tts_set_speed(tspd)
        except Exception:
            pass

    def _on_audio_event(self, evt):
        play_end = getattr(self._audio_cls, "PLAY_END", 0)
        play_stop = getattr(self._audio_cls, "PLAY_STOP", 1)
        tts_end = getattr(self._audio_cls, "TTS_END", 2)
        tts_stop = getattr(self._audio_cls, "TTS_STOP", 3)
        if evt in (play_end, play_stop) and self.mode == self.MODE_PLAYING_520:
            self.mode = self.MODE_IDLE
            self._last_end_ms = sg_clock.ticks_ms()
        elif evt in (tts_end, tts_stop) and self.mode == self.MODE_PLAYING_TTS:
            self.mode = self.MODE_IDLE
            self._last_end_ms = sg_clock.ticks_ms()

    def stop_all_audio(self):
        self.alarm_loop_active = False
        self._tts_queue = []
        was_busy = self.mode != self.MODE_IDLE
        if self.audio_ready and self._audio is not None:
            try:
                if self.mode == self.MODE_RECORDING:
                    self._audio.record_stop()
            except Exception:
                pass
            try:
                self._audio.play_stop()
            except Exception:
                pass
            try:
                self._audio.tts_stop()
            except Exception:
                pass
            if was_busy:
                sg_clock.sleep_ms(150)
        self.mode = self.MODE_IDLE
        self._last_end_ms = sg_clock.ticks_ms()

    def start_record_window(self, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        if self.mode != self.MODE_IDLE:
            return False
        self.listen_wav_path = self.storage.audio_path("sg_listen.wav")
        self.storage.remove_audio(self.listen_wav_path)
        if self.audio_ready and self._audio is not None:
            try:
                self._audio.record_start(self.listen_wav_path)
                self.mode = self.MODE_RECORDING
                self._mode_start_ms = now_ms
                return True
            except Exception as e:
                print("[AUDIO] record_start fail:", e)
                self.mode = self.MODE_IDLE
                return False
        # 无硬件仿真模式
        self.mode = self.MODE_RECORDING
        self._mode_start_ms = now_ms
        return True

    def stop_record_window(self):
        if self.mode != self.MODE_RECORDING:
            return False
        if self.audio_ready and self._audio is not None:
            try:
                self._audio.record_stop()
            except Exception as e:
                print("[AUDIO] record_stop warn:", e)
            sg_clock.sleep_ms(120)
        self.mode = self.MODE_IDLE
        self._last_end_ms = sg_clock.ticks_ms()
        return True

    def play_520hz_once(self, urgent=True, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        if not self.tone_520_ready:
            self.ensure_520hz_wav()
        self._apply_volumes(urgent=urgent)
        self.tone_play_count += 1
        if self.audio_ready and self._audio is not None and self.tone_520_ready:
            try:
                self._audio.play_local(self.tone_520_path, False)
                self.mode = self.MODE_PLAYING_520
                self._mode_start_ms = now_ms
                print("[AUDIO] Playing 520Hz T-3 square wave wake-up tone")
                return True
            except Exception as e:
                print("[AUDIO] play_local fail:", e)
                self.mode = self.MODE_IDLE
                return False
        print("[AUDIO][SIM] Playing 520Hz T-3 square wave wake-up tone")
        self._last_end_ms = now_ms
        return True

    def speak(self, text, interrupt=False, urgent=False):
        if not text:
            return
        chunks = split_tts_chunks(text)
        if not chunks:
            return
        if interrupt:
            self.stop_all_audio()
        if urgent:
            self._apply_volumes(urgent=True)
        for seg in chunks:
            self._tts_queue.append(seg)
        self.spoken_log.append({"text": str(text), "ts": sg_clock.unix_now()})
        if len(self.spoken_log) > 20:
            self.spoken_log.pop(0)
        print("[TTS]", text)

    def start_alarm_translation_loop(self, escape_text=None):
        """启动 NFPA 72 520Hz 方波 T-3 唤醒音 + 适老化中文逃生 TTS 交替救命播报循环。"""
        self.stop_all_audio()
        self._last_end_ms = 0
        self.alarm_loop_active = True
        self.alarm_cycles_done = 0
        self._next_alarm_phase = "tone"
        self._escape_text = escape_text or self.cfg.get("escape_tts_text")
        self._apply_volumes(urgent=True)

    def stop_alarm_translation_loop(self):
        self.alarm_loop_active = False
        self.stop_all_audio()

    def poll(self, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()

        # 播放或 TTS 回调超时保护（防止底层事件丢失卡死互斥锁）
        if self.mode == self.MODE_PLAYING_520:
            if sg_clock.ticks_diff(now_ms, self._mode_start_ms) > 5800:
                self.mode = self.MODE_IDLE
                self._last_end_ms = now_ms
            return
        if self.mode == self.MODE_PLAYING_TTS:
            if sg_clock.ticks_diff(now_ms, self._mode_start_ms) > 12000:
                self.mode = self.MODE_IDLE
                self._last_end_ms = now_ms
            return
        if self.mode == self.MODE_RECORDING:
            return

        if self._last_end_ms and sg_clock.ticks_diff(now_ms, self._last_end_ms) < 220:
            return

        # 优先消费排队的 TTS 分句
        if self._tts_queue:
            seg = self._tts_queue.pop(0)
            if self.audio_ready and self._audio is not None:
                try:
                    self._audio.tts_play(seg)
                    self.mode = self.MODE_PLAYING_TTS
                    self._mode_start_ms = now_ms
                except Exception as e:
                    print("[TTS] play warn:", e)
                    self.mode = self.MODE_IDLE
                    self._last_end_ms = now_ms
            else:
                self._last_end_ms = now_ms
            return

        # 告警交替循环：先播 520Hz 低频方波 T-3 -> 再播中文逃生指引 TTS
        if self.alarm_loop_active:
            max_cycles = int(self.cfg.get("wakeup_cycles_max", 12))
            if self.alarm_cycles_done >= max_cycles:
                self.alarm_loop_active = False
                return
            if self._next_alarm_phase == "tone":
                self._next_alarm_phase = "tts"
                self.play_520hz_once(urgent=True, now_ms=now_ms)
            else:
                self._next_alarm_phase = "tone"
                self.alarm_cycles_done += 1
                self.speak(self._escape_text, interrupt=False, urgent=True)
                if self._tts_queue:
                    seg = self._tts_queue.pop(0)
                    if self.audio_ready and self._audio is not None:
                        try:
                            self._audio.tts_play(seg)
                            self.mode = self.MODE_PLAYING_TTS
                            self._mode_start_ms = now_ms
                        except Exception as e:
                            print("[TTS] play warn:", e)
                            self.mode = self.MODE_IDLE
                            self._last_end_ms = now_ms
                    else:
                        self._last_end_ms = now_ms

    def _set_pins(self, g, b, r, shaker=0, escape_light=0):
        for pin, val in (
            (self.led_g, g),
            (self.led_b, b),
            (self.led_r, r),
            (self.ext_shaker, shaker),
            (self.ext_escape_light, escape_light),
        ):
            if pin is not None:
                try:
                    pin.value(1 if val else 0)
                except Exception:
                    pass

    def update_indicators(self, fsm_state, net_online, is_dark=False, now_ms=None):
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        period = 200 if fsm_state in (sg_config.STATE_ALARM_TRANSLATE, sg_config.STATE_VERIFY) else 600
        if sg_clock.ticks_diff(now_ms, self._last_blink_ms) >= period:
            self._last_blink_ms = now_ms
            self._blink_phase = not self._blink_phase
        p = self._blink_phase

        if fsm_state == sg_config.STATE_ALARM_TRANSLATE:
            # 红灯 200ms 爆闪 + 枕下震动马达/强光爆闪联动 + 应急逃生照明常亮
            self._set_pins(0, 0, 1 if p else 0, shaker=1 if p else 0, escape_light=1)
        elif fsm_state == sg_config.STATE_VERIFY:
            self._set_pins(0, 1 if p else 0, 1 if not p else 0, shaker=0, escape_light=1 if is_dark else 0)
        elif fsm_state == sg_config.STATE_IN_CALL:
            self._set_pins(1 if p else 0, 1, 0, shaker=0, escape_light=1 if is_dark else 0)
        elif fsm_state == sg_config.STATE_SELF_TEST:
            self._set_pins(1, 1 if p else 0, 0, shaker=1 if p else 0, escape_light=1)
        elif fsm_state == sg_config.STATE_ACK_MUTED:
            self._set_pins(1 if p else 0, 0, 0, shaker=0, escape_light=1 if is_dark else 0)
        else:
            # MONITOR 待机：4G 在线绿灯常亮，离线蓝红慢闪提醒
            if net_online:
                self._set_pins(1, 0, 0, shaker=0, escape_light=0)
            else:
                self._set_pins(0, 1 if p else 0, 1 if not p else 0, shaker=0, escape_light=0)

    def deinit(self):
        self.stop_all_audio()
        self._set_pins(0, 0, 0, 0, 0)
        if self._audio is not None and self.audio_ready:
            try:
                self._audio.deinit()
            except Exception:
                pass
        self.audio_ready = False
