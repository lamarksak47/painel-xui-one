"""Cliente do banco XUI One (MariaDB/MySQL).
Leituras são sempre somente-leitura. Escritas só acontecem em ações
confirmadas pelo operador, sempre na tabela `streams` (colunas
conhecidas e mapeadas em leitura) e com backup prévio do banco de teste.
Nada aqui hard-coda os dados do servidor de referência."""
import json

import pymysql


class XUIError(Exception):
    pass


def connect(cfg: dict, password: str):
    try:
        return pymysql.connect(
            host=cfg["host"], port=int(cfg.get("port") or 3306),
            user=cfg["username"], password=password,
            database=cfg.get("database") or "xui",
            connect_timeout=10, read_timeout=30, write_timeout=30,
            charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
    except Exception as exc:  # noqa: BLE001
        raise XUIError(f"Não foi possível conectar ao banco XUI One: {exc}") from exc


def test_connection(cfg: dict, password: str) -> dict:
    """Leitura de teste: bouquets, categorias, servidores e clientes."""
    conn = connect(cfg, password)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM bouquets")
            bouquets = cur.fetchone()["n"]
            cur.execute("SELECT bouquet_name FROM bouquets ORDER BY bouquet_order, id")
            bouquet_names = [r["bouquet_name"] for r in cur.fetchall()]
            cur.execute("SELECT category_type, COUNT(*) AS n FROM streams_categories GROUP BY category_type")
            categories = {str(r["category_type"]): r["n"] for r in cur.fetchall()}
            cur.execute("SELECT type, COUNT(*) AS n FROM streams GROUP BY type")
            streams = {str(r["type"]): r["n"] for r in cur.fetchall()}
            cur.execute("SELECT COUNT(*) AS n FROM servers")
            servers = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM lines_live")
            live_clients = cur.fetchone()["n"]
            cur.execute("SELECT server_name, status FROM servers ORDER BY id")
            server_list = cur.fetchall()
        return {
            "ok": True, "bouquets": bouquets, "bouquet_names": bouquet_names,
            "categories": categories, "streams_by_type": streams,
            "servers": servers, "live_clients": live_clients,
            "server_list": server_list,
        }
    finally:
        conn.close()


def read_overview(cfg: dict, password: str) -> dict:
    conn = connect(cfg, password)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, server_name, server_ip, is_main, status FROM servers ORDER BY id")
            servers = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n FROM lines_live")
            live_clients = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM `lines` WHERE enabled=1")
            enabled_lines = cur.fetchone()["n"]
            cur.execute("SELECT stream_status, COUNT(*) AS n FROM streams_servers GROUP BY stream_status")
            by_status = {str(r["stream_status"]): r["n"] for r in cur.fetchall()}
            cur.execute("SELECT COUNT(*) AS n FROM streams WHERE type=1")
            live_channels = cur.fetchone()["n"]
        # Métricas por servidor (última leitura de servers_stats) + clientes
        # ao vivo por servidor. "Canais rodando" vem de
        # servers_stats.total_running_streams (o número que o XUI mostra),
        # não de streams_servers com stream_status=1 (só ~10).
        with conn.cursor() as cur:
            cur.execute("SELECT server_id, COUNT(*) AS n FROM lines_live GROUP BY server_id")
            live_by_server = {r["server_id"]: r["n"] for r in cur.fetchall()}
            cur.execute("SELECT geoip_country_code, COUNT(*) AS n FROM lines_live GROUP BY geoip_country_code ORDER BY n DESC")
            geo = [{"country": r["geoip_country_code"] or "??", "count": r["n"]} for r in cur.fetchall()]
            # Colunas de disco variam entre instalações do XUI: só lê
            # as que existirem, sem inventar métrica que não veio.
            cur.execute("SHOW COLUMNS FROM servers_stats")
            stats_cols = {r["Field"] for r in cur.fetchall()}
            disk_cols = [c for c in ("total_disk_used", "disk_used",
                                     "total_disk_used_percent",
                                     "disk_used_percent", "disk_percent")
                         if c in stats_cols]
            extra = (", " + ", ".join(disk_cols)) if disk_cols else ""
            for s in servers:
                cur.execute("SELECT cpu, cpu_cores, total_mem, total_mem_used, total_mem_used_percent, total_disk_space, uptime, connections, users, streams, total_running_streams, bytes_sent, bytes_received, time" + extra + " FROM servers_stats WHERE server_id=%s ORDER BY time DESC LIMIT 1", (s["id"],))
                st = cur.fetchone() or {}
                disk_percent = None
                for c in ("total_disk_used_percent", "disk_used_percent",
                          "disk_percent"):
                    if st.get(c) is not None:
                        disk_percent = st[c]
                        break
                if disk_percent is None:
                    used = st.get("total_disk_used", st.get("disk_used"))
                    total = st.get("total_disk_space")
                    if used is not None and total:
                        disk_percent = round(used / total * 100, 1)
                stats_time = st.get("time")
                s["metrics"] = {
                    "cpu": st.get("cpu"), "cpu_cores": st.get("cpu_cores"),
                    "mem_used_percent": st.get("total_mem_used_percent"),
                    "mem_used": st.get("total_mem_used"), "mem_total": st.get("total_mem"),
                    "disk_total": st.get("total_disk_space"),
                    "disk_used_percent": disk_percent,
                    "uptime": st.get("uptime"),
                    "connections": st.get("connections"), "users": st.get("users"),
                    "streams": st.get("streams"), "running_streams": st.get("total_running_streams"),
                    "bytes_sent": st.get("bytes_sent"), "bytes_received": st.get("bytes_received"),
                    "stats_time": (stats_time.isoformat()
                                   if hasattr(stats_time, "isoformat")
                                   else stats_time),
                }
                s["live_clients"] = live_by_server.get(s["id"], 0)
                s["running_streams"] = st.get("total_running_streams") or 0
        running_channels = sum(s.get("running_streams") or 0 for s in servers)
        return {"servers": servers, "live_clients": live_clients,
                "enabled_lines": enabled_lines, "streams_servers_by_status": by_status,
                "live_channels": live_channels, "running_channels": running_channels, "geo": geo}
    finally:
        conn.close()
