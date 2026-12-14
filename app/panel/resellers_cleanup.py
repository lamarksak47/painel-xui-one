"""Ferramenta de limpeza de revendas do XUI One.

Revenda desativada/bloqueada esquecida acumula na tabela `users`
(os usuários do painel do XUI: administradores e revendas, separados
pelo grupo em `users_groups`), pesando o banco e o backup. A
ferramenta classifica as revendas (ativas, desativadas, bloqueadas),
mostra a prévia de cada critério e só apaga depois de confirmação
forte na tela, em lotes, limpando os vínculos.

Status no XUI: 1 = ativa, 0 = desativada, qualquer outro valor
(ex.: 2) = bloqueada. Travas de segurança: revenda ativa NUNCA entra
em nenhum critério, e conta de administrador (grupo is_admin)
também nunca — a limpeza é só de revendas paradas.

O que acontece com os vínculos (mostrado na prévia):
- Linhas de cliente da revenda (`lines.member_id`): desvinculadas
  (member_id = 0) e MANTIDAS funcionando; linha só sai pela limpeza
  de linhas, se o critério dela mandar.
- Sub-revendas (`users.owner_id`): desvinculadas (owner_id = 0) e
  mantidas; sub-revenda ativa continua ativa.
- Registros ligados à revenda (logs de crédito, logs de usuário,
  vínculo sub-revenda, tickets): apagados junto.

As colunas reais são conferidas em leitura (information_schema)
porque variam entre instalações; senha de ninguém é lida/mostrada.
"""
import time
from datetime import datetime, timezone

CATEGORY_LABEL = {
    "ativas": "Ativas",
    "desativadas": "Desativadas",
    "bloqueadas": "Bloqueadas",
}
CRITERION_LABEL = {
    "disabled": "Desativadas",
    "blocked": "Bloqueadas",
    "inactive_all": "Desativadas e bloqueadas (tudo que não está ativo)",
}
_BATCH = 500
# Tabelas de registro ligadas à revenda, apagadas junto: (tabela, coluna).
_LINK_TABLES = (("users_credits_logs", "target_id"),
                ("users_credits_logs", "admin_id"),
                ("users_logs", "owner"),
                ("users_subreseller", "reseller"),
                ("users_subreseller", "subreseller"),
                ("tickets", "member_id"))


# ------------------------------------------------------------ classificação
def _status(row):
    try:
        return int(row.get("status"))
    except (TypeError, ValueError):
        return 1  # sem status legível: trata como ativa (protegida)


def is_admin(row):
    try:
        return int(row.get("is_admin") or 0) != 0
    except (TypeError, ValueError):
        return False


def is_active(row):
    """Revenda ativa: nunca pode ser apagada pela limpeza."""
    return _status(row) == 1


def classify(row):
    """Uma das três categorias (só para revendas; admin fica fora)."""
    status = _status(row)
    if status == 1:
        return "ativas"
    if status == 0:
        return "desativadas"
    return "bloqueadas"


def validate_criterion(criterion):
    if criterion not in CRITERION_LABEL:
        raise ValueError("Critério de limpeza inválido.")
    return criterion


def matches_criterion(row, criterion):
    """A revenda entra no critério? Ativa e admin nunca entram."""
    if is_admin(row) or is_active(row):
        return False
    category = classify(row)
    if criterion == "disabled":
        return category == "desativadas"
    if criterion == "blocked":
        return category == "bloqueadas"
    if criterion == "inactive_all":
        return category in ("desativadas", "bloqueadas")
    return False


# ------------------------------------------------------------------- leitura
def _fetch_rows(target):
    """Revendas do XUI conectado (sem senha), com grupo e contagem de
    linhas/sub-revendas. Em teste, um alvo falso pode expor
    resellers_rows() com as mesmas chaves."""
    if getattr(target, "kind", "") != "xui":
        rows = getattr(target, "resellers_rows", None)
        if callable(rows):
            return list(rows())
        raise ValueError("Conecte o painel ao XUI One para ver as "
                         "revendas.")
    from .xui import connect
    conn = connect(target.cfg, target.password)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'")
            cols = {r["c"] for r in cur.fetchall()}
            if "id" not in cols or "status" not in cols:
                raise ValueError("A tabela de revendas não foi encontrada "
                                 "neste XUI.")
            wanted = [c for c in ("id", "username", "status", "credits",
                                  "member_group_id", "owner_id",
                                  "last_login", "date_registered")
                      if c in cols]
            select = ", ".join(f"u.`{c}`" for c in wanted)
            cur.execute(
                f"SELECT {select}, "
                "COALESCE(g.is_admin, 0) AS is_admin, "
                "COALESCE(g.is_reseller, 0) AS is_reseller, "
                "g.group_name AS group_name, "
                "(SELECT COUNT(*) FROM `lines` l "
                " WHERE l.member_id = u.id) AS lines_count, "
                "(SELECT COUNT(*) FROM `users` s "
                " WHERE s.owner_id = u.id) AS subresellers_count "
                "FROM `users` u "
                "LEFT JOIN `users_groups` g "
                "ON g.group_id = u.member_group_id")
            return cur.fetchall()
    finally:
        conn.close()


