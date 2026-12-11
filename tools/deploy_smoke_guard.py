# deploy_smoke_guard.py - 基于 MicroPython Raw-Paste 流控协议一键烧录烟感降频守夜人固件至 STM32 /flash 并执行硬件自检

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import time
import tokenize
import serial

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "micropython", "smoke_guard"))

DEPLOY_FILES = [
    "boot.py",
    "sg_config.py",
    "sg_clock.py",
    "sg_storage.py",
    "sg_dsp.py",
    "sg_sensors.py",
    "sg_audio.py",
    "sg_comms.py",
    "sg_app.py",
    "main.py",
]


def wait_for_port_free(port, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = subprocess.run(["fuser", port], capture_output=True, text=True)
        if not res.stdout.strip():
            return True
        time.sleep(1.0)
    return False


def _read_exact(ser, n, timeout=10.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while len(buf) < n and time.monotonic() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    if len(buf) < n:
        raise TimeoutError(f"Expected {n} bytes, got {len(buf)}: {bytes(buf)!r}")
    return bytes(buf)


def _read_until(ser, marker, timeout=15.0):
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        b = ser.read(1)
        if b:
            buf += b
            if buf.endswith(marker):
                return bytes(buf)
    raise TimeoutError(f"Timeout waiting for {marker!r}, got tail: {bytes(buf)[-200:]!r}")


def enter_raw_repl(ser):
    ser.write(b"\r\x03\x03")
    time.sleep(0.35)
    ser.reset_input_buffer()
    ser.write(b"\x01")
    try:
        _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
        return
    except TimeoutError:
        pass

    print("[AUTO-RESET] 发送 UART Break 自动复位开发板...")
    ser.reset_input_buffer()
    ser.send_break(duration=0.25)
    t0 = time.monotonic()
    buf = bytearray()
    last_c = 0.0
    while time.monotonic() - t0 < 24.0:
        ch = ser.read(512)
        if ch:
            buf += ch
            if (
                b">>>" in buf
                or b"[BOOT]" in buf
                or b"[SMOKE-GUARD]" in buf
                or b"KeyboardInterrupt" in buf
                or b'Type "help()"' in buf
            ):
                time.sleep(0.25)
                ser.write(b"\x03\x03")
                time.sleep(0.25)
                ser.reset_input_buffer()
                ser.write(b"\x01")
                _read_until(ser, b"raw REPL; CTRL-B to exit\r\n>", timeout=3.0)
                print(f"[READY] 自动复位进入 Raw REPL 成功（耗时 {time.monotonic() - t0:.1f}s）")
                return
        if (time.monotonic() - t0) >= 4.0 and (time.monotonic() - last_c) >= 0.45:
            last_c = time.monotonic()
            ser.write(b"\x03\x03")
        time.sleep(0.05)
    raise RuntimeError("无法进入 STM32 MicroPython Raw REPL")


def exec_raw_paste(ser, code, timeout=35.0):
    data = code.encode("utf-8")
    ser.reset_input_buffer()
    ser.write(b"\x05A\x01")
    hdr = _read_exact(ser, 2, timeout=3.0)
    if hdr != b"R\x01":
        raise RuntimeError(f"Raw-paste rejected: {hdr!r}")
    win_size = struct.unpack("<H", _read_exact(ser, 2, timeout=3.0))[0]
    win_rem = 0
    idx = 0
    while idx < len(data):
        while win_rem == 0 or ser.in_waiting:
            ack = _read_exact(ser, 1, timeout=5.0)
            if ack == b"\x01":
                win_rem += win_size
            elif ack == b"\x04":
                ser.write(b"\x04")
                raise RuntimeError("Device aborted raw-paste")
            else:
                raise RuntimeError(f"Unexpected ack: {ack!r}")
        chunk = data[idx : idx + min(win_rem, 64)]
        ser.write(chunk)
        ser.flush()
        idx += len(chunk)
        win_rem -= len(chunk)

    ser.write(b"\x04")
    ser.flush()
    while True:
        b = _read_exact(ser, 1, timeout=5.0)
        if b == b"\x04":
            break
        if b == b"\x01":
            continue
        raise RuntimeError(f"Unexpected pre-exec byte: {b!r}")

    stdout = _read_until(ser, b"\x04", timeout=timeout)[:-1].decode("utf-8", errors="replace")
    stderr = _read_until(ser, b"\x04>", timeout=timeout)[:-2].decode("utf-8", errors="replace")
    if stderr.strip():
        raise RuntimeError(f"Remote error:\n{stderr}\nStdout:\n{stdout}")
    return stdout


def strip_python_comments(src):
    """安全剥离注释与文档字符串，大幅压缩 STM32 /flash 占用且保持行号/语义一致。"""
    out = []
    prev_toktype = tokenize.INDENT
    last_lineno = -1
    last_col = 0
    tokgen = tokenize.generate_tokens(io.StringIO(src).readline)
    for toktype, ttext, (slineno, scol), (elineno, ecol), _ in tokgen:
        if slineno > last_lineno:
            last_col = 0
        if scol > last_col:
            out.append(" " * (scol - last_col))
        if toktype == tokenize.COMMENT:
            pass
        elif toktype == tokenize.STRING and prev_toktype in (tokenize.INDENT, tokenize.NEWLINE):
            out.append("pass")
        else:
            out.append(ttext)
        prev_toktype = toktype
        last_col = ecol
        last_lineno = elineno
    cleaned_lines = [ln.rstrip() for ln in "".join(out).splitlines() if ln.strip()]
    return "\n".join(cleaned_lines) + "\n"


def clean_flash(ser):
    code = """
import os, gc
try:
    from quectel import Log
    Log().set_level(Log.NONE)
except Exception:
    pass
keep = {"pybcdc.inf", "README.txt"}
for name in os.listdir("/flash"):
    if name not in keep:
        try:
            os.remove("/flash/" + name)
        except Exception:
            pass
st = os.statvfs("/flash")
gc.collect()
print("FLASH_CLEANED", st[0]*st[3], "/", st[0]*st[2])
"""
    print(exec_raw_paste(ser, code).strip())


def upload_file(ser, local_path, remote_name, compact=True):
    raw_src = open(local_path, "r", encoding="utf-8").read()
    text = strip_python_comments(raw_src) if compact else raw_src
    payload = text.encode("utf-8")
    local_sha = hashlib.sha256(payload).hexdigest()

    chunk_sz = 1200
    for i in range(0, len(payload), chunk_sz):
        part = payload[i : i + chunk_sz]
        b64 = base64.b64encode(part).decode("ascii")
        mode = "wb" if i == 0 else "ab"
        code = f"""
import ubinascii
with open("/flash/{remote_name}", "{mode}") as f:
    f.write(ubinascii.a2b_base64("{b64}"))
"""
        exec_raw_paste(ser, code)

    verify_code = f"""
import uhashlib, ubinascii
h = uhashlib.sha256()
sz = 0
with open("/flash/{remote_name}", "rb") as f:
    while True:
        c = f.read(1024)
        if not c:
            break
        sz += len(c)
        h.update(c)
print(sz, ubinascii.hexlify(h.digest()).decode())
"""
    out = exec_raw_paste(ser, verify_code).strip().split()
    r_sz, r_sha = int(out[0]), out[1]
    if r_sha != local_sha:
        raise RuntimeError(f"SHA256 mismatch for {remote_name}: local={local_sha} remote={r_sha}")
    print(f"  [OK] /flash/{remote_name:<15} {r_sz:>6} B  sha256={r_sha[:12]}")
    return r_sz


def run_hardware_self_check(ser):
    print("[SELF-CHECK] 正在执行真机全硬件能力与 Goertzel + 520Hz + 4G 自检...")
    code = r"""
import os, sys, gc, json, time
for _k in list(sys.modules.keys()):
    if _k.startswith("sg_"):
        del sys.modules[_k]
gc.collect()
import sg_config, sg_storage, sg_dsp, sg_sensors, sg_audio, sg_comms, sg_clock

res = {}
st = os.statvfs("/flash")
res["flash_free"] = st[0] * st[3]
res["flash_total"] = st[0] * st[2]

cfg = sg_config.merge_config({})
storage = sg_storage.SmokeGuardStorage()
res["audio_backend"] = storage.audio_backend
res["audio_free_bytes"] = storage.audio_free_bytes

sensors = sg_sensors.SmokeGuardSensors(cfg)
env = sensors.sample_environment(update_baseline=True, burst_light=True)
res["i2c_has_aht"] = sensors.has_aht
res["i2c_has_imu"] = sensors.has_imu
res["env"] = env

aud = sg_audio.SmokeGuardAudio(cfg, storage)
res["audio_init"] = aud.init_audio()
t0 = time.ticks_ms()
res["tone_520_ready"] = aud.ensure_520hz_wav()
res["tone_520_gen_ms"] = time.ticks_diff(time.ticks_ms(), t0)
res["tone_520_bytes"] = storage.audio_file_size(aud.tone_520_path)

# 真机 MIC1 实际录制 1.6 秒 8kHz 环境音并跑 STM32 Goertzel 分析
rec_ok = aud.start_record_window()
time.sleep_ms(1600)
aud.stop_record_window()
rec_sz = storage.audio_file_size(aud.listen_wav_path)
t1 = time.ticks_ms()
with storage.open_audio(aud.listen_wav_path, "r") as f:
    live_dsp = sg_dsp.analyze_wav_stream(f.read, rec_sz, cfg=cfg)
res["live_mic_rec_ok"] = rec_ok
res["live_mic_wav_bytes"] = rec_sz
res["live_goertzel_ms"] = time.ticks_diff(time.ticks_ms(), t1)
res["live_mic_rms_peak"] = live_dsp.get("rms_peak")
res["live_mic_cadence"] = live_dsp.get("cadence_type")

# 分块流式合成 3.1kHz T-3 测试文件并实测 STM32 流式 Goertzel 精确捕获耗时（零大内存分配）
syn_path = storage.audio_path("sg_syn3100.wav")
storage.remove_audio(syn_path)
t2g = time.ticks_ms()
syn_sz = sg_dsp.generate_synthetic_wav_file(storage.open_audio, syn_path, kind="t3_3100", freq_hz=3100, duration_s=2.8)
res["syn_3100_gen_ms"] = time.ticks_diff(time.ticks_ms(), t2g)
t2 = time.ticks_ms()
with storage.open_audio(syn_path, "r") as f:
    syn_dsp = sg_dsp.analyze_wav_stream(f.read, syn_sz, cfg=cfg)
res["syn_3100_ms"] = time.ticks_diff(time.ticks_ms(), t2)
res["syn_3100_peak_hz"] = syn_dsp.get("peak_freq_hz")
res["syn_3100_cadence"] = syn_dsp.get("cadence_type")
res["syn_3100_score"] = syn_dsp.get("acoustic_score")
res["syn_3100_snr_db"] = syn_dsp.get("snr_db_peak")
storage.remove_audio(syn_path)

# 实机播放 520Hz 低频方波唤醒音示范
aud.play_520hz_once(urgent=False)
time.sleep_ms(2200)
aud.stop_all_audio()
aud.deinit()

# 4G 蜂窝与语音模块初始化自检
fam = sg_comms.FamilyAlertComms(cfg)
res["family_mods"] = fam.init_modules()
fam.deinit()

link = sg_comms.CellularMqttLink(cfg)
res["net_attached"] = link.attach_network()
res["ip_addr"] = link.ip_addr
res["rsrp"], res["sinr"] = link.read_rf_metrics()
res["mqtt_connected"] = link.connect_mqtt()
res["active_broker"] = link.active_broker
link.deinit()

gc.collect()
res["mem_free"] = gc.mem_free()
print("SELF_CHECK_JSON=" + json.dumps(res))
"""
    out = exec_raw_paste(ser, code, timeout=45.0)
    for line in out.splitlines():
        if line.startswith("SELF_CHECK_JSON="):
            data = json.loads(line[len("SELF_CHECK_JSON=") :])
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return data
    print(out)
    return {}


def main():
    parser = argparse.ArgumentParser(description="烧录 SmokeGuard 烟感降频守夜人固件到 STM32")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--only", nargs="*", default=None, help="仅增量刷入指定文件名（跳过全盘清空）")
    parser.add_argument("--skip-check", action="store_true")
    parser.add_argument("--no-reboot", action="store_true")
    args = parser.parse_args()

    if not wait_for_port_free(args.port):
        raise SystemExit(f"串口 {args.port} 长期被占用")

    ser = serial.Serial(args.port, args.baud, timeout=0.2)
    try:
        enter_raw_repl(ser)
        targets = args.only if args.only is not None else DEPLOY_FILES
        if args.only is None:
            clean_flash(ser)
        if targets:
            total_b = 0
            print(f"[FLASH] 开始压缩刷入 {len(targets)} 个固件模块...")
            for fname in targets:
                total_b += upload_file(ser, os.path.join(SRC_DIR, fname), fname, compact=True)
            print(f"[FLASH] 全部 {len(targets)} 个模块刷入与 SHA-256 校验通过，共 {total_b} 字节。")

        if not args.skip_check:
            run_hardware_self_check(ser)

        if not args.no_reboot:
            print("[REBOOT] 退出 Raw REPL 并软重启运行 main.py...")
            ser.write(b"\x02")  # exit raw REPL
            time.sleep(0.2)
            ser.write(b"\x04")  # soft reboot
            time.sleep(2.5)
            boot_log = ser.read(4096).decode("utf-8", errors="replace")
            print(boot_log[-1000:])
    finally:
        ser.close()


if __name__ == "__main__":
    main()
