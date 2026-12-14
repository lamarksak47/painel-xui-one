"""Métricas da máquina onde o AlpSync está hospedado.

Leitura direta do sistema operacional (Linux /proc + statvfs), sem
serviço externo. Usado só pelo dashboard do administrador.

CPU e rede são contadores acumulados: o percentual e as taxas saem
da diferença entre duas leituras. A última leitura fica guardada no
processo (com 2 workers, cada um tem a sua; a tela consulta a cada
poucos segundos, então a taxa é sempre recente). Na primeira leitura
de um processo as taxas vêm como None e a tela mostra "medindo…".
"""
import os
import platform
import shutil
import time

_last = None  # (monotonic, cpu_idle, cpu_total, rx_bytes, tx_bytes)


def parse_cpu_stat(text):
    """Linha 'cpu' agregada do /proc/stat -> (idle, total) em jiffies."""
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            values = [int(v) for v in parts[1:]]
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            return idle, sum(values)
    raise ValueError("linha cpu não encontrada em /proc/stat")


def cpu_percent_between(prev, cur):
    """Percentual de CPU entre duas leituras (idle, total)."""
    idle_delta = cur[0] - prev[0]
    total_delta = cur[1] - prev[1]
    if total_delta <= 0:
        return None
    busy = 1.0 - (idle_delta / total_delta)
    return round(max(0.0, min(1.0, busy)) * 100, 1)


def parse_meminfo(text):
    """MemTotal/MemAvailable/SwapTotal/SwapFree do /proc/meminfo, em bytes."""
    wanted = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    out = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if name in wanted:
            out[name] = int(rest.split()[0]) * 1024  # valores vêm em kB
    return out


def parse_net_dev(text):
    """Soma rx/tx de todas as interfaces do /proc/net/dev, menos loopback."""
    rx = tx = 0
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        iface = name.strip()
        fields = rest.split()
        if iface == "lo" or len(fields) < 16 or not fields[0].isdigit():
            continue
        rx += int(fields[0])
        tx += int(fields[8])
    return rx, tx


def rate_between(prev_bytes, cur_bytes, seconds):
    """Bytes por segundo entre duas leituras; None se não dá para medir."""
    if seconds <= 0 or cur_bytes < prev_bytes:
        return None
    return round((cur_bytes - prev_bytes) / seconds, 1)


def _read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def machine_metrics(now=None):
    """Foto atual da máquina: CPU, memória, disco, rede, uptime, carga."""
    global _last
    now = time.monotonic() if now is None else now

    cpu_idle, cpu_total = parse_cpu_stat(_read("/proc/stat"))
    mem = parse_meminfo(_read("/proc/meminfo"))
    rx, tx = parse_net_dev(_read("/proc/net/dev"))
    uptime = float(_read("/proc/uptime").split()[0])
    disk = shutil.disk_usage("/")
    try:
        load = [round(v, 2) for v in os.getloadavg()]
    except OSError:
        load = []

    cpu_percent = rx_rate = tx_rate = None
    if _last is not None:
        prev_at, prev_idle, prev_total, prev_rx, prev_tx = _last
        cpu_percent = cpu_percent_between(
            (prev_idle, prev_total), (cpu_idle, cpu_total))
        rx_rate = rate_between(prev_rx, rx, now - prev_at)
        tx_rate = rate_between(prev_tx, tx, now - prev_at)
    _last = (now, cpu_idle, cpu_total, rx, tx)

    mem_total = mem.get("MemTotal", 0)
    mem_available = mem.get("MemAvailable", 0)
    mem_used = max(0, mem_total - mem_available)
    swap_total = mem.get("SwapTotal", 0)
    swap_used = max(0, swap_total - mem.get("SwapFree", 0))

    def pct(used, total):
        return round(used / total * 100, 1) if total else None

    return {
        "hostname": platform.node(),
        "cpu_percent": cpu_percent,
        "cpu_cores": os.cpu_count() or 1,
        "load_average": load,
        "memory": {
            "total_bytes": mem_total,
            "used_bytes": mem_used,
            "available_bytes": mem_available,
            "percent": pct(mem_used, mem_total),
            "swap_total_bytes": swap_total,
            "swap_used_bytes": swap_used,
        },
        "disk": {
            "path": "/",
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
            "percent": pct(disk.used, disk.total),
        },
        "network": {
            "rx_bytes": rx,
            "tx_bytes": tx,
            "rx_bytes_per_second": rx_rate,
            "tx_bytes_per_second": tx_rate,
        },
        "uptime_seconds": int(uptime),
    }