def _credits(row):
    try:
        return float(row.get("credits") or 0)
    except (TypeError, ValueError):
        return 0.0


def _example(row):
    last = row.get("last_login")
    try:
        last = int(last) if last else None
    except (TypeError, ValueError):
        last = None
    return {
        "id": row.get("id"),
        "username": row.get("username") or "",
        "category": CATEGORY_LABEL[classify(row)],
        "group": row.get("group_name") or "",
        "credits": _credits(row),
        "lines": int(row.get("lines_count") or 0),
        "subresellers": int(row.get("subresellers_count") or 0),
        "last_login": (datetime.fromtimestamp(last, timezone.utc)
                       .strftime("%d/%m/%Y") if last else "nunca"),
    }


def resellers_stats(target):
    """Números das três categorias + total de revendas (admin fora,
    contado à parte como protegido). Somente leitura."""
    rows = _fetch_rows(target)
    counts = {k: 0 for k in CATEGORY_LABEL}
    admins = 0
    for row in rows:
        if is_admin(row):
            admins += 1
        else:
            counts[classify(row)] += 1
    return {"total": sum(counts.values()), "counts": counts,
            "admins": admins, "labels": CATEGORY_LABEL}


def _select(rows, criterion):
    return [r for r in rows if matches_criterion(r, criterion)]


def resellers_preview(target, criterion):
    """Prévia do critério: quantas revendas sairiam, o que acontece
    com linhas/sub-revendas/créditos delas e exemplos. Não apaga."""
    criterion = validate_criterion(criterion)
    rows = _fetch_rows(target)
    selected = _select(rows, criterion)
    return {
        "criterion": criterion,
        "criterion_label": CRITERION_LABEL[criterion],
        "total": sum(1 for r in rows if not is_admin(r)),
        "count": len(selected),
        "lines_unlinked": sum(int(r.get("lines_count") or 0)
                              for r in selected),
        "subresellers_unlinked": sum(
            int(r.get("subresellers_count") or 0) for r in selected),
        "with_credits": sum(1 for r in selected if _credits(r) > 0),
        "credits_total": round(sum(_credits(r) for r in selected), 2),
        "examples": [_example(r) for r in selected[:50]],
        "usernames": [r.get("username") or "" for r in selected[:5000]],
    }


