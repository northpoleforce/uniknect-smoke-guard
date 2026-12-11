# sg_clock.py - STM32 MicroPython 2000 纪元兼容与纯 ASCII HTTP Date 头 RTC 校时（UTC+8）

import time

try:
    import machine
except ImportError:
    machine = None

_EPOCH_OFFSET = 946684800 if time.gmtime(0)[0] == 2000 else 0
_TZ_OFFSET_S = 8 * 3600
_MIN_VALID_UNIX = 1704067200  # 2024-01-01 00:00:00 UTC

_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}


def ticks_ms():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def ticks_diff(a, b):
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(a, b)
    return a - b


def sleep_ms(ms):
    if hasattr(time, "sleep_ms"):
        time.sleep_ms(int(ms))
    else:
        time.sleep(max(0.0, float(ms) / 1000.0))


def unix_now():
    return int(time.time()) + _EPOCH_OFFSET


def is_clock_valid(ts=None):
    return (unix_now() if ts is None else int(ts)) >= _MIN_VALID_UNIX


def local_time_tuple(ts=None):
    u = unix_now() if ts is None else int(ts)
    sys_ts = u - _EPOCH_OFFSET + _TZ_OFFSET_S
    if sys_ts < 0:
        sys_ts = 0
    return time.gmtime(sys_ts)


def format_local_datetime(ts=None):
    tm = local_time_tuple(ts)
    return "%04d-%02d-%02d %02d:%02d:%02d" % (tm[0], tm[1], tm[2], tm[3], tm[4], tm[5])


def format_spoken_time(ts=None):
    tm = local_time_tuple(ts)
    return "%d点%02d分" % (tm[3], tm[4])


def set_rtc_tuple(utc_tuple):
    if machine is None or not hasattr(machine, "RTC"):
        return False
    try:
        y, mo, d, hh, mm, ss = [int(x) for x in utc_tuple[:6]]
        rtc = machine.RTC()
        rtc.datetime((y, mo, d, 1, hh, mm, ss, 0))
        return True
    except Exception:
        return False


def parse_http_date(header_text):
    if not header_text:
        return None
    for line in header_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        low = line.strip()
        if low.lower().startswith("date:"):
            val = low.split(":", 1)[1].strip()
            parts = val.replace(",", " ").split()
            if len(parts) >= 5:
                try:
                    day = int(parts[1])
                    month = _MONTHS.get(parts[2])
                    year = int(parts[3])
                    hms = parts[4].split(":")
                    hh, mm, ss = int(hms[0]), int(hms[1]), int(hms[2])
                    if month and year >= 2024:
                        return (year, month, day, hh, mm, ss)
                except Exception:
                    pass
    return None


def sync_rtc_via_http(hosts=("www.baidu.com", "example.com"), timeout=6):
    try:
        import usocket as socket
    except ImportError:
        import socket

    for host in hosts:
        sock = None
        try:
            addr = socket.getaddrinfo(host, 80)[0][-1]
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(sock, "settimeout"):
                sock.settimeout(timeout)
            sock.connect(addr)
            req = "HEAD / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % host
            sock.send(req.encode("ascii"))
            raw = sock.recv(512)
            text = raw.decode("ascii", "ignore") if raw else ""
            dt = parse_http_date(text)
            if dt is not None:
                set_rtc_tuple(dt)
                return dt
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return None
