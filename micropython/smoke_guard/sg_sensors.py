# sg_sensors.py - AHT20 温升追踪 + GL5528 火光闪烁高频采样 + LIS2DH12 移位防呆 + SW 按键 + 多源融合判定

import math
import sg_clock

try:
    import machine
except ImportError:
    machine = None

_GRAVITY = 9.80665


class SmokeGuardSensors:
    """
    非侵入多源防误报传感器融合模块：
    - AHT20-F (I2C1 0x38): 追踪 60 秒室温滚动基线，识别异常温升（ΔT >= 2.0℃）或高温（>= 46℃）；
    - GL5528 光敏电阻 (PC5 ADC): 下臂分压结构（光越亮电压越低），通过 16 点突发采样捕捉夜间火光闪烁 (Vpp) 与暗室突亮；
    - LIS2DH12TR (I2C1 0x19): 检测守夜人是否意外跌落或偏离安装姿态；
    - 板载蓝色用户键 SW (PC13): 60ms 消抖，短按自检/消音确认安全，长按 2.0s 触发全链路消防演练。
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.i2c = None
        self.aht_addr = 0x38
        self.imu_addr = 0x19
        self.has_aht = False
        self.has_imu = False
        self.ldr_adc = None
        self.sw_pin = None

        # 环境滚动基线（防慢变化空调/日光误报）
        self.temp_baseline_c = None
        self.light_baseline_v = None
        self.is_dark = False
        self._baseline_samples_t = []
        self._baseline_samples_l = []

        # 安装姿态基准（单位重力向量）
        self.imu_baseline = (0.0, 0.0, 1.0)
        self.last_tilt_deg = 0.0

        # 按键消抖与长按状态
        self._sw_raw = False
        self._sw_stable = False
        self._sw_change_ms = 0
        self._sw_press_ms = 0
        self._sw_long_fired = False

        # 最近一次采样快照
        self.last_env = {
            "temp_c": None,
            "humidity_rh": None,
            "temp_baseline_c": None,
            "temp_delta_c": 0.0,
            "thermal_alert": False,
            "light_v": None,
            "light_baseline_v": None,
            "flicker_vpp": 0.0,
            "light_drop_v": 0.0,
            "flame_flicker_alert": False,
            "is_dark": False,
            "tilt_deg": 0.0,
            "displaced_alert": False,
            "voltage_v": 3.30,
        }

        if machine is not None:
            self._init_hardware()

    def _init_hardware(self):
        try:
            self.i2c = machine.I2C(1, freq=400000)
            found = self.i2c.scan()
            if self.aht_addr in found:
                self.has_aht = True
                try:
                    self.i2c.writeto(self.aht_addr, b"\xBE\x08\x00")
                    sg_clock.sleep_ms(20)
                except Exception:
                    pass
            if self.imu_addr in found:
                self.has_imu = True
                try:
                    # 50Hz XYZ 使能 + ±4g 高分辨率模式
                    self.i2c.writeto_mem(self.imu_addr, 0x20, b"\x47")
                    self.i2c.writeto_mem(self.imu_addr, 0x23, b"\x98")
                except Exception:
                    pass
        except Exception as e:
            print("[SENS] I2C init skip:", e)

        try:
            self.ldr_adc = machine.ADC(machine.Pin("C5"))
        except Exception as e:
            print("[SENS] LDR ADC skip:", e)

        try:
            self.sw_pin = machine.Pin("SW", machine.Pin.IN)
        except Exception:
            self.sw_pin = None

        self.calibrate_baselines()

    def read_aht20(self):
        if not self.has_aht or self.i2c is None:
            return None, None
        try:
            self.i2c.writeto(self.aht_addr, b"\xAC\x33\x00")
            sg_clock.sleep_ms(80)
            raw = self.i2c.readfrom(self.aht_addr, 6)
            if len(raw) < 6:
                return None, None
            hum_raw = ((raw[1] << 12) | (raw[2] << 4) | (raw[3] >> 4)) & 0xFFFFF
            tmp_raw = (((raw[3] & 0x0F) << 16) | (raw[4] << 8) | raw[5]) & 0xFFFFF
            hum = round((hum_raw * 100.0) / 1048576.0, 1)
            tmp = round((tmp_raw * 200.0) / 1048576.0 - 50.0, 2)
            return tmp, hum
        except Exception:
            return None, None

    def read_ldr_voltage_once(self):
        if self.ldr_adc is None:
            return None
        try:
            raw12 = (self.ldr_adc.read_u16() >> 4) & 0x0FFF
            return round((raw12 * 3.3) / 4095.0, 3)
        except Exception:
            return None

    def read_ldr_burst(self, samples=12, gap_ms=18):
        """200ms 突发采样检测火光闪烁峰峰值 (Vpp) 与平均亮度电压（GL5528 光越亮电压越低）。"""
        if self.ldr_adc is None:
            return None, 0.0
        vals = []
        for idx in range(samples):
            v = self.read_ldr_voltage_once()
            if v is not None:
                vals.append(v)
            if idx + 1 < samples and gap_ms > 0:
                sg_clock.sleep_ms(gap_ms)
        if not vals:
            return None, 0.0
        avg_v = sum(vals) / float(len(vals))
        vpp = max(vals) - min(vals)
        return round(avg_v, 3), round(vpp, 3)

    def read_imu_accel(self):
        if not self.has_imu or self.i2c is None:
            return None
        try:
            raw = self.i2c.readfrom_mem(self.imu_addr, 0x28 | 0x80, 6)
            if len(raw) < 6:
                return None
            out = []
            for i in range(0, 6, 2):
                v = raw[i] | (raw[i + 1] << 8)
                if v >= 32768:
                    v -= 65536
                # ±4g 高分辨率 12-bit 左对齐: 2mg/LSB -> /16 * 0.002 * g
                out.append((v >> 4) * 0.002 * _GRAVITY)
            return tuple(out)
        except Exception:
            return None

    def calibrate_baselines(self):
        t, _ = self.read_aht20()
        if t is not None:
            self.temp_baseline_c = t
            self._baseline_samples_t = [t]
        lv, _ = self.read_ldr_burst(samples=6, gap_ms=10)
        if lv is not None:
            self.light_baseline_v = lv
            self._baseline_samples_l = [lv]
            self.is_dark = lv >= float(self.cfg.get("dark_threshold_v", 2.35))
        acc = self.read_imu_accel()
        if acc is not None:
            mag = math.sqrt(acc[0] * acc[0] + acc[1] * acc[1] + acc[2] * acc[2])
            if mag > 1.0:
                self.imu_baseline = (acc[0] / mag, acc[1] / mag, acc[2] / mag)
                self.last_tilt_deg = 0.0

    def sample_environment(self, update_baseline=True, burst_light=True):
        t, h = self.read_aht20()
        if burst_light:
            lv, vpp = self.read_ldr_burst(samples=12, gap_ms=16)
        else:
            lv = self.read_ldr_voltage_once()
            vpp = 0.0
        acc = self.read_imu_accel()
        return self.evaluate_readings(
            temp_c=t,
            humidity_rh=h,
            light_v=lv,
            flicker_vpp=vpp,
            accel=acc,
            update_baseline=update_baseline,
        )

    def evaluate_readings(
        self,
        temp_c=None,
        humidity_rh=None,
        light_v=None,
        flicker_vpp=0.0,
        accel=None,
        update_baseline=True,
    ):
        temp_delta = 0.0
        thermal_alert = False
        if temp_c is not None:
            if self.temp_baseline_c is None:
                self.temp_baseline_c = temp_c
            temp_delta = round(float(temp_c) - float(self.temp_baseline_c), 2)
            if temp_delta >= float(self.cfg.get("temp_rise_c", 2.0)) or float(temp_c) >= float(
                self.cfg.get("temp_high_c", 46.0)
            ):
                thermal_alert = True
            elif update_baseline:
                # 缓慢追踪正常室温变化（EMA 0.08），防止白天自然升温误判
                self.temp_baseline_c = round(self.temp_baseline_c * 0.92 + float(temp_c) * 0.08, 2)

        light_drop = 0.0
        flame_alert = False
        if light_v is not None:
            if self.light_baseline_v is None:
                self.light_baseline_v = light_v
            # 施密特迟滞判断暗室/夜间态
            dark_th = float(self.cfg.get("dark_threshold_v", 2.35))
            bright_th = float(self.cfg.get("bright_threshold_v", 2.05))
            if not self.is_dark and light_v >= dark_th:
                self.is_dark = True
            elif self.is_dark and light_v <= bright_th:
                self.is_dark = False

            # GL5528 下臂分压：电压骤降表示突然出现强光/火光
            light_drop = round(max(0.0, float(self.light_baseline_v) - float(light_v)), 3)
            if float(flicker_vpp) >= float(self.cfg.get("flame_flicker_vpp", 0.22)):
                flame_alert = True
            elif self.light_baseline_v >= dark_th - 0.15 and light_drop >= float(self.cfg.get("light_drop_v", 0.45)):
                flame_alert = True
            elif update_baseline:
                self.light_baseline_v = round(self.light_baseline_v * 0.90 + float(light_v) * 0.10, 3)

        tilt_deg = self.last_tilt_deg
        displaced_alert = False
        if accel is not None:
            ax, ay, az = accel
            mag = math.sqrt(ax * ax + ay * ay + az * az)
            if mag > 1.0:
                bx, by, bz = self.imu_baseline
                dot = (ax * bx + ay * by + az * bz) / mag
                if dot > 1.0:
                    dot = 1.0
                elif dot < -1.0:
                    dot = -1.0
                tilt_deg = round(math.degrees(math.acos(dot)), 1)
                self.last_tilt_deg = tilt_deg
                if bool(self.cfg.get("enable_displacement_guard", True)) and tilt_deg >= float(
                    self.cfg.get("tilt_alarm_deg", 40.0)
                ):
                    displaced_alert = True

        self.last_env = {
            "temp_c": round(float(temp_c), 2) if temp_c is not None else None,
            "humidity_rh": round(float(humidity_rh), 1) if humidity_rh is not None else None,
            "temp_baseline_c": self.temp_baseline_c,
            "temp_delta_c": temp_delta,
            "thermal_alert": thermal_alert,
            "light_v": round(float(light_v), 3) if light_v is not None else None,
            "light_baseline_v": self.light_baseline_v,
            "flicker_vpp": round(float(flicker_vpp), 3),
            "light_drop_v": light_drop,
            "flame_flicker_alert": flame_alert,
            "is_dark": self.is_dark,
            "tilt_deg": tilt_deg,
            "displaced_alert": displaced_alert,
            "voltage_v": 3.30,
        }
        return self.last_env

    def poll_button(self, now_ms=None, pressed_override=None):
        """
        60ms 硬件消抖按键轮询，返回 None / 'short_press' / 'long_press'。
        - 正常待机短按：播放 520Hz 唤醒示范音并播报守护状态；
        - 告警中短按：老人按下确认已清醒/安全，停止本地蜂鸣并上报家属；
        - 长按 >= 2.0s：触发全链路消防演练。
        """
        if now_ms is None:
            now_ms = sg_clock.ticks_ms()
        if pressed_override is not None:
            raw = bool(pressed_override)
        elif self.sw_pin is not None:
            raw = bool(self.sw_pin.value())
        else:
            return None

        if raw != self._sw_raw:
            self._sw_raw = raw
            self._sw_change_ms = now_ms

        if sg_clock.ticks_diff(now_ms, self._sw_change_ms) >= 60:
            if raw != self._sw_stable:
                self._sw_stable = raw
                if raw:
                    self._sw_press_ms = now_ms
                    self._sw_long_fired = False
                else:
                    if not self._sw_long_fired and self._sw_press_ms:
                        self._sw_press_ms = 0
                        return "short_press"
                    self._sw_press_ms = 0
            elif raw and not self._sw_long_fired:
                hold_ms = int(self.cfg.get("drill_hold_ms", 2000))
                if sg_clock.ticks_diff(now_ms, self._sw_press_ms) >= hold_ms:
                    self._sw_long_fired = True
                    return "long_press"
        return None


def compute_fusion_verdict(acoustic_res, env_res, cfg, consecutive_hits=0):
    """
    多传感器融合防误报核心判定器（Goertzel 3.1kHz T-3 + AHT20 温升 + GL5528 火光闪烁 + 双窗复核）：
    返回 {confidence, severity, action, reasons, false_alarm_rejected}
    """
    a_score = int(acoustic_res.get("acoustic_score", 0))
    ctype = str(acoustic_res.get("cadence_type", "ambient"))
    reasons = []

    if ctype == "t3_cadence":
        reasons.append("检测到 %dHz 标准 T-3 烟感脉冲节拍 (%d 脉冲)" % (
            int(acoustic_res.get("peak_freq_hz", 3100)),
            int(acoustic_res.get("pulse_count", 0)),
        ))
    elif ctype == "continuous_3100":
        reasons.append("检测到 %dHz 持续窄带高能蜂鸣 (SNR %.1fdB)" % (
            int(acoustic_res.get("peak_freq_hz", 3100)),
            float(acoustic_res.get("snr_db_peak", 0.0)),
        ))
    elif ctype == "single_pulse":
        reasons.append("捕捉到单次 3.1kHz 疑似窄带脉冲，进入双窗复核")

    bonus = 0
    if env_res.get("thermal_alert"):
        bonus += 18
        reasons.append("AHT20 异常温升/高温 (%.1f°C, ΔT=%+.1f°C)" % (
            float(env_res.get("temp_c") or 0.0),
            float(env_res.get("temp_delta_c") or 0.0),
        ))
    if env_res.get("flame_flicker_alert"):
        bonus += 15
        reasons.append("GL5528 捕捉异常火光闪烁/突亮 (Vpp=%.2fV)" % (
            float(env_res.get("flicker_vpp") or 0.0),
        ))
    if consecutive_hits >= 1 and a_score >= 35:
        bonus += 22
        reasons.append("连续两窗复核均命中 3.1kHz 烟感特征")

    # 若无任何 3.1kHz 声学信号，纯环境温升+火光双极危才直接告警，否则仅记录环境异常
    if a_score < 20:
        if env_res.get("thermal_alert") and env_res.get("flame_flicker_alert"):
            confidence = 76
            reasons.append("温升与火光双重极危并发")
        else:
            confidence = min(30, a_score + (bonus // 2))
    else:
        confidence = min(100, a_score + bonus)

    alarm_th = int(cfg.get("alarm_confidence_threshold", 68))
    verify_th = int(cfg.get("verify_confidence_threshold", 44))

    false_alarm_rejected = False
    if confidence >= alarm_th:
        if env_res.get("thermal_alert") or env_res.get("flame_flicker_alert") or confidence >= 88:
            severity = "critical"
        else:
            severity = "high"
        action = "trigger_alarm"
    elif confidence >= verify_th:
        severity = "verify"
        action = "verify_window"
    else:
        severity = "normal"
        action = "ignore"
        if int(acoustic_res.get("rms_peak", 0)) >= int(cfg.get("min_rms", 260)) * 2 and a_score < 20:
            false_alarm_rejected = True
            reasons.append("宽带或低频噪声（如电视/炒菜/人声）已被 Goertzel 带外抑制过滤")

    return {
        "confidence": int(confidence),
        "severity": severity,
        "action": action,
        "reasons": reasons,
        "false_alarm_rejected": false_alarm_rejected,
    }
