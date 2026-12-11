# main.py - 4G 非侵入烟感「降频翻译」守夜人上电自启入口

import gc
import time

try:
    import boot
    _safe = bool(getattr(boot, "SAFE_MODE", False))
except Exception:
    _safe = False


def run():
    print("[SMOKE-GUARD] Booting Nightwatch (1.5s Ctrl-C debug window)...")
    for _ in range(15):
        time.sleep_ms(100)
    gc.collect()
    import sg_app
    app = sg_app.SmokeGuardApp()
    app.run_forever()


if not _safe:
    try:
        run()
    except KeyboardInterrupt:
        print("[SMOKE-GUARD] Interrupted by user")
    except Exception as exc:
        print("[SMOKE-GUARD] Fatal error:", exc)
        try:
            import sys
            sys.print_exception(exc)
        except Exception:
            pass
else:
    print("[SMOKE-GUARD] SAFE_MODE active, main skipped.")
