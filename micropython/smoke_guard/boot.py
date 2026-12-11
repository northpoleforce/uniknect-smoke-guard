# boot.py - 老年听损友好 4G 烟感降频守夜人安全引导脚本
# 上电时按住蓝色用户键 SW (PC13) 可跳过自动启动，进入 REPL 安全维护模式。

try:
    from quectel import Log
    Log().set_level(Log.NONE)
except Exception:
    pass

SAFE_MODE = False
try:
    import machine
    import time
    sw = machine.Pin("SW", machine.Pin.IN)
    if sw.value():
        time.sleep_ms(120)
        if sw.value():
            SAFE_MODE = True
            print("[BOOT] SW held -> SAFE_MODE enabled (skip main auto-run)")
except Exception:
    pass

if not SAFE_MODE:
    print("[BOOT] SmokeGuard Nightwatch boot ready")
