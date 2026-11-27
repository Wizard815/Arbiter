"""Whole-server CPU from /proc/stat, GPU load and VRAM from nvidia-smi."""
import shutil
import subprocess


class CpuMeter:
    """CPU busy percent for the whole host since the previous reading.

    /proc/stat is not namespaced, so inside a container it still counts every
    process on the server."""

    def __init__(self, path="/proc/stat"):
        self.path = path
        self.last = self._read()

    def _read(self):
        with open(self.path) as f:
            parts = f.readline().split()[1:]
        vals = [int(x) for x in parts]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
        return sum(vals), idle

    def percent(self):
        total, idle = self._read()
        dt, di = total - self.last[0], idle - self.last[1]
        self.last = (total, idle)
        if dt <= 0:
            return None
        return round(100.0 * (dt - di) / dt, 1)


def gpu(index=0):
    """{'util': %, 'vram_used': MiB, 'vram_total': MiB, 'vram_percent': %, 'name': str} or None."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "-i", str(index), "--query-gpu=name,utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=15).stdout.strip()
        name, util, used, total = [x.strip() for x in out.split(",")]
        used, total = float(used), float(total)
        return {"name": name, "util": float(util), "vram_used": used, "vram_total": total,
                "vram_percent": round(100.0 * used / total, 1) if total else 0.0}
    except Exception:
        return None
