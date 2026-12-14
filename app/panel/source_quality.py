"""Ranking de qualidade das fontes (domínios dos links principais).

Base de dados, sem inventar número:

- O histórico do monitor de canais (panel_settings) só registra
  EVENTOS: queda confirmada, troca para o backup e todas as
  fontes offline, com domínio e canal. Dele saem quedas, canais
  afetados e última queda do período anterior a esta tela.
- Disponibilidade honesta precisa do denominador (verificações
  ok/total), que o histórico não tem. Por isso, a partir desta
  função, cada ciclo do monitor grava um agregado leve por hora
  e por domínio (source_quality_hours): verificações, OK, canais
  atendidos, quedas novas, todas-offline e trocas. A
  disponibilidade nasce daí em diante; antes de juntar base
  suficiente a tela mostra "coletando", nunca um % chutado.
- Para não contar a mesma queda duas vezes, quedas a partir do
  primeiro registro agregado vêm do agregado; as anteriores, do
  histórico do monitor.

Só domínio, nunca link com usuário/senha. Escopo sempre por
panel_id: um painel nunca vê fonte de outro. Retenção de 90 dias.
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import models
from ..models import PanelSetting, SourceQualityHour

TZ = ZoneInfo("America/Sao_Paulo")
RETENTION_DAYS = 90
PERIODS = (7, 30)
# Base mínima para exibir disponibilidade: menos que isso é
# "coletando" (um ciclo só não vira selo de qualidade).
MIN_CHECKS_FOR_AVAILABILITY = 30
_SINCE_KEY = "source_quality_since"
_SEAL_ORDER = {"Excelente": 0, "Boa": 1, "Instável": 2,
               "Ruim": 3, "Coletando": 4}


def seal_for(availability):
    """Selo a partir da disponibilidade medida (% de verificações
    OK do monitor no período). Critério exibido na tela."""
    if availability is None:
        return "Coletando"
    if availability >= 99.5:
        return "Excelente"
    if availability >= 98:
        return "Boa"
    if availability >= 95:
        return "Instável"
    return "Ruim"


def _to_utc_naive(moment):
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_local(moment_utc):
    if moment_utc is None:
        return None
    return (moment_utc.replace(tzinfo=timezone.utc)
            .astimezone(TZ).isoformat())


def record_cycle(panel_id, per_domain, now=None):
    """Grava o agregado de um ciclo (ou fatia) do monitor.

    per_domain: {domínio: {checks, ok, channels, falls,
    affected_ids, all_offline, swaps}}. Soma na hora cheia (UTC),
    união dos canais afetados, retenção de 90 dias só deste
    painel. Devolve quantos domínios foram registrados."""
    if not panel_id or not per_domain:
        return 0
    now = now or datetime.now(TZ)
    now_utc = _to_utc_naive(now)
    hour = now_utc.replace(minute=0, second=0, microsecond=0)
    recorded = 0
    with models.session() as s:
        marker = s.get(PanelSetting, (panel_id, _SINCE_KEY))
        if marker is None:
            s.add(PanelSetting(panel_id=panel_id, key=_SINCE_KEY,
                               value=now_utc.isoformat()))
        for domain, agg in per_domain.items():
            domain = (str(domain or "").strip() or "sem domínio")[:255]
            checks = int(agg.get("checks") or 0)
            if checks < 1:
                continue
            row = (s.query(SourceQualityHour)
                   .filter_by(panel_id=panel_id, domain=domain,
                              hour_at=hour).first())
            if row is None:
                row = SourceQualityHour(
                    panel_id=panel_id, domain=domain, hour_at=hour,
                    checks=0, ok_checks=0, channels_max=0, falls=0,
                    all_offline=0, swaps=0, affected_ids="[]",
                    cycles=0)
                s.add(row)
                s.flush()
            row.checks += checks
            row.ok_checks += int(agg.get("ok") or 0)
            row.channels_max = max(row.channels_max or 0,
                                   int(agg.get("channels") or 0))
            row.falls += int(agg.get("falls") or 0)
            row.all_offline += int(agg.get("all_offline") or 0)
            row.swaps += int(agg.get("swaps") or 0)
            row.cycles = (row.cycles or 0) + 1
            try:
                affected = set(json.loads(row.affected_ids or "[]"))
            except Exception:
                affected = set()
            for cid in agg.get("affected_ids") or []:
                try:
                    affected.add(int(cid))
                except Exception:
                    continue
            row.affected_ids = json.dumps(sorted(affected))
            recorded += 1
        cutoff = now_utc - timedelta(days=RETENTION_DAYS)
        (s.query(SourceQualityHour)
         .filter(SourceQualityHour.panel_id == panel_id,
                 SourceQualityHour.hour_at < cutoff)
         .delete(synchronize_session=False))
        s.commit()
    return recorded


def _history_events(history, since_utc, until_utc):
    """Quedas do histórico do monitor anteriores ao primeiro
    registro agregado (depois dele, quem conta é o agregado).
    Devolve {domínio: {falls, affected(set), all_offline, swaps,
    last_fall_utc, by_day{data_local: quedas}}}."""
    out = {}
    for entry in history or []:
        if entry.get("kind") not in ("down", "swap", "all_offline"):
            continue
        try:
            at = datetime.fromisoformat(entry.get("at") or "")
        except Exception:
            continue
        at_utc = _to_utc_naive(at)
        if at_utc < since_utc or at_utc >= until_utc:
            continue
        for detail in entry.get("details") or []:
            domain = (detail.get("domain") or "").strip() or "sem domínio"
            dom = out.setdefault(domain, {
                "falls": 0, "affected": set(), "all_offline": 0,
                "swaps": 0, "last_fall_utc": None, "by_day": {}})
            is_fall = bool(detail.get("newly_down")) or (
                entry["kind"] == "down" and "newly_down" not in detail)
            if is_fall:
                dom["falls"] += 1
                day = at_utc.replace(tzinfo=timezone.utc).astimezone(TZ).date()
                dom["by_day"][day] = dom["by_day"].get(day, 0) + 1
                if dom["last_fall_utc"] is None or at_utc > dom["last_fall_utc"]:
                    dom["last_fall_utc"] = at_utc
            if entry["kind"] == "all_offline":
                dom["all_offline"] += 1
            if entry["kind"] == "swap":
                dom["swaps"] += 1
            if detail.get("id") is not None:
                try:
                    dom["affected"].add(int(detail["id"]))
                except Exception:
                    pass
    return out


def report(panel_id, days=30, history=None, monitor_enabled=False,
           now=None):
    """Ranking das fontes do período, só deste painel, da melhor
    para a pior."""
    if days not in PERIODS:
        days = 30
    now = now or datetime.now(TZ)
    now_utc = _to_utc_naive(now)
    now_local = now_utc.replace(tzinfo=timezone.utc).astimezone(TZ)
    start_local = (now_local - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start_utc = _to_utc_naive(start_local)

    with models.session() as s:
        marker = s.get(PanelSetting, (panel_id, _SINCE_KEY))
        since_raw = marker.value if marker else None
        rows = (s.query(SourceQualityHour)
                .filter(SourceQualityHour.panel_id == panel_id,
                        SourceQualityHour.hour_at >= start_utc)
                .all())
        first_row = (s.query(SourceQualityHour.hour_at)
                     .filter_by(panel_id=panel_id)
                     .order_by(SourceQualityHour.hour_at.asc())
                     .first())
    try:
        aggregate_since = (datetime.fromisoformat(since_raw)
                           if since_raw else None)
    except Exception:
        aggregate_since = None
    if aggregate_since is not None and aggregate_since.tzinfo is not None:
        aggregate_since = _to_utc_naive(aggregate_since)

    sources = {}

    def _src(domain):
        return sources.setdefault(domain, {
            "domain": domain, "checks": 0, "ok_checks": 0,
            "channels_max": 0, "falls": 0, "affected": set(),
            "all_offline": 0, "swaps": 0, "last_fall_utc": None,
            "by_day": {}})

    # Agregado novo: verificações (disponibilidade) + quedas daí
    # em diante.
    last_check_utc = None
    for row in rows:
        dom = _src(row.domain)
        dom["checks"] += row.checks or 0
        dom["ok_checks"] += row.ok_checks or 0
        dom["channels_max"] = max(dom["channels_max"],
                                  row.channels_max or 0)
        dom["falls"] += row.falls or 0
        dom["all_offline"] += row.all_offline or 0
        dom["swaps"] += row.swaps or 0
        try:
            dom["affected"].update(
                int(c) for c in json.loads(row.affected_ids or "[]"))
        except Exception:
            pass
        if row.falls:
            day = (row.hour_at.replace(tzinfo=timezone.utc)
                   .astimezone(TZ).date())
            dom["by_day"][day] = dom["by_day"].get(day, 0) + row.falls
            if dom["last_fall_utc"] is None or row.hour_at > dom["last_fall_utc"]:
                # Hora da última queda registrada (precisão de hora).
                dom["last_fall_utc"] = row.hour_at
        if last_check_utc is None or row.hour_at > last_check_utc:
            last_check_utc = row.hour_at

    # Histórico do monitor: só o que é anterior ao agregado.
    history_until = aggregate_since or now_utc + timedelta(seconds=1)
    for domain, ev in _history_events(
            history, start_utc, history_until).items():
        dom = _src(domain)
        dom["falls"] += ev["falls"]
        dom["affected"].update(ev["affected"])
        dom["all_offline"] += ev["all_offline"]
        dom["swaps"] += ev["swaps"]
        for day, n in ev["by_day"].items():
            dom["by_day"][day] = dom["by_day"].get(day, 0) + n
        if ev["last_fall_utc"] and (
                dom["last_fall_utc"] is None
                or ev["last_fall_utc"] > dom["last_fall_utc"]):
            dom["last_fall_utc"] = ev["last_fall_utc"]

    ranking = []
    for dom in sources.values():
        checks = dom["checks"]
        availability = None
        if checks >= MIN_CHECKS_FOR_AVAILABILITY:
            availability = round(dom["ok_checks"] * 100 / checks, 1)
        affected = len(dom["affected"])
        channels = max(dom["channels_max"], affected)
        ranking.append({
            "domain": dom["domain"],
            "channels": channels,
            "channels_is_minimum": dom["channels_max"] < affected
                                   or checks == 0,
            "falls": dom["falls"],
            "affected_channels": affected,
            "all_offline": dom["all_offline"],
            "swaps": dom["swaps"],
            "checks": checks,
            "availability": availability,
            "seal": seal_for(availability),
            "last_fall_at": _iso_local(dom["last_fall_utc"]),
            "_by_day": dom["by_day"],
        })
    ranking.sort(key=lambda r: (
        _SEAL_ORDER.get(r["seal"], 9),
        -(r["availability"] if r["availability"] is not None else -1),
        r["falls"], r["domain"]))

    # Gráfico: quedas por dia (total) + quanto foi da pior fonte.
    worst = max(ranking, key=lambda r: r["falls"], default=None)
    if worst and not worst["falls"]:
        worst = None
    chart = []
    for back in range(days - 1, -1, -1):
        day = (now_local - timedelta(days=back)).date()
        total = sum(r["_by_day"].get(day, 0) for r in ranking)
        chart.append({
            "label": day.strftime("%d/%m"),
            "falls": total,
            "worst_domain": worst["domain"] if worst else None,
            "worst_falls": worst["_by_day"].get(day, 0) if worst else 0,
        })
    for r in ranking:
        r.pop("_by_day", None)

    most_stable = ranking[0] if ranking else None
    most_falls = worst
    return {
        "days": days,
        "ranking": ranking,
        "chart": chart,
        "sources_total": len(ranking),
        "total_falls": sum(r["falls"] for r in ranking),
        "most_stable": ({"domain": most_stable["domain"],
                         "seal": most_stable["seal"],
                         "availability": most_stable["availability"],
                         "falls": most_stable["falls"]}
                        if most_stable else None),
        "most_falls": ({"domain": most_falls["domain"],
                        "falls": most_falls["falls"]}
                       if most_falls else None),
        "monitor_enabled": bool(monitor_enabled),
        "collecting_since": _iso_local(
            aggregate_since or (first_row[0] if first_row else None)),
        "last_check_at": _iso_local(last_check_utc),
        "min_checks": MIN_CHECKS_FOR_AVAILABILITY,
        "has_data": bool(ranking),
    }
