"""Canais mais assistidos: audiência por canal ao vivo.

Fonte verificada no XUI real (2026-12-14, mesma leitura do monitor
de canais): `lines_live.stream_id` liga cada conexão ao canal que o
cliente está assistindo agora (na leitura, 99 conexões em 69
canais). É só o instante atual — não há histórico no XUI —, então o
histórico nasce de amostragem nossa: a cada 5 minutos o sistema lê
a contagem agregada por canal (COUNT agrupado, somente leitura) e
grava uma amostra por canal com pelo menos 1 espectador, sempre
escopada por panel_id.

Privacidade: só número agregado por canal. Nenhum nome de cliente,
linha ou IP é lido, gravado ou exibido.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func

from .. import models
from ..models import ChannelAudienceSample, PanelSetting

TZ = ZoneInfo("America/Sao_Paulo")
SAMPLE_INTERVAL_MIN = 5
RETENTION_DAYS = 90
TOP_LIMIT = 30
PERIODS = ("now", "today", "7d", "30d")
_MARKER_KEY = "audience_last_sample_at"


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _bucket(moment):
    """Instante da coleta arredondado para o bloco de 5 minutos:
    duas coletas no mesmo bloco são a mesma amostra (unique no
    banco impede duplicar)."""
    return moment.replace(
        minute=(moment.minute // SAMPLE_INTERVAL_MIN)
        * SAMPLE_INTERVAL_MIN, second=0, microsecond=0)


def due(panel_id, now=None):
    """Venceu o intervalo desde a última tentativa de coleta deste
    painel? O marcador é gravado mesmo quando ninguém assiste ou a
    leitura falha, para não martelar o XUI do cliente a cada tick
    do agendador."""
    now = now or _utcnow()
    with models.session() as s:
        row = s.get(PanelSetting, (panel_id, _MARKER_KEY))
        raw = row.value if row else None
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(raw)
    except Exception:
        return True
    return (now - last) >= timedelta(minutes=SAMPLE_INTERVAL_MIN)


def _mark_attempt(s, panel_id, now):
    row = s.get(PanelSetting, (panel_id, _MARKER_KEY))
    if row is None:
        s.add(PanelSetting(panel_id=panel_id, key=_MARKER_KEY,
                           value=now.isoformat()))
    else:
        row.value = now.isoformat()


def record_sample(panel_id, rows, now=None):
    """Grava uma coleta: rows = [{id, name, category, viewers}] só
    com espectadores >= 1. Idempotente no mesmo bloco de 5 minutos
    e com limpeza de retenção (90 dias) do próprio painel.
    Devolve quantas amostras novas entraram."""
    now = now or _utcnow()
    at = _bucket(now)
    inserted = 0
    with models.session() as s:
        _mark_attempt(s, panel_id, now)
        existing = {
            r[0] for r in s.query(ChannelAudienceSample.stream_id)
            .filter_by(panel_id=panel_id, sampled_at=at).all()}
        for row in rows or []:
            try:
                stream_id = int(row["id"])
                viewers = int(row["viewers"])
            except Exception:
                continue
            if viewers < 1 or stream_id in existing:
                continue
            existing.add(stream_id)
            s.add(ChannelAudienceSample(
                panel_id=panel_id, stream_id=stream_id,
                channel_name=str(row.get("name") or "")[:300],
                category=str(row.get("category") or "")[:200],
                viewers=viewers, sampled_at=at))
            inserted += 1
        cutoff = now - timedelta(days=RETENTION_DAYS)
        (s.query(ChannelAudienceSample)
         .filter(ChannelAudienceSample.panel_id == panel_id,
                 ChannelAudienceSample.sampled_at < cutoff)
         .delete(synchronize_session=False))
        s.commit()
    return inserted


def _period_start_utc(period, now_local):
    """Início do período (UTC ingênuo, como gravado) a partir do
    calendário de Brasília: hoje / últimos 7 dias / últimos 30
    dias, sempre incluindo o dia atual."""
    days = {"today": 1, "7d": 7, "30d": 30}[period]
    start_local = (now_local - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_local(moment_utc):
    if moment_utc is None:
        return None
    return (moment_utc.replace(tzinfo=timezone.utc)
            .astimezone(TZ).isoformat())


def report(panel_id, period="today", live_rows=None, now=None):
    """Ranking + gráfico do período, só deste painel.

    live_rows: leitura atual do XUI ([{id, name, category,
    viewers}]) quando disponível; alimenta o total de agora e o
    modo "Agora". Sem leitura atual, usa a amostra mais recente
    se ela for fresca (até 10 minutos)."""
    if period not in PERIODS:
        period = "today"
    now_utc = now or _utcnow()
    now_local = now_utc.replace(tzinfo=timezone.utc).astimezone(TZ)
    live = []
    for row in live_rows or []:
        try:
            viewers = int(row["viewers"])
            stream_id = int(row["id"])
        except Exception:
            continue
        if viewers >= 1:
            live.append({"stream_id": stream_id,
                         "name": str(row.get("name") or ""),
                         "category": str(row.get("category") or ""),
                         "viewers": viewers})
    live.sort(key=lambda r: -r["viewers"])
    live_by_id = {r["stream_id"]: r["viewers"] for r in live}

    with models.session() as s:
        base = s.query(ChannelAudienceSample).filter_by(
            panel_id=panel_id)
        first_at = base.with_entities(
            func.min(ChannelAudienceSample.sampled_at)).scalar()
        last_at = base.with_entities(
            func.max(ChannelAudienceSample.sampled_at)).scalar()

        # Total de agora: leitura ao vivo; sem ela, última amostra
        # fresca. Sem nenhum dos dois, zero honesto (não chuta).
        total_now = sum(live_by_id.values())
        channels_now = len(live)
        now_source = "live" if live_rows is not None else None
        if live_rows is None and last_at is not None and \
                (now_utc - last_at) <= timedelta(minutes=10):
            rows = (base.filter_by(sampled_at=last_at)
                    .with_entities(ChannelAudienceSample.stream_id,
                                   ChannelAudienceSample.viewers)
                    .all())
            live_by_id = {r[0]: r[1] for r in rows}
            total_now = sum(live_by_id.values())
            channels_now = len(rows)
            now_source = "sample"

        if period == "now":
            ranking = [{
                "stream_id": r["stream_id"], "name": r["name"],
                "category": r["category"], "now": r["viewers"],
                "peak": r["viewers"], "average": float(r["viewers"]),
                "peak_at": _iso_local(now_utc),
            } for r in live[:TOP_LIMIT]]
            if not ranking and now_source == "sample":
                rows = (base.filter_by(sampled_at=last_at)
                        .order_by(ChannelAudienceSample.viewers.desc())
                        .limit(TOP_LIMIT).all())
                ranking = [{
                    "stream_id": r.stream_id, "name": r.channel_name,
                    "category": r.category, "now": r.viewers,
                    "peak": r.viewers, "average": float(r.viewers),
                    "peak_at": _iso_local(r.sampled_at),
                } for r in rows]
            return {"period": period, "ranking": ranking, "chart": [],
                    "total_now": total_now,
                    "channels_now": channels_now,
                    "now_source": now_source,
                    "collecting_since": _iso_local(first_at),
                    "last_sample_at": _iso_local(last_at),
                    "has_data": bool(ranking or first_at)}

        start_utc = _period_start_utc(period, now_local)
        agg = (base.filter(ChannelAudienceSample.sampled_at >= start_utc)
               .with_entities(
                   ChannelAudienceSample.stream_id,
                   func.max(ChannelAudienceSample.viewers),
                   func.avg(ChannelAudienceSample.viewers),
                   func.count(ChannelAudienceSample.id))
               .group_by(ChannelAudienceSample.stream_id)
               .order_by(func.max(ChannelAudienceSample.viewers).desc(),
                         func.avg(ChannelAudienceSample.viewers).desc())
               .limit(TOP_LIMIT).all())

        ranking = []
        for stream_id, peak, average, _samples in agg:
            latest = (base.filter_by(stream_id=stream_id)
                      .order_by(ChannelAudienceSample.sampled_at.desc())
                      .first())
            peak_row = (base.filter(
                            ChannelAudienceSample.stream_id == stream_id,
                            ChannelAudienceSample.sampled_at >= start_utc,
                            ChannelAudienceSample.viewers == peak)
                        .order_by(ChannelAudienceSample.sampled_at.asc())
                        .first())
            ranking.append({
                "stream_id": stream_id,
                "name": latest.channel_name if latest else "",
                "category": latest.category if latest else "",
                "now": live_by_id.get(stream_id, 0),
                "peak": int(peak),
                "average": round(float(average or 0), 1),
                "peak_at": _iso_local(
                    peak_row.sampled_at if peak_row else None),
            })

        # Gráfico: espectadores por hora (Hoje) ou por dia (7/30).
        # Soma por instante da coleta no SQL (no máximo um ponto a
        # cada 5 minutos) e agrupa no fuso de Brasília aqui.
        totals = (base.filter(
                      ChannelAudienceSample.sampled_at >= start_utc)
                  .with_entities(ChannelAudienceSample.sampled_at,
                                 func.sum(ChannelAudienceSample.viewers))
                  .group_by(ChannelAudienceSample.sampled_at)
                  .order_by(ChannelAudienceSample.sampled_at)
                  .all())
        buckets = {}
        if period == "today":
            for hour in range(24):
                buckets[f"{hour:02d}h"] = 0
            for at, total in totals:
                local = at.replace(tzinfo=timezone.utc).astimezone(TZ)
                if local.date() == now_local.date():
                    key = f"{local.hour:02d}h"
                    buckets[key] = max(buckets[key], int(total or 0))
        else:
            days = 7 if period == "7d" else 30
            for back in range(days - 1, -1, -1):
                day = (now_local - timedelta(days=back)).date()
                buckets[day.strftime("%d/%m")] = 0
            for at, total in totals:
                local = at.replace(tzinfo=timezone.utc).astimezone(TZ)
                key = local.strftime("%d/%m")
                if key in buckets:
                    buckets[key] = max(buckets[key], int(total or 0))
        chart = [{"label": label, "viewers": value}
                 for label, value in buckets.items()]

        return {"period": period, "ranking": ranking, "chart": chart,
                "total_now": total_now, "channels_now": channels_now,
                "now_source": now_source,
                "collecting_since": _iso_local(first_at),
                "last_sample_at": _iso_local(last_at),
                "has_data": bool(first_at)}
