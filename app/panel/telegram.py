"""Notificação no Telegram ao fim de uma sincronia.

O bot é configurado uma só vez na tela de sincronia (abaixo do buquê):
token do bot + chat ID compartilhados, e um liga/desliga por tipo
(filmes/séries/canais). Se não estiver configurado, a sincronia roda
normal, sem erro e sem travar — o envio nunca pode quebrar o job.

O token é uma credencial: fica guardado criptografado com o mesmo
Fernet que o painel já usa para a senha do XUI, nunca é mostrado
inteiro na tela e nunca vai para log. Envio via `requests` direto na
API do Telegram (sendMessage / sendDocument), sem dependência nova.
"""
import io
import json
import threading

import requests

from .db import get_fernet
from .sync import added_text, report_text

SETTING_KEY = "telegram_bot"
API_BASE = "https://api.telegram.org"
TIMEOUT = 15
# Limite do Telegram por mensagem (4096). Usamos 4000 para ter folga.
CHUNK_LIMIT = 4000
# Acima disso, mandar o relatório completo como documento em vez de
# encher o chat com muitas mensagens seguidas.
DOC_THRESHOLD = 12000

KINDS = ("movie", "series", "channel")
KIND_LABEL = {"movie": "filmes", "series": "séries", "channel": "canais"}


def _blank_enabled():
    return {k: False for k in KINDS}


def load_config(db, data_dir):
    """Configuração do bot: token descriptografado, chat_id e
    liga/desliga por tipo. Sem configuração, devolve tudo vazio."""
    raw = db.get_setting(SETTING_KEY)
    cfg = {"token": "", "chat_id": "", "enabled": _blank_enabled()}
    if not raw:
        return cfg
    try:
        saved = json.loads(raw)
    except Exception:
        return cfg
    cfg["chat_id"] = (saved.get("chat_id") or "").strip()
    enabled = saved.get("enabled") or {}
    for k in KINDS:
        cfg["enabled"][k] = bool(enabled.get(k))
    token_enc = saved.get("token_enc") or ""
    if token_enc:
        try:
            fernet = get_fernet(data_dir)
            cfg["token"] = fernet.decrypt(token_enc.encode()).decode()
        except Exception:
            cfg["token"] = ""
    return cfg


def save_config(db, data_dir, token=None, chat_id=None, enabled=None):
    """Grava a configuração (mescla com a salva). token em branco ou
    None mantém o token já salvo; token novo é criptografado com
    Fernet antes de ir para o banco. Devolve o status (sem o token)."""
    current = load_config(db, data_dir)
    new_enabled = dict(current["enabled"])
    if isinstance(enabled, dict):
        for k in KINDS:
            if k in enabled:
                new_enabled[k] = bool(enabled[k])
    token_enc = ""
    raw = db.get_setting(SETTING_KEY)
    if raw:
        try:
            token_enc = json.loads(raw).get("token_enc") or ""
        except Exception:
            token_enc = ""
    if token:
        fernet = get_fernet(data_dir)
        token_enc = fernet.encrypt(token.strip().encode()).decode()
    saved = {"token_enc": token_enc,
             "chat_id": (chat_id if chat_id is not None else current["chat_id"]).strip(),
             "enabled": new_enabled}
    db.set_setting(SETTING_KEY, json.dumps(saved, ensure_ascii=False))
    return status(db, data_dir)


def status(db, data_dir):
    """O que a tela mostra: configurado ou não, chat_id, os últimos 4
    caracteres do token (nunca o token inteiro) e o liga/desliga."""
    cfg = load_config(db, data_dir)
    token = cfg["token"]
    return {"configured": bool(token and cfg["chat_id"]),
            "chat_id": cfg["chat_id"],
            "token_tail": token[-4:] if token else "",
            "enabled": cfg["enabled"]}


def _post(method, token, **kwargs):
    """Chamada à API do Telegram. Erro vira exceção com a descrição
    que o Telegram devolveu (sem o token na mensagem)."""
    url = f"{API_BASE}/bot{token}/{method}"
    try:
        resp = requests.post(url, timeout=TIMEOUT, **kwargs)
    except Exception as exc:
        raise RuntimeError(f"não foi possível falar com o Telegram: {exc}")
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    if not resp.ok or not payload.get("ok"):
        desc = (payload.get("description") or f"HTTP {resp.status_code}").strip()
        raise RuntimeError(f"Telegram recusou o envio: {desc}")
    return payload


def send_message(token, chat_id, text):
    _post("sendMessage", token,
          json={"chat_id": chat_id, "text": text})


def send_document(token, chat_id, filename, content, caption=""):
    files = {"document": (filename, io.BytesIO(content.encode("utf-8")))}
    data = {"chat_id": chat_id, "caption": caption[:1024]}
    _post("sendDocument", token, data=data, files=files)


def send_test(db, data_dir, token=None, chat_id=None):
    """Mensagem de teste do botão \"Testar envio\". Usa o token/chat
    informados (sem salvar) ou a configuração salva. Devolve
    (ok, mensagem para a tela)."""
    cfg = load_config(db, data_dir)
    use_token = (token or "").strip() or cfg["token"]
    use_chat = (chat_id or "").strip() or cfg["chat_id"]
    if not use_token or not use_chat:
        return False, "Configure o token do bot e o chat ID antes de testar."
    try:
        send_message(use_token, use_chat, "Painel XUI One conectado ✅")
    except Exception as exc:
        return False, str(exc)
    return True, "Mensagem de teste enviada — confira no Telegram."


