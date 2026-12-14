"""Trava de atualização segura: nunca reiniciar com trabalho rodando.

Atualização é abrangente (um código para todos os painéis), mas o
reinício do serviço nunca pode derrubar sincronia ou função pesada
de cliente no meio. Antes de reiniciar, o deploy consulta esta
trava: se houver job pesado em andamento em QUALQUER painel, o
reinício é recusado (ou adiado com --wait) e fica registrado no
log de auditoria, com painel, função e desde quando roda.

Uso no servidor:
    python -m app.deploy_guard            # só confere
    python -m app.deploy_guard --wait 600 # espera até 10 min
Saída 0 = livre para reiniciar; 2 = trabalho em andamento.
Forçar só em emergência, com ALPSYNC_DEPLOY_FORCE=1 (fica auditado).
"""
import os
import sys
import time

from . import models


def running_heavy_jobs():
    """Jobs pesados em andamento em qualquer painel."""
    with models.session() as s:
        rows = (s.query(models.PanelJob)
                .filter_by(status="running")
                .order_by(models.PanelJob.started_at.asc()).all())
        panels = {p.id: p.code for p in s.query(models.Panel).filter(
            models.Panel.id.in_([r.panel_id for r in rows])).all()
        } if rows else {}
        return [{"job_id": r.id, "kind": r.kind,
                 "panel_id": r.panel_id,
                 "panel_code": panels.get(r.panel_id),
                 "started_at": r.started_at.isoformat(
                     timespec="seconds") if r.started_at else None}
                for r in rows]


def _audit(action, detail):
    try:
        with models.session() as s:
            s.add(models.AuditLog(actor="deploy", action=action,
                                  detail=detail))
            s.commit()
    except Exception:
        pass  # auditoria nunca pode travar o deploy


def check_safe_to_restart(wait_seconds=0, poll_seconds=10,
                          _sleep=time.sleep, _jobs=running_heavy_jobs):
    """(livre, jobs). Com wait, aguarda os trabalhos terminarem."""
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        jobs = _jobs()
        if not jobs:
            return True, []
        if time.monotonic() >= deadline:
            return False, jobs
        _sleep(min(poll_seconds,
                   max(0.1, deadline - time.monotonic())))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    wait = 0
    if "--wait" in argv:
        i = argv.index("--wait")
        try:
            wait = int(argv[i + 1])
        except (IndexError, ValueError):
            print("Uso: python -m app.deploy_guard [--wait SEGUNDOS]")
            return 64
    models.init_db()
    free, jobs = check_safe_to_restart(wait_seconds=wait)
    if free:
        print("Atualização segura: nenhum trabalho pesado em "
              "andamento. Pode reiniciar.")
        return 0
    detail = "; ".join(
        f"painel {j['panel_code'] or j['panel_id']} · {j['kind']} "
        f"desde {j['started_at']}" for j in jobs)
    if os.environ.get("ALPSYNC_DEPLOY_FORCE") == "1":
        _audit("deploy_restart_forced",
               f"Reinício forçado com trabalho rodando: {detail}")
        print(f"ATENÇÃO: reinício FORÇADO com trabalho rodando: "
              f"{detail}")
        return 0
    _audit("deploy_restart_refused",
           f"Reinício recusado, trabalho em andamento: {detail}")
    print("Atualização adiada: há trabalho pesado em andamento e "
          f"o reinício derrubaria o cliente no meio. {detail}")
    print("Aguarde terminar ou rode com --wait SEGUNDOS.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
