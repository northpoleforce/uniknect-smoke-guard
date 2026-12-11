# simulate_smoke_guard.py - 无硬件仿真器（直接复用 STM32 固件状态机 + 真实 MQTT 分块上传 WAV 证据）

import argparse
import os
import sys
import tempfile
import time

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
MP_SG_DIR = os.path.abspath(os.path.join(SERVER_DIR, "..", "micropython", "smoke_guard"))
for p in (SERVER_DIR, MP_SG_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import sg_app
import sg_dsp
from mqtt_lite import MQTTLiteClient


class _SimMQTTAdapter:
    """将桌面 MQTTLiteClient 适配为固件期望的 umqtt.simple.MQTTClient 接口。"""

    def __init__(self, client_id, server, port=1883, keepalive=45):
        self._cli = MQTTLiteClient(client_id=client_id, host=server, port=port, keepalive=keepalive)
        self._cb = None
        self._inbox = []

    def set_callback(self, cb):
        self._cb = cb
        self._cli.on_message = lambda t, p: self._inbox.append((t.encode("utf-8"), p))

    def connect(self):
        self._cli.connect(timeout=8.0)

    def subscribe(self, topic):
        t = topic.decode("utf-8") if isinstance(topic, bytes) else str(topic)
        self._cli.start_background([t])

    def publish(self, topic, msg):
        t = topic.decode("utf-8") if isinstance(topic, bytes) else str(topic)
        self._cli.publish(t, msg)

    def check_msg(self):
        while self._inbox:
            t, p = self._inbox.pop(0)
            if self._cb:
                self._cb(t, p)

    def ping(self):
        return True

    def disconnect(self):
        self._cli.stop()


def main():
    parser = argparse.ArgumentParser(description="SmokeGuard 守夜人无硬件固件仿真器")
    parser.add_argument("--device-id", default="smoke_guard_sim_01")
    parser.add_argument("--broker", default="broker.emqx.io")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--trigger-after", type=float, default=3.0, help="启动后多少秒注入一次 3.1kHz T-3 烟感演练")
    parser.add_argument("--duration", type=float, default=18.0)
    args = parser.parse_args()

    tmp_dir = tempfile.mkdtemp(prefix="sg_sim_")
    app = sg_app.SmokeGuardApp(
        cfg_overrides={
            "device_id": args.device_id,
            "broker": args.broker,
            "mqtt_port": args.port,
            "fallback_broker": args.broker,
            "listen_interval_ms": 60000,
        },
        storage_dir=tmp_dir,
        mqtt_cls=_SimMQTTAdapter,
    )
    app.boot_init()
    t0 = time.monotonic()
    fired = False
    try:
        while time.monotonic() - t0 < args.duration:
            if not fired and (time.monotonic() - t0) >= args.trigger_after:
                fired = True
                print("[SIM] Injecting 3.1kHz T-3 WAV + AHT20 thermal boost...")
                app.sensors.evaluate_readings(temp_c=23.5, humidity_rh=48.0, light_v=2.6, flicker_vpp=0.02, update_baseline=True)
                app.sensors.evaluate_readings(temp_c=26.8, humidity_rh=43.0, light_v=1.7, flicker_vpp=0.35, update_baseline=False)
                app._sim_next_wav_bytes = sg_dsp.generate_synthetic_wav_bytes(kind="t3_3100", freq_hz=3100, duration_s=2.8)
                app.trigger_drill(source="sim_3100hz_t3")
            app.step()
            time.sleep(0.08)
    finally:
        app.deinit()


if __name__ == "__main__":
    main()
