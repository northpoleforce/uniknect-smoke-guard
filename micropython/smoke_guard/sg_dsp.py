# sg_dsp.py - STM32 Cortex-M4 本地多频点 Goertzel 声学检测 + ISO 8201 T-3 节拍解析 + NFPA 72 520Hz 方波合成
# 兼容 STM32 MicroPython 与桌面 CPython（用于本地单元测试、无硬件仿真与云端录音复核）

import array
import math
import struct

try:
    import gc
except Exception:
    gc = None


def build_wav_header(data_bytes, sample_rate=8000, channels=1, bits=16):
    byte_rate = sample_rate * channels * (bits // 8)
    block_align = channels * (bits // 8)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + int(data_bytes),
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits,
        b"data",
        int(data_bytes),
    )


def generate_520hz_t3_wav_file(open_fn, path, freq_hz=520, sample_rate=8000, amplitude=25000):
    """
    合成符合 NFPA 72 Section 18.4.6 与 ISO 8201 Temporal-3 (T-3) 规范的 520Hz 低频方波唤醒 WAV：
    - 波形：520Hz 方波（富含 520 / 1560 / 2600 / 3640Hz 奇次谐波，显著提升老年听损者睡眠唤醒率）
    - 节拍：0.5s 响 / 0.5s 停 / 0.5s 响 / 0.5s 停 / 0.5s 响 / 1.5s 停（完整 4.0s 周期，64,044 字节）
    - 当 freq_hz == 520 且 sample_rate == 8000 时，200 采样 = 25ms = 13.0000 个精确整数周期，零相位漂移！
    分块写入（每次 400 字节），RAM 占用低于 2KB。
    """
    block_samples = 200  # 25ms @ 8kHz
    # 0.5s ON (20), 0.5s OFF (20), 0.5s ON (20), 0.5s OFF (20), 0.5s ON (20), 1.5s OFF (60) => 160 blocks = 4.0s
    cadence_blocks = ((True, 20), (False, 20), (True, 20), (False, 20), (True, 20), (False, 60))
    total_blocks = 160
    data_bytes = total_blocks * block_samples * 2
    hdr = build_wav_header(data_bytes, sample_rate=sample_rate, channels=1, bits=16)

    blk_off = bytearray(block_samples * 2)
    blk_on = bytearray(block_samples * 2)
    exact_520 = (int(freq_hz) == 520 and int(sample_rate) == 8000)
    if exact_520:
        for i in range(block_samples):
            val = amplitude if ((i * 13) % 200) < 100 else -amplitude
            struct.pack_into("<h", blk_on, i * 2, val)

    phase = 0.0
    step = float(freq_hz) / float(sample_rate)
    with open_fn(path, "w") as f:
        f.write(hdr)
        for is_on, count in cadence_blocks:
            for _ in range(count):
                if not is_on:
                    f.write(blk_off)
                elif exact_520:
                    f.write(blk_on)
                else:
                    for i in range(block_samples):
                        val = amplitude if phase < 0.5 else -amplitude
                        struct.pack_into("<h", blk_on, i * 2, val)
                        phase += step
                        if phase >= 1.0:
                            phase -= 1.0
                    f.write(blk_on)
    return 44 + data_bytes


def expected_520hz_wav_size():
    return 44 + 160 * 200 * 2  # 64,044 bytes


def generate_synthetic_wav_file(
    open_fn,
    path,
    kind="t3_3100",
    freq_hz=3100,
    duration_s=2.8,
    sample_rate=8000,
    tone_amp=14000,
    noise_amp=300,
):
    """
    分块流式合成 8kHz/16-bit 测试 WAV 直接写入 UFS/SD（每次仅分配 400 字节块），
    彻底避免 STM32F413 一次性分配 44.8KB 连续 RAM 触发 MemoryError！
    """
    n_samples = int(duration_s * sample_rate)
    data_bytes = n_samples * 2
    hdr = build_wav_header(data_bytes, sample_rate=sample_rate)
    block_n = 200  # 400 bytes per write
    blk = bytearray(block_n * 2)
    seed = 2463534242
    two_pi = 2.0 * math.pi
    inv_sr = 1.0 / float(sample_rate)
    idx = 0
    with open_fn(path, "w") as f:
        f.write(hdr)
        while idx < n_samples:
            cnt = block_n if (n_samples - idx) >= block_n else (n_samples - idx)
            for j in range(cnt):
                i = idx + j
                seed = (1664525 * seed + 1013904223) & 0xFFFFFFFF
                rn = ((seed >> 16) - 32768) / 32768.0
                t = float(i) * inv_sr
                sig = rn * noise_amp
                if kind == "t3_3100":
                    cyc = t % 4.0
                    on = (0.10 <= cyc < 0.60) or (1.10 <= cyc < 1.60) or (2.10 <= cyc < 2.60)
                    if on:
                        sig += tone_amp * math.sin(two_pi * freq_hz * t)
                elif kind == "continuous_3100":
                    if 0.15 <= t <= duration_s - 0.15:
                        sig += tone_amp * math.sin(two_pi * freq_hz * t)
                elif kind == "kitchen_noise":
                    sig += (
                        4200.0 * math.sin(two_pi * 450.0 * t)
                        + 5500.0 * math.sin(two_pi * 1000.0 * t)
                        + 3800.0 * math.sin(two_pi * 1850.0 * t)
                        + rn * 4800.0
                    )
                elif kind == "low_520_t3":
                    cyc = t % 4.0
                    on = (0.10 <= cyc < 0.60) or (1.10 <= cyc < 1.60) or (2.10 <= cyc < 2.60)
                    if on:
                        ph = (t * 520.0) % 1.0
                        sig += tone_amp if ph < 0.5 else -tone_amp
                else:
                    sig = rn * 90.0
                iv = int(sig)
                if iv > 32767:
                    iv = 32767
                elif iv < -32768:
                    iv = -32768
                struct.pack_into("<h", blk, j * 2, iv)
            f.write(blk if cnt == block_n else memoryview(blk)[: cnt * 2])
            idx += cnt
    return 44 + data_bytes


def generate_synthetic_wav_bytes(
    kind="t3_3100",
    freq_hz=3100,
    duration_s=2.8,
    sample_rate=8000,
    tone_amp=14000,
    noise_amp=300,
):
    """
    生成用于单元测试、云端演示与板端自测的 8kHz/16-bit PCM WAV 字节流：
    - t3_3100: 标准 3.1kHz ISO 8201 T-3 烟感蜂鸣（0.5s 响 / 0.5s 停 × 3）
    - continuous_3100: 持续鸣响型 3.1kHz 老式报警器
    - kitchen_noise: 模拟炒菜/电视宽带与 900~1800Hz 干扰噪声（应被抗误报拦截）
    - ambient_quiet: 夜间卧室安静底噪
    - low_520_t3: 520Hz 低频方波 T-3（验证不会触发自激误报）
    """
    n_samples = int(duration_s * sample_rate)
    data = bytearray(n_samples * 2)
    # 确定性伪随机线性同余噪声（MicroPython / CPython 一致）
    seed = 2463534242
    two_pi = 2.0 * math.pi
    for i in range(n_samples):
        seed = (1664525 * seed + 1013904223) & 0xFFFFFFFF
        rn = ((seed >> 16) - 32768) / 32768.0
        t = float(i) / float(sample_rate)
        sig = rn * noise_amp

        if kind == "t3_3100":
            cyc = t % 4.0
            on = (0.10 <= cyc < 0.60) or (1.10 <= cyc < 1.60) or (2.10 <= cyc < 2.60)
            if on:
                sig += tone_amp * math.sin(two_pi * freq_hz * t)
        elif kind == "continuous_3100":
            if 0.15 <= t <= duration_s - 0.15:
                sig += tone_amp * math.sin(two_pi * freq_hz * t)
        elif kind == "kitchen_noise":
            # 模拟人声/电视 450Hz + 1000Hz + 1850Hz + 较强宽带炒菜油烟声
            sig += (
                4200.0 * math.sin(two_pi * 450.0 * t)
                + 5500.0 * math.sin(two_pi * 1000.0 * t)
                + 3800.0 * math.sin(two_pi * 1850.0 * t)
                + rn * 4800.0
            )
        elif kind == "low_520_t3":
            cyc = t % 4.0
            on = (0.10 <= cyc < 0.60) or (1.10 <= cyc < 1.60) or (2.10 <= cyc < 2.60)
            if on:
                ph = (t * 520.0) % 1.0
                sig += tone_amp if ph < 0.5 else -tone_amp
        else:
            # ambient_quiet
            sig = rn * 90.0

        iv = int(sig)
        if iv > 32767:
            iv = 32767
        elif iv < -32768:
            iv = -32768
        struct.pack_into("<h", data, i * 2, iv)
    return build_wav_header(len(data), sample_rate=sample_rate) + bytes(data)


def _goertzel_power(samples, n, coeff):
    s1 = 0.0
    s2 = 0.0
    for idx in range(n):
        s0 = samples[idx] + coeff * s1 - s2
        s2 = s1
        s1 = s0
    p = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return p if p > 0.0 else 0.0


def _analyze_pulses(on_flags, frame_ms, cfg):
    """从逐帧 TONE_ON 布尔序列中提取脉冲段与间隔，并对 ISO 8201 T-3 节拍打分。"""
    n = len(on_flags)
    if n == 0:
        return {
            "cadence_type": "ambient",
            "pulse_count": 0,
            "t3_pulse_matches": 0,
            "t3_gap_matches": 0,
            "on_durations_ms": [],
            "off_durations_ms": [],
            "total_on_ms": 0,
            "max_on_ms": 0,
        }

    # 单帧毛刺平滑（去除 50ms 偶发单帧跌落或单帧尖峰）
    smoothed = list(on_flags)
    for i in range(1, n - 1):
        if smoothed[i - 1] and smoothed[i + 1] and not smoothed[i]:
            smoothed[i] = True
        elif (not smoothed[i - 1]) and (not smoothed[i + 1]) and smoothed[i]:
            smoothed[i] = False

    runs = []
    cur_val = smoothed[0]
    cur_len = 1
    for i in range(1, n):
        if smoothed[i] == cur_val:
            cur_len += 1
        else:
            runs.append((cur_val, cur_len * frame_ms))
            cur_val = smoothed[i]
            cur_len = 1
    runs.append((cur_val, cur_len * frame_ms))

    on_durs = []
    off_durs = []
    for idx, (val, dur) in enumerate(runs):
        if val:
            if dur >= 100:
                on_durs.append(dur)
        else:
            # 仅统计两个有效鸣响脉冲之间的静音间隔（排除首尾静音）
            if idx > 0 and idx < len(runs) - 1 and runs[idx - 1][0] and runs[idx + 1][0]:
                off_durs.append(dur)

    on_min = int(cfg.get("t3_on_min_ms", 240))
    on_max = int(cfg.get("t3_on_max_ms", 880))
    off_min = int(cfg.get("t3_off_min_ms", 180))
    off_max = int(cfg.get("t3_off_max_ms", 1950))

    t3_on = sum(1 for d in on_durs if on_min <= d <= on_max)
    t3_off = sum(1 for d in off_durs if off_min <= d <= off_max)
    total_on_ms = sum(on_durs)
    max_on_ms = max(on_durs) if on_durs else 0

    if t3_on >= 2 and t3_off >= 1:
        cadence_type = "t3_cadence"
    elif max_on_ms >= 1150:
        cadence_type = "continuous_3100"
    elif len(on_durs) >= 1 and max_on_ms >= on_min:
        cadence_type = "single_pulse"
    else:
        cadence_type = "ambient"

    return {
        "cadence_type": cadence_type,
        "pulse_count": len(on_durs),
        "t3_pulse_matches": t3_on,
        "t3_gap_matches": t3_off,
        "on_durations_ms": on_durs[:6],
        "off_durations_ms": off_durs[:6],
        "total_on_ms": total_on_ms,
        "max_on_ms": max_on_ms,
    }


def analyze_wav_stream(read_fn, total_bytes, cfg=None):
    """
    流式分析 8kHz / 16-bit 单声道 WAV 录音（每步读取 800 字节 = 50ms 帧，取前 80 采样 = 10ms 跑 6 频点 Goertzel）：
    - 80 采样 @ 8kHz 频点带宽 100Hz，目标三频点 3000/3100/3200Hz 相邻之和对 2950~3250Hz 任意烟感捕获率 ≥ 80%（零盲区）
    - 对照抑制频点：520Hz（防自激）、1000Hz（人声/电视）、2000Hz（宽带中频干扰）
    - 全程零整文件加载，RAM 占用 < 6KB，STM32F413 单窗分析耗时 < 1 秒！
    """
    if cfg is None:
        cfg = {}
    sr = int(cfg.get("sample_rate_hz", 8000))
    min_rms = float(cfg.get("min_rms", 260))
    min_ratio = float(cfg.get("min_tone_ratio", 0.40))
    min_snr = float(cfg.get("min_snr_db", 8.5))

    # 跳过标准 44 字节 RIFF/WAVE 头（兼容实际头长与简单检查）
    hdr = read_fn(44)
    if not hdr or len(hdr) < 44:
        return {
            "ok": False,
            "error": "empty_wav",
            "acoustic_score": 0,
            "cadence_type": "ambient",
            "peak_freq_hz": 0,
            "rms_peak": 0,
            "tone_ratio_peak": 0.0,
            "snr_db_peak": 0.0,
            "pulse_count": 0,
            "envelope_rms": [],
            "envelope_3k": [],
            "spectrum_bands": {},
        }

    if hdr[:4] == b"RIFF" and len(hdr) >= 28:
        try:
            wav_sr = struct.unpack("<I", hdr[24:28])[0]
            if 4000 <= wav_sr <= 16000:
                sr = wav_sr
        except Exception:
            pass

    frame_samples = 400  # 50ms @ 8kHz
    frame_bytes = frame_samples * 2
    frame_ms = int(round(1000.0 * frame_samples / float(sr)))
    win_n = 80  # 10ms Goertzel 窗（主瓣宽度 100Hz，3000/3100/3200 无盲区覆盖）
    two_pi = 2.0 * math.pi

    freqs = (520, 1000, 2000, 3000, 3100, 3200)
    coeffs = tuple(2.0 * math.cos(two_pi * float(f) / float(sr)) for f in freqs)

    on_flags = []
    env_rms = []
    env_3k = []
    band_sums = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    active_frames = 0
    on_band_sums = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    on_frames = 0
    rms_peak = 0.0
    ratio_peak = 0.0
    snr_peak = -20.0
    frames_processed = 0
    max_frames = 85  # 上限 4.25s

    while frames_processed < max_frames:
        chunk = read_fn(frame_bytes)
        if not chunk or len(chunk) < win_n * 2:
            break
        frames_processed += 1

        # 仅解析前 win_n 个 int16 采样（零大对象分配）
        raw_win = chunk[: win_n * 2]
        samples = array.array("h", raw_win)

        # 去直流偏置 + 计算总能量与 RMS
        mean_val = 0.0
        for idx in range(win_n):
            mean_val += samples[idx]
        mean_val /= float(win_n)

        centered = [0.0] * win_n
        e_tot = 0.0
        for idx in range(win_n):
            v = float(samples[idx]) - mean_val
            centered[idx] = v
            e_tot += v * v

        rms = math.sqrt(e_tot / float(win_n))
        if rms > rms_peak:
            rms_peak = rms

        norm_div = float(win_n) * e_tot + 1.0
        p0 = _goertzel_power(centered, win_n, coeffs[0])  # 520Hz
        p1 = _goertzel_power(centered, win_n, coeffs[1])  # 1000Hz
        p2 = _goertzel_power(centered, win_n, coeffs[2])  # 2000Hz
        p3 = _goertzel_power(centered, win_n, coeffs[3])  # 3000Hz
        p4 = _goertzel_power(centered, win_n, coeffs[4])  # 3100Hz
        p5 = _goertzel_power(centered, win_n, coeffs[5])  # 3200Hz

        # 归一化能量比（Parseval: 2*P / (N*E)）
        r0 = (2.0 * p0) / norm_div
        r1 = (2.0 * p1) / norm_div
        r2 = (2.0 * p2) / norm_div
        r3 = (2.0 * p3) / norm_div
        r4 = (2.0 * p4) / norm_div
        r5 = (2.0 * p5) / norm_div

        # 相邻两频点融合能量（避免 3050Hz / 3150Hz 位于频点中间产生滚降）
        pair_a = r3 + r4
        pair_b = r4 + r5
        alarm_ratio = pair_a if pair_a >= pair_b else pair_b
        if alarm_ratio > 1.0:
            alarm_ratio = 1.0

        alarm_p = max(p3, p4, p5)
        reject_p = max(p0 * 0.85, p1, p2, (e_tot * win_n) * 0.0025 + 1.0)
        snr_db = 10.0 * math.log10((alarm_p + 1.0) / (reject_p + 1.0))

        # 帧级 3.1kHz 窄带判据：响度 + 窄带集中度 + 带外抑制比 + 非 520Hz 自激
        is_on = (
            rms >= min_rms
            and alarm_ratio >= min_ratio
            and snr_db >= min_snr
            and r0 < 0.35
        )
        on_flags.append(is_on)

        if rms >= min_rms * 0.5:
            active_frames += 1
            band_sums[0] += r0
            band_sums[1] += r1
            band_sums[2] += r2
            band_sums[3] += r3
            band_sums[4] += r4
            band_sums[5] += r5

        if is_on:
            on_frames += 1
            on_band_sums[0] += r0
            on_band_sums[1] += r1
            on_band_sums[2] += r2
            on_band_sums[3] += r3
            on_band_sums[4] += r4
            on_band_sums[5] += r5
            if alarm_ratio > ratio_peak:
                ratio_peak = alarm_ratio
            if snr_db > snr_peak:
                snr_peak = snr_db
        else:
            if alarm_ratio > ratio_peak and rms >= min_rms * 0.5:
                ratio_peak = alarm_ratio
            if snr_db > snr_peak and rms >= min_rms * 0.5:
                snr_peak = snr_db

        # 量化包络（0~100）供 4G MQTT 轻量上报与前端波形绘制
        rms_q = int(min(100, (rms / 12000.0) * 100.0))
        k3_q = int(min(100, (rms * alarm_ratio / 10000.0) * 100.0))
        env_rms.append(rms_q)
        env_3k.append(k3_q)

    pulse_info = _analyze_pulses(on_flags, frame_ms, cfg)
    denom = float(on_frames if on_frames > 0 else max(1, active_frames))
    ref_sums = on_band_sums if on_frames > 0 else band_sums
    spectrum_bands = {
        "520": round((ref_sums[0] / denom) * 100.0, 1),
        "1000": round((ref_sums[1] / denom) * 100.0, 1),
        "2000": round((ref_sums[2] / denom) * 100.0, 1),
        "3000": round((ref_sums[3] / denom) * 100.0, 1),
        "3100": round((ref_sums[4] / denom) * 100.0, 1),
        "3200": round((ref_sums[5] / denom) * 100.0, 1),
    }

    # 3000/3100/3200 质心估计精确峰值频率
    w3 = ref_sums[3] + ref_sums[4] + ref_sums[5]
    if on_frames > 0 and w3 > 0.001:
        peak_freq_hz = int(round((3000.0 * ref_sums[3] + 3100.0 * ref_sums[4] + 3200.0 * ref_sums[5]) / w3))
    else:
        peak_freq_hz = 0

    # 综合声学置信度评分（满分 80 分，剩余 20+ 分由 AHT20 温升与 GL5528 火光闪烁融合提供）
    score = 0
    ctype = pulse_info["cadence_type"]
    if on_frames >= 3:
        # 窄带集中度与带外抑制比基础分（最高 36 分）
        if ratio_peak >= min_ratio:
            score += 20
        if ratio_peak >= 0.65:
            score += 6
        if snr_peak >= min_snr:
            score += 10
        if snr_peak >= 14.0:
            score += 4
        # 节拍结构分（最高 40 分）
        if ctype == "t3_cadence":
            score += 36
            if pulse_info["t3_pulse_matches"] >= 3:
                score += 4
        elif ctype == "continuous_3100":
            score += 24
        elif ctype == "single_pulse":
            score += 14
    if score > 80:
        score = 80

    if gc is not None:
        gc.collect()

    return {
        "ok": True,
        "frames": frames_processed,
        "duration_ms": frames_processed * frame_ms,
        "on_frames": on_frames,
        "cadence_type": ctype,
        "pulse_count": pulse_info["pulse_count"],
        "t3_pulse_matches": pulse_info["t3_pulse_matches"],
        "t3_gap_matches": pulse_info["t3_gap_matches"],
        "on_durations_ms": pulse_info["on_durations_ms"],
        "off_durations_ms": pulse_info["off_durations_ms"],
        "peak_freq_hz": peak_freq_hz,
        "rms_peak": int(round(rms_peak)),
        "tone_ratio_peak": round(ratio_peak, 3),
        "snr_db_peak": round(snr_peak, 1) if snr_peak > -19.0 else 0.0,
        "acoustic_score": int(score),
        "envelope_rms": env_rms,
        "envelope_3k": env_3k,
        "spectrum_bands": spectrum_bands,
        "wav_bytes": int(total_bytes or (44 + frames_processed * frame_bytes)),
    }


def analyze_wav_bytes(wav_bytes, cfg=None):
    pos = [0]
    total = len(wav_bytes)

    def _reader(n):
        p = pos[0]
        if p >= total:
            return b""
        end = p + n
        if end > total:
            end = total
        pos[0] = end
        return wav_bytes[p:end]

    return analyze_wav_stream(_reader, total, cfg=cfg)
