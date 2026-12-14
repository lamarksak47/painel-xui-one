"""Ferramenta de limpeza de linhas do XUI One.

Linhas antigas (cliente vencido há muito tempo, teste esquecido,
linha desativada) acumulam na tabela `lines`, pesando o banco e o
backup. A ferramenta lê e classifica todas as linhas (ativas,
desativadas, vencidas, testes ativos, testes desativados/vencidos),
mostra a prévia de cada critério de limpeza e só apaga depois de
confirmação forte na tela, em lotes, limpando os vínculos
(atividade/logs) das linhas apagadas.

Trava de segurança: linha ativa e válida (habilitada e dentro do
vencimento, teste ou não) NUNCA entra em nenhum critério. Se a
seleção esbarrar em alguma, ela é excluída e contada como bloqueada.

As colunas reais de `lines` são conferidas em leitura
(information_schema) porque variam entre instalações do XUI; a senha
da linha nunca é lida nem mostrada.
"""
import time
from datetime import datetime, timezone

CATEGORY_LABEL = {
    "ativas": "Ativas",
    "desativadas": "Desativadas",
    "vencidas": "Vencidas",
    "testes_ativos": "Testes ativos",
    "testes_desativados": "Testes desativados/vencidos",
}
CRITERION_LABEL = {
    "expired_days": "Vencidas há mais de X dias",
    "trials_dead": "Testes vencidos/desativados",
    "disabled": "Desativadas",
}
_BATCH = 500
# Tabelas de atividade/log ligadas à linha (por line_id ou user_id).
# Só essas são limpas junto; qualquer outra tabela com coluna line_id
# também entra (vínculo explícito com a linha).
_LINK_TABLES = ("lines_activity", "lines_logs", "lines_live",
                "lines_divergence", "detect_restream_logs")


# ------------------------------------------------------------ classificação
def _truthy(value, default=1):
    if value is None:
        return bool(default)
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return str(value).strip().lower() in ("1", "true", "yes", "sim")