# ------------------------------------------------------------------- apagar
def _chunks(ids, size=_BATCH):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _existing_link_tables(cur):
    """[(tabela, coluna)] de vínculo existentes neste XUI."""
    cur.execute(
        "SELECT TABLE_NAME AS t, COLUMN_NAME AS c "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()")
    have = {(r["t"], r["c"]) for r in cur.fetchall()}
    return [(t, c) for t, c in _LINK_TABLES if (t, c) in have]


def _delete_xui_batch(target, ids, link_tables):
    """Apaga um lote numa transação: desvincula linhas e
    sub-revendas (mantidas), limpa registros ligados e apaga as
    revendas — com trava extra no SQL (status <> 1 e grupo não
    administrador). Devolve os números do lote."""
    from .xui import connect
    conn = connect(target.cfg, target.password)
    out = {"deleted": 0, "links_removed": 0, "lines_unlinked": 0,
           "subresellers_unlinked": 0}
    try:
        with conn.cursor() as cur:
            ph = ",".join(["%s"] * len(ids))
            cur.execute(f"UPDATE `lines` SET `member_id` = 0 "
                        f"WHERE `member_id` IN ({ph})", ids)
            out["lines_unlinked"] = cur.rowcount or 0
            cur.execute(f"UPDATE `users` SET `owner_id` = 0 "
                        f"WHERE `owner_id` IN ({ph}) "
                        f"AND `id` NOT IN ({ph})", ids + ids)
            out["subresellers_unlinked"] = cur.rowcount or 0
            for table, col in link_tables:
                cur.execute(f"DELETE FROM `{table}` "
                            f"WHERE `{col}` IN ({ph})", ids)
                out["links_removed"] += cur.rowcount or 0
            cur.execute(
                f"DELETE FROM `users` WHERE `id` IN ({ph}) "
                f"AND `status` <> 1 AND `member_group_id` NOT IN "
                f"(SELECT `group_id` FROM `users_groups` "
                f" WHERE `is_admin` = 1)", ids)
            out["deleted"] = cur.rowcount or 0
        conn.commit()
        return out
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _report(criterion, total, deleted, lines_unlinked,
            subresellers_unlinked, links_removed, usernames, status):
    lines = [f"Limpeza de revendas — {CRITERION_LABEL[criterion]}",
             f"Revendas no XUI antes: {total}",
             f"Revendas apagadas: {deleted}"
             + (" (abortado no meio)" if status == "aborted" else ""),
             f"Linhas de cliente desvinculadas e mantidas: "
             f"{lines_unlinked}",
             f"Sub-revendas desvinculadas e mantidas: "
             f"{subresellers_unlinked}",
             f"Registros de vínculo limpos (logs/tickets): "
             f"{links_removed}",
             "",
             f"Revendas apagadas ({len(usernames)}):"]
    lines += [f"- {u}" for u in usernames] or ["- nenhuma"]
    return "\n".join(lines)


def run_resellers_cleanup(db, target, criterion, job_id):
    """Apaga as revendas do critério em lotes, com progresso salvo
    no job (a tela acompanha e sobrevive a atualizar a página)."""
    from .sync import ABORT_REQUESTS
    criterion = validate_criterion(criterion)
    rows = _fetch_rows(target)
    selected = _select(rows, criterion)
    ids = [int(r["id"]) for r in selected]
    usernames = [r.get("username") or "" for r in selected]
    total_before = sum(1 for r in rows if not is_admin(r))
    deleted = links_removed = processed = 0
    lines_unlinked = subresellers_unlinked = 0
    aborted = False
    link_tables = None
    if getattr(target, "kind", "") == "xui" and ids:
        from .xui import connect
        conn = connect(target.cfg, target.password)
        try:
            with conn.cursor() as cur:
                link_tables = _existing_link_tables(cur)
        finally:
            conn.close()

    def summary(status):
        return {
            "tool": "resellers_cleanup", "job_id": job_id,
            "kind": "resellers-cleanup", "criterion": criterion,
            "criterion_label": CRITERION_LABEL[criterion],
            "status": status, "total": len(ids), "processed": processed,
            "deleted": deleted, "links_removed": links_removed,
            "lines_unlinked": lines_unlinked,
            "subresellers_unlinked": subresellers_unlinked,
            "total_before": total_before,
            "log": [], "details": [],
            "report_text": _report(criterion, total_before, deleted,
                                   lines_unlinked,
                                   subresellers_unlinked, links_removed,
                                   usernames[:deleted], status),
            # compatibilidade com a tela de Relatório
            "bouquet": CRITERION_LABEL[criterion],
            "m3u_qty": total_before, "target_qty_before": total_before,
            "inserted": 0, "updated": 0, "skipped": 0,
        }

    def save(status="running"):
        db.save_job(job_id, "resellers-cleanup", criterion, status,
                    summary(status))

    save()
    for batch in _chunks(ids):
        if job_id in ABORT_REQUESTS:
            aborted = True
            break
        if getattr(target, "kind", "") == "xui":
            out = _delete_xui_batch(target, batch, link_tables or [])
        else:
            # Alvo falso (testes): delete_resellers devolve os números.
            out = target.delete_resellers(batch) or {}
            out.setdefault("deleted", len(batch))
        deleted += out.get("deleted", 0)
        links_removed += out.get("links_removed", 0)
        lines_unlinked += out.get("lines_unlinked", 0)
        subresellers_unlinked += out.get("subresellers_unlinked", 0)
        processed += len(batch)
        save()
        time.sleep(0.05)  # respiro para o banco do cliente
    status = "aborted" if aborted else "done"
    save(status)
    db.log(f"Limpeza de revendas ({CRITERION_LABEL[criterion]}): "
           f"{deleted} revendas apagadas de {total_before}, "
           f"{lines_unlinked} linhas desvinculadas e mantidas, "
           f"{subresellers_unlinked} sub-revendas desvinculadas, "
           f"{links_removed} registros de vínculo limpos"
           + (" (abortado)" if aborted else "") + ".",
           job_id=job_id)
    ABORT_REQUESTS.discard(job_id)
    return summary(status)
