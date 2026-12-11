# sg_storage.py - 模组侧 SD / UFS 音频盘自动探测与 /flash 离线队列三级持久化

import json
import os


class SmokeGuardStorage:
    """
    管理两类存储介质：
    1. 模组音频存储（quectel.File）：自动探测 TF 卡槽 SD:（优先）与模组内部 UFS（无前缀，约 570KB 空闲），
       供 MIC1 8kHz 循环录音文件 sg_listen.wav 及 520Hz 低频方波唤醒音频 sg_520hz.wav 使用；
    2. STM32 内部 /flash（或桌面模拟目录）：存储设备配置、事件序号与离线断网补传队列，
       在内存中缓存队列长度，避免主循环空闲期高频访问磁盘。
    """

    def __init__(self, base_dir=None, qfile_cls=None):
        self._qfile = qfile_cls
        if self._qfile is None:
            try:
                from quectel import File
                self._qfile = File
            except Exception:
                self._qfile = None

        if base_dir is not None:
            self.local_dir = base_dir
            try:
                os.makedirs(self.local_dir, exist_ok=True)
            except Exception:
                pass
        else:
            try:
                os.stat("/flash")
                self.local_dir = "/flash"
            except Exception:
                self.local_dir = "."

        self.audio_backend = "local"
        self.audio_prefix = ""
        self.audio_free_bytes = 0
        self.ufs_free_bytes = 0
        self.sd_free_bytes = 0
        self._queue_count = 0

        self.probe_audio_storage()
        self._queue_count = self._count_queue_disk()

    def probe_audio_storage(self):
        if self._qfile is None:
            self.audio_backend = "local"
            self.audio_prefix = self.local_dir.rstrip("/") + "/"
            self.audio_free_bytes = 2 * 1024 * 1024
            return self.audio_backend

        # 优先探测 SD 卡（工业耐久且大容量）
        try:
            _, sd_free = self._qfile.statvfs("SD")
            self.sd_free_bytes = int(sd_free)
            if self.sd_free_bytes >= 180000:
                self.audio_backend = "SD"
                self.audio_prefix = "SD:"
                self.audio_free_bytes = self.sd_free_bytes
                return self.audio_backend
        except Exception:
            self.sd_free_bytes = 0

        # 回退至 EC200U 内部 UFS
        try:
            _, ufs_free = self._qfile.statvfs("UFS")
            self.ufs_free_bytes = int(ufs_free)
            self.audio_backend = "UFS"
            self.audio_prefix = ""
            self.audio_free_bytes = self.ufs_free_bytes
        except Exception:
            self.ufs_free_bytes = 0
            self.audio_backend = "UFS"
            self.audio_prefix = ""
            self.audio_free_bytes = 0
        return self.audio_backend

    def audio_path(self, filename):
        return self.audio_prefix + filename

    def open_audio(self, path, mode="r"):
        if self._qfile is not None:
            return self._qfile.open(path, mode)
        bmode = "rb" if mode == "r" else ("wb" if mode == "w" else "ab")
        return open(path, bmode)

    def audio_file_size(self, path):
        if self._qfile is not None:
            try:
                with self._qfile.open(path, "r") as f:
                    f.seek(0, self._qfile.SEEK_END)
                    return int(f.tell())
            except Exception:
                return -1
        try:
            return int(os.stat(path)[6])
        except Exception:
            return -1

    def remove_audio(self, path):
        try:
            if self._qfile is not None:
                self._qfile.remove(path)
            else:
                os.remove(path)
            return True
        except Exception:
            return False

    def _local_path(self, name):
        return self.local_dir.rstrip("/") + "/" + name

    def _read_text(self, name):
        try:
            with open(self._local_path(name), "r") as f:
                return f.read()
        except Exception:
            return None

    def _write_text(self, name, text):
        try:
            with open(self._local_path(name), "w") as f:
                f.write(text)
            return True
        except Exception:
            return False

    def load_config_overrides(self):
        raw = self._read_text("sg_cfg.json")
        if not raw:
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def save_config_overrides(self, cfg_dict):
        try:
            return self._write_text("sg_cfg.json", json.dumps(cfg_dict))
        except Exception:
            return False

    def next_event_id(self, device_id):
        seq = 1
        raw = self._read_text("sg_seq.txt")
        if raw:
            try:
                seq = int(raw.strip()) + 1
            except Exception:
                seq = 1
        self._write_text("sg_seq.txt", str(seq))
        return "%s_%06d" % (device_id, seq)

    def _count_queue_disk(self):
        raw = self._read_text("sg_queue.jsonl")
        if not raw:
            return 0
        cnt = 0
        for line in raw.replace("\r\n", "\n").split("\n"):
            if line.strip():
                cnt += 1
        return cnt

    def queue_size(self):
        return self._queue_count

    def enqueue(self, kind, payload, max_items=32):
        items = self.load_queue()
        items.append({"kind": str(kind), "payload": payload})
        if len(items) > max_items:
            items = items[-max_items:]
        return self.save_queue(items)

    def load_queue(self):
        raw = self._read_text("sg_queue.jsonl")
        if not raw:
            return []
        out = []
        for line in raw.replace("\r\n", "\n").split("\n"):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and "kind" in obj and "payload" in obj:
                    out.append(obj)
            except Exception:
                pass
        self._queue_count = len(out)
        return out

    def save_queue(self, items):
        lines = []
        for item in items:
            try:
                lines.append(json.dumps(item))
            except Exception:
                pass
        ok = self._write_text("sg_queue.jsonl", "\n".join(lines) + ("\n" if lines else ""))
        self._queue_count = len(lines)
        return ok