def _epoch(value):
    """exp_date/created_at do XUI -> epoch (segundos) ou None.
    Aceita int/float, datetime e texto; 0/vazio = sem vencimento."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    text = str(value).strip()
    if not text or text in ("0", "0000-00-00 00:00:00"):
        return None
    if text.isdigit():
        return int(text) if int(text) > 0 else None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _enabled(row):
    return (_truthy(row.get("enabled"), 1)
            and _truthy(row.get("admin_enabled"), 1))


def _expired(row, now):
    exp = _epoch(row.get("exp_date"))
    return exp is not None and exp < now


def is_active_valid(row, now):
    """Linha habilitada e dentro do vencimento: nunca pode ser apagada
    pela limpeza, seja teste ou linha normal."""
    return _enabled(row) and not _expired(row, now)


def classify(row, now):
    """Uma das cinco categorias, sem sobreposição."""
    trial = _truthy(row.get("is_trial"), 0)
    enabled = _enabled(row)
    expired = _expired(row, now)
    if trial:
        return "testes_ativos" if (enabled and not expired) \
            else "testes_desativados"
    if expired:
        return "vencidas"
    if not enabled:
        return "desativadas"
    return "ativas"


def validate_criterion(criterion, days):
    if criterion not in CRITERION_LABEL:
        raise ValueError("Critério de limpeza inválido.")
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 365
    if criterion == "expired_days" and not (0 <= days <= 36500):
        raise ValueError("Informe há quantos dias a linha venceu "
                         "(entre 0 e 36500 dias; 0 = todas as vencidas).")
    return criterion, days


def matches_criterion(row, criterion, days, now):
    """A linha entra no critério? Linha ativa/válida nunca entra."""
    if is_active_valid(row, now):
        return False
    trial = _truthy(row.get("is_trial"), 0)
    enabled = _enabled(row)
    expired = _expired(row, now)
    if criterion == "expired_days":
        exp = _epoch(row.get("exp_date"))
        return (not trial and exp is not None
                and exp < now - days * 86400)
    if criterion == "trials_dead":
        return trial and (expired or not enabled)
    if criterion == "disabled":
        return not trial and not enabled
    return False


# ------------------------------------------------------------------- leitura
def _fetch_rows(target):
    """Linhas do XUI conectado (sem a senha). Em teste, um alvo falso
    pode expor lines_rows() com as mesmas chaves."""
    if getattr(target, "kind", "") != "xui":
        rows = getattr(target, "lines_rows", None)
        if callable(rows):
            return list(rows())
        raise ValueError("Conecte o painel ao XUI One para ver as linhas.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'lines'")
            cols = {r["c"] for r in cur.fetchall()}
            if "id" not in cols:
                raise ValueError("A tabela de linhas não foi encontrada "
                                 "neste XUI.")
            wanted = [c for c in ("id", "username", "enabled",
                                  "admin_enabled", "exp_date", "is_trial",
                                  "created_at") if c in cols]
            cur.execute("SELECT " + ", ".join(f"`{c}`" for c in wanted)
                        + " FROM `lines`")
            return cur.fetchall()
    finally:
        conn.close()


def _example(row, now):
    exp = _epoch(row.get("exp_date"))
    return {
        "id": row.get("id"),
        "username": row.get("username") or "",
        "category": CATEGORY_LABEL[classify(row, now)],
        "trial": _truthy(row.get("is_trial"), 0),
        "exp_date": (datetime.fromtimestamp(exp, timezone.utc)
                     .strftime("%d/%m/%Y") if exp else "sem vencimento"),
    }


def lines_stats(target, now=None):
    """Números das cinco categorias + total. Somente leitura."""
    now = int(now or time.time())
    rows = _fetch_rows(target)
    counts = {k: 0 for k in CATEGORY_LABEL}
    for row in rows:
        counts[classify(row, now)] += 1
    return {"total": len(rows), "counts": counts,
            "labels": CATEGORY_LABEL}


def _select(rows, criterion, days, now):
    selected, blocked = [], 0
    for row in rows:
        if matches_criterion(row, criterion, days, now):
            selected.append(row)
        elif is_active_valid(row, now):
            # Não é bloqueio de verdade: ativa/válida fica fora por
            # desenho. Só contamos se o critério, sem a trava, pegaria.
            raw = dict(row)
            if _matches_without_guard(raw, criterion, days, now):
                blocked += 1
    return selected, blocked


def _matches_without_guard(row, criterion, days, now):
    trial = _truthy(row.get("is_trial"), 0)
    enabled = _enabled(row)
    expired = _expired(row, now)
    if criterion == "expired_days":
        exp = _epoch(row.get("exp_date"))
        return not trial and exp is not None and exp < now - days * 86400
    if criterion == "trials_dead":
        return trial and (expired or not enabled)
    if criterion == "disabled":
        return not trial and not enabled
    return False


def lines_preview(target, criterion, days=365, now=None):
    """Prévia do critério: quantas linhas sairiam e exemplos.
    Não apaga nada."""
    criterion, days = validate_criterion(criterion, days)
    now = int(now or time.time())
    rows = _fetch_rows(target)
    selected, blocked = _select(rows, criterion, days, now)
    return {
        "criterion": criterion,
        "criterion_label": CRITERION_LABEL[criterion],
        "days": days,
        "total": len(rows),
        "count": len(selected),
        "blocked_active": blocked,
        "examples": [_example(r, now) for r in selected[:50]],
        "usernames": [r.get("username") or "" for r in selected[:5000]],
    }


# ------------------------------------------------------------------- apagar
def _chunks(ids, size=_BATCH):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _link_columns(cur):
    """[(tabela, coluna)] de vínculo com a linha existentes neste XUI."""
    cur.execute(
        "SELECT TABLE_NAME AS t, COLUMN_NAME AS c "
        "FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() "
        "AND COLUMN_NAME IN ('line_id', 'user_id')")
    out = []
    for r in cur.fetchall():
        if r["c"] == "line_id" or r["t"] in _LINK_TABLES:
            if r["t"] != "lines":
                out.append((r["t"], r["c"]))
    return sorted(set(out))


def _delete_xui_batch(target, ids, link_cols):
    """Apaga um lote numa transação: vínculos primeiro, linhas depois.
    Devolve quantos registros de vínculo saíram."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    removed_links = 0
    try:
        with conn.cursor() as cur:
            ph = ",".join(["%s"] * len(ids))
            for table, col in link_cols:
                cur.execute(f"DELETE FROM `{table}` WHERE `{col}` IN ({ph})",
                            ids)
                removed_links += cur.rowcount or 0
            cur.execute(f"DELETE FROM `lines` WHERE `id` IN ({ph})", ids)
            deleted = cur.rowcount or 0
        conn.commit()
        return deleted, removed_links
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _report(criterion, days, total, deleted, blocked, links_removed,
            usernames, status):
    label = CRITERION_LABEL[criterion]
    if criterion == "expired_days":
        label = f"Vencidas há mais de {days} dias"
    lines = [f"Limpeza de linhas — {label}",
             f"Linhas no XUI antes: {total}",
             f"Linhas apagadas: {deleted}"
             + (" (abortado no meio)" if status == "aborted" else ""),
             f"Registros de vínculo limpos (atividade/logs): "
             f"{links_removed}"]
    if blocked:
        lines.append(f"Linhas ativas/válidas protegidas pela trava: "
                     f"{blocked}")
    lines.append("")
    lines.append(f"Usuários apagados ({len(usernames)}):")
    lines += [f"- {u}" for u in usernames] or ["- nenhum"]
    return "\n".join(lines)