def split_text(text, limit=CHUNK_LIMIT):
    """Divide um texto longo em pedaços de até `limit` caracteres,
    cortando nas quebras de linha para não partir uma linha no meio."""
    if len(text) <= limit:
        return [text] if text else []
    parts, current = [], ""
    for line in text.split("\n"):
        piece = line + "\n"
        if len(current) + len(piece) > limit and current:
            parts.append(current.rstrip("\n"))
            current = ""
        if len(piece) > limit:
            # Linha maior que o limite: corta em pedaços.
            while len(piece) > limit:
                parts.append(piece[:limit])
                piece = piece[limit:]
            current = piece
        else:
            current += piece
    if current.strip():
        parts.append(current.rstrip("\n"))
    return parts


def build_messages(kind, summary):
    """Monta o que será enviado ao fim do job. Devolve uma lista de
    ações: (\"msg\", texto) ou (\"doc\", legenda, nome_arquivo, conteúdo).

    - Erro/aborto/bloqueio: um aviso curto.
    - Concluída: resumo (totais) + o texto de \"Adicionados e
      atualizados\" no formato que o Alan já usa. Curto vai numa só
      mensagem; médio é dividido em partes; muito grande vai o resumo
      por mensagem e o relatório completo como documento."""
    label = KIND_LABEL.get(kind, kind)
    st = (summary or {}).get("status") or ""
    date = (summary or {}).get("finished_date") or ""
    if st == "aborted":
        return [("msg", f"⚠️ Sincronia de {label} abortada{(' em ' + date) if date else ''}.")]
    if st == "error":
        detail = ""
        details = (summary or {}).get("details") or []
        if details:
            detail = f" — {details[-1]}"
        return [("msg", f"❌ Sincronia de {label} terminou com erro{(' em ' + date) if date else ''}{detail}")]
    if st == "blocked":
        return [("msg", f"⏸️ Sincronia de {label} bloqueada pela trava de quantidade: lista e alvo têm a mesma quantidade, nada foi alterado.")]
    # Concluída.
    ins = (summary or {}).get("inserted", 0)
    upd = (summary or {}).get("updated", 0)
    skip = (summary or {}).get("skipped", 0)
    header = [f"✅ Sincronia de {label} concluída{(' — ' + date) if date else ''}",
              f"Inseridos: {ins} | Atualizados: {upd} | Pulados: {skip}"]
    corr = (summary or {}).get("correction_total") or 0
    if corr:
        header.append(f"Correções de itens já existentes: {corr}")
    wiped = (summary or {}).get("wiped") or {}
    if (summary or {}).get("mode") == "fresh" and wiped:
        header.append(f"Modo do zero: apagados {wiped.get('streams', 0)} streams, "
                      f"{wiped.get('series_rows', 0)} séries e "
                      f"{wiped.get('categories_deleted', 0)} categorias antigas.")
    header_text = "\n".join(header)
    try:
        details_text = added_text(kind, summary or {})
    except Exception:
        details_text = ""
    full = (header_text + "\n\n" + details_text).strip()
    if len(full) <= CHUNK_LIMIT:
        return [("msg", full)]
    if len(full) <= DOC_THRESHOLD:
        return [("msg", part) for part in split_text(full)]
    # Muito grande: resumo por mensagem + relatório completo em arquivo.
    try:
        doc_text = report_text(summary or {})
    except Exception:
        doc_text = full
    fname = f"relatorio-{label}-{date.replace('/', '-') or 'sincronia'}.txt"
    return [("msg", header_text + "\n\n📎 Relatório completo em anexo (lista muito grande para mensagem)."),
            ("doc", f"Relatório completo — sincronia de {label} {date}", fname, doc_text)]


def _deliver(db, data_dir, summary):
    """Envio em si (síncrono). Devolve True se enviou. Nunca levanta
    exceção: falha vira log no painel (sem o token)."""
    kind = (summary or {}).get("kind") or ""
    cfg = load_config(db, data_dir)
    if not cfg["token"] or not cfg["chat_id"]:
        return False
    if not cfg["enabled"].get(kind):
        return False
    try:
        actions = build_messages(kind, summary)
        for action in actions:
            if action[0] == "msg":
                send_message(cfg["token"], cfg["chat_id"], action[1])
            else:
                _, caption, fname, content = action
                send_document(cfg["token"], cfg["chat_id"], fname, content, caption)
    except Exception as exc:
        db.log(f"Telegram: falha ao enviar o resultado da sincronia ({kind}): {exc}",
               level="warning", job_id=(summary or {}).get("job_id"))
        return False
    db.log(f"Telegram: resultado da sincronia ({kind}) enviado.",
           job_id=(summary or {}).get("job_id"))
    return True


def notify_sync_finished(db, data_dir, summary, background=False):
    """Avisa o Telegram ao fim do job. Se `background`, envia numa
    thread separada (para não atrasar a resposta HTTP). Nunca quebra
    a sincronia: qualquer erro é engolido aqui."""
    if background:
        threading.Thread(target=_deliver, args=(db, data_dir, summary),
                         daemon=True).start()
        return True
    try:
        return _deliver(db, data_dir, summary)
    except Exception:
        return False