def run_lines_cleanup(db, target, criterion, days, job_id, now=None):
    """Apaga as linhas do critério em lotes, com progresso salvo no
    job (a tela acompanha e sobrevive a atualizar a página)."""
    from .sync import ABORT_REQUESTS
    criterion, days = validate_criterion(criterion, days)
    now = int(now or time.time())
    rows = _fetch_rows(target)
    selected, blocked = _select(rows, criterion, days, now)
    ids = [int(r["id"]) for r in selected]
    usernames = [r.get("username") or "" for r in selected]
    total_before = len(rows)
    deleted = links_removed = processed = 0
    aborted = False
    link_cols = None
    if getattr(target, "kind", "") == "xui" and ids:
        from .xui import connect
        conn = connect(target.cfg, target.password)
        try:
            with conn.cursor() as cur:
                link_cols = _link_columns(cur)
        finally:
            conn.close()

    def summary(status):
        return {
            "tool": "lines_cleanup", "job_id": job_id,
            "kind": "lines-cleanup", "criterion": criterion,
            "criterion_label": CRITERION_LABEL[criterion], "days": days,
            "status": status, "total": len(ids), "processed": processed,
            "deleted": deleted, "blocked_active": blocked,
            "links_removed": links_removed, "total_before": total_before,
            "log": [], "details": [],
            "report_text": _report(criterion, days, total_before, deleted,
                                   blocked, links_removed,
                                   usernames[:deleted], status),
            # compatibilidade com a tela de Relatório
            "bouquet": CRITERION_LABEL[criterion],
            "m3u_qty": total_before, "target_qty_before": total_before,
            "inserted": 0, "updated": 0, "skipped": blocked,
        }

    def save(status="running"):
        db.save_job(job_id, "lines-cleanup", criterion, status,
                    summary(status))

    save()
    for batch in _chunks(ids):
        if job_id in ABORT_REQUESTS:
            aborted = True
            break
        if getattr(target, "kind", "") == "xui":
            d, links = _delete_xui_batch(target, batch, link_cols or [])
        else:
            # Alvo falso (testes): delete_lines devolve vínculos limpos.
            links = target.delete_lines(batch) or 0
            d = len(batch)
        deleted += d
        links_removed += links
        processed += len(batch)
        save()
        time.sleep(0.05)  # respiro para o banco do cliente
    status = "aborted" if aborted else "done"
    save(status)
    db.log(f"Limpeza de linhas ({CRITERION_LABEL[criterion]}"
           f"{f', mais de {days} dias' if criterion == 'expired_days' else ''}): "
           f"{deleted} linhas apagadas de {total_before}, "
           f"{links_removed} registros de vínculo limpos"
           + (f", {blocked} ativas/válidas protegidas" if blocked else "")
           + (" (abortado)" if aborted else "") + ".",
           job_id=job_id)
    ABORT_REQUESTS.discard(job_id)
    return summary(status)
