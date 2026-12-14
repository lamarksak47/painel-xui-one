"""Categoria automática Top 10 (parte da sincronia Filmes/Séries).

Na tela de sincronia de Filmes o cliente liga o "Top 10 Filmes" e
na de Séries o "Top 10 Séries" — independentes, um não mexe no
outro. Com a função ligada naquele tipo, o painel mantém no XUI
uma categoria especial com os 10 títulos mais populares do
momento que JÁ EXISTEM no catálogo do cliente:

- Fonte de popularidade: o ranking "em alta na semana" do TMDB
  (/trending/movie/week e /trending/tv/week), consultado com a
  chave que já está configurada no próprio XUI do cliente, lida
  na hora e nunca gravada (mesma regra da sincronia e da
  Correção TMDB). É o dado de popularidade que o sistema já usa;
  não há outra fonte de audiência de filmes/séries no XUI.
- Casamento só pelo TMDB id gravado no item: item sem TMDB id
  não entra por chute de nome, e título do ranking que não está
  no catálogo não é criado — nada é duplicado. A categoria só
  referencia os mesmos filmes/séries: no XUI, category_id é um
  array JSON ("[437]"), então o Top 10 entra como segunda
  categoria do item ("[437, 900]"), sem tirar a categoria
  original. Série referencia categoria do mesmo jeito, na linha
  de streams_series (o episódio continua com o id puro da
  categoria dele, como já é hoje).
- Conteúdo adulto fica fora: título marcado adulto pelo TMDB e
  item cuja categoria é adulta no XUI nunca entram.
- A ordem dentro da categoria segue o ranking: quando a tabela
  do XUI tem a coluna de ordem (confirmada em leitura, nunca
  inventada), o item recebe a posição 1..10 e o valor anterior
  fica guardado para restaurar quando ele sai do Top 10. Sem a
  coluna, a categoria existe igual e a ordem é a padrão do XUI
  (a tela avisa).
- Atualiza ao fim de cada sincronia daquele tipo (manual e
  automática, inclusive quando a trava de quantidade bloqueia;
  a fase de correção da sincronia preserva a referência do
  Top 10 nos itens, e a remontagem traz o ranking do momento)
  e pelo botão "Atualizar agora" do bloco, sempre em segundo
  plano: montar o Top 10 nunca trava nem quebra a sincronia.
  Falha (sem chave TMDB, TMDB fora do ar, nenhum título do
  ranking no catálogo)
  mantém a categoria como estava e registra o motivo.
- Desligar esvazia a categoria (tira a referência dos itens,
  restaurando a ordem anterior) e mantém a categoria vazia no
  XUI; nenhum filme/série é apagado e a categoria original de
  cada um não muda. A categoria é gerenciada pelo painel: item
  colocado nela à mão sai na próxima atualização.

Isolamento absoluto: a configuração (liga/desliga, id da
categoria, último ranking) é do painel, guardada nas settings
daquele painel; a escrita vai só para o XUI conectado nele.
"""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .normalize import normalize
from .tmdb import TmdbError, tmdb_trending

SETTING_KEY = "top10_config"
KINDS = ("movie", "series")
LIMIT = 10
# Páginas do ranking consultadas até achar 10 que existam no
# catálogo (20 por página): catálogo grande acha na primeira;
# catálogo pequeno não fica consultando o TMDB sem fim.
MAX_TRENDING_PAGES = 5
CATEGORY_NAMES = {"movie": "Top 10 Filmes", "series": "Top 10 Séries"}
LABELS = {"movie": "Filmes", "series": "Séries"}
# Variantes que não são a melhor versão para destacar quando o
# mesmo TMDB id existe mais de uma vez no catálogo (Full HD, 4K e
# cinema do mesmo filme): a versão comum ganha.
_VARIANT_RE = re.compile(r"\b(4k|uhd|cam|cinema|hdcam|ts)\b")


class Top10Error(Exception):
    """Motivo claro de o Top 10 não ter sido montado/atualizado
    (a categoria fica como estava)."""


def parse_category_ids(value):
    """category_id do XUI vem como '[437]', '[437, 900]', '437' ou
    vazio: devolve os ids na ordem, sem repetir."""
    out = []
    for n in re.findall(r"\d+", str(value or "")):
        i = int(n)
        if i not in out:
            out.append(i)
    return out


def format_category_ids(ids):
    """Formato que o XUI lê em category_id: array JSON em texto."""
    return json.dumps([int(i) for i in ids])


def _clean_last_items(raw):
    out = []
    for it in raw or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        try:
            prev = it.get("prev_order")
            prev = int(prev) if prev is not None else None
        except (TypeError, ValueError):
            prev = None
        out.append({
            "position": int(it.get("position") or len(out) + 1),
            "id": int(it["id"]),
            "name": str(it.get("name") or ""),
            "tmdb_id": str(it.get("tmdb_id") or ""),
            "prev_order": prev,
        })
        if len(out) >= LIMIT:
            break
    return out


def clean_kind_config(raw):
    """Configuração de UM tipo validada, com padrões seguros."""
    cfg = raw if isinstance(raw, dict) else {}
    try:
        category_id = int(cfg["category_id"]) \
            if cfg.get("category_id") else None
    except (TypeError, ValueError):
        category_id = None
    order_supported = cfg.get("order_supported")
    return {
        "enabled": bool(cfg.get("enabled")),
        "category_id": category_id,
        "last_run": str(cfg.get("last_run") or ""),
        "last_items": _clean_last_items(cfg.get("last_items")),
        "last_error": str(cfg.get("last_error") or ""),
        "order_supported": (bool(order_supported)
                            if order_supported is not None else None),
    }


def clean_config(raw):
    cfg = raw if isinstance(raw, dict) else {}
    return {kind: clean_kind_config(cfg.get(kind)) for kind in KINDS}


def load_config(db):
    raw = db.get_setting(SETTING_KEY)
    try:
        cfg = json.loads(raw) if raw else {}
    except Exception:
        cfg = {}
    return clean_config(cfg)


def save_config(db, cfg):
    cfg = clean_config(cfg)
    db.set_setting(SETTING_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg


def public_config(cfg, kind):
    """O que a tela daquele tipo mostra (só o tipo dela)."""
    one = clean_config(cfg)[kind]
    return {**one, "kind": kind,
            "category_name": CATEGORY_NAMES[kind],
            "last_items": [{k: it[k] for k in
                            ("position", "id", "name", "tmdb_id")}
                           for it in one["last_items"]]}


def plan_updates(items, category_id, ranked_ids, prev_orders=None):
    """Plano de escrita da categoria, sem tocar no banco.

    items: [{id, category_ids, order}] de todo o tipo no XUI
    (order=None quando a tabela não tem coluna de ordem).
    ranked_ids: ids desejados na categoria, na ordem do ranking
    (vazio = esvaziar, ao desligar). prev_orders: {id: ordem
    anterior} para restaurar quem sai.

    Devolve {updates, added, removed, kept}: updates só com quem
    muda (category_ids novos + order novo ou None para não mexer
    na ordem). A categoria original do item fica sempre primeiro;
    o Top 10 entra por último — quem lê só a primeira categoria
    (contagens, capas) continua vendo a categoria de sempre."""
    prev_orders = prev_orders or {}
    position = {int(i): n + 1 for n, i in enumerate(ranked_ids or [])}
    updates, added, removed, kept = [], 0, 0, 0
    for item in items or []:
        item_id = int(item["id"])
        cats = [int(c) for c in (item.get("category_ids") or [])]
        has = category_id in cats
        want = item_id in position
        new_cats = [c for c in cats if c != category_id]
        if want:
            new_cats.append(category_id)
        new_order = None
        current_order = item.get("order")
        if current_order is not None:
            if want:
                new_order = position[item_id]
            elif has and prev_orders.get(item_id) is not None:
                new_order = int(prev_orders[item_id])
            if new_order is not None \
                    and int(current_order) == new_order:
                new_order = None
        if has and want:
            kept += 1
        elif want:
            added += 1
        elif has:
            removed += 1
        if new_cats != cats or new_order is not None:
            updates.append({"id": item_id,
                            "category_ids": new_cats,
                            "order": new_order})
    return {"updates": updates, "added": added,
            "removed": removed, "kept": kept}


def _best_candidate(candidates):
    """Mesmo TMDB id em mais de uma linha (variantes Full HD/4K/
    cinema ou duplicados antigos): destaca uma só, a versão comum
    de menor id. As outras linhas não entram nem são tocadas."""
    def score(item):
        variant = 1 if _VARIANT_RE.search(
            normalize(item.get("name") or "")) else 0
        return (variant, int(item["id"]))
    return min(candidates, key=score)


def rank_existing(catalog, trending):
    """Cruza o ranking do TMDB com o catálogo do cliente: só
    entra quem já existe, pelo TMDB id, fora de categoria adulta,
    na ordem do ranking, sem repetir item. Devolve os itens do
    catálogo escolhidos (no máximo LIMIT)."""
    by_tmdb = {}
    for item in catalog or []:
        tmdb_id = str(item.get("tmdb_id") or "").strip()
        if not tmdb_id or tmdb_id == "0" or item.get("adult"):
            continue
        by_tmdb.setdefault(tmdb_id, []).append(item)
    out, seen = [], set()
    for entry in trending or []:
        if entry.get("adult"):
            continue
        candidates = by_tmdb.get(str(entry.get("tmdb_id") or ""))
        if not candidates:
            continue
        chosen = _best_candidate(candidates)
        if int(chosen["id"]) in seen:
            continue
        seen.add(int(chosen["id"]))
        out.append(chosen)
        if len(out) >= LIMIT:
            break
    return out


def _now_label():
    return datetime.now(ZoneInfo("America/Sao_Paulo")).strftime(
        "%d/%m/%Y %H:%M")


def _prev_orders(one):
    return {it["id"]: it["prev_order"] for it in one["last_items"]
            if it.get("prev_order") is not None}


def refresh(db, target, kind, trending_fn=None):
    """Monta/atualiza a categoria Top 10 daquele tipo no XUI
    conectado. Devolve o resumo; levanta Top10Error com o motivo
    claro quando não dá (categoria fica como estava)."""
    if kind not in KINDS:
        raise Top10Error("Tipo inválido (movie ou series).")
    label = LABELS[kind].lower()
    cfg = load_config(db)
    one = cfg[kind]
    if not one["enabled"]:
        return {"status": "skipped", "kind": kind,
                "detail": f"Top 10 de {label} desligado; nada foi "
                          "alterado."}
    try:
        api_key, language = target.get_tmdb_key()
    except Exception:
        api_key, language = "", "pt-BR"
    if not api_key:
        raise Top10Error(
            "Não encontrei a chave do TMDB configurada no seu XUI, "
            f"então o Top 10 de {label} não foi montado. Configure "
            "a chave do TMDB no XUI (é a mesma que a sincronia usa "
            "para capa e sinopse) e clique em Atualizar agora. A "
            "categoria ficou como estava.")
    catalog = target.top10_catalog(kind)
    fetch = trending_fn or (
        lambda page: tmdb_trending(api_key, kind, page=page,
                                   language=language))
    trending, ranked = [], []
    try:
        for page in range(1, MAX_TRENDING_PAGES + 1):
            batch = fetch(page)
            if not batch:
                break
            known = {t["tmdb_id"] for t in trending}
            trending.extend(t for t in batch
                            if t["tmdb_id"] not in known)
            ranked = rank_existing(catalog, trending)
            if len(ranked) >= LIMIT:
                break
    except TmdbError as exc:
        raise Top10Error(
            f"O TMDB não respondeu agora ({exc}), então o Top 10 "
            f"de {label} não foi atualizado. A categoria ficou "
            "como estava; tente de novo em alguns minutos.") from exc
    if not ranked:
        raise Top10Error(
            f"Nenhum dos {label} em alta no TMDB existe no seu "
            "catálogo com o TMDB identificado, então o Top 10 não "
            "foi montado e a categoria ficou como estava. Rode a "
            "Correção TMDB para identificar o catálogo e tente de "
            "novo.")
    prev_orders = _prev_orders(one)
    result = target.top10_apply(
        kind, CATEGORY_NAMES[kind], one["category_id"],
        [int(it["id"]) for it in ranked], prev_orders=prev_orders,
        create=True)
    current_orders = result.get("current_orders") or {}
    last_items = []
    for n, item in enumerate(ranked, 1):
        item_id = int(item["id"])
        # Ordem anterior de verdade: a guardada quando o item
        # entrou; se ele já estava no Top 10, a atual é a posição
        # que nós mesmos gravamos, não a original.
        prev = prev_orders.get(item_id, current_orders.get(item_id))
        last_items.append({
            "position": n, "id": item_id,
            "name": item.get("name") or "",
            "tmdb_id": str(item.get("tmdb_id") or ""),
            "prev_order": prev})
    cfg[kind] = {**one, "category_id": result.get("category_id"),
                 "last_run": _now_label(), "last_items": last_items,
                 "last_error": "",
                 "order_supported": result.get("order_supported")}
    save_config(db, cfg)
    detail = (
        f"Top 10 de {label} atualizado: {len(ranked)} "
        f"{'título' if len(ranked) == 1 else 'títulos'} na "
        f"categoria \"{result.get('category_name') or CATEGORY_NAMES[kind]}\""
        f" ({result.get('added', 0)} entraram, "
        f"{result.get('removed', 0)} saíram). Só entram "
        f"{label} que já existem no seu catálogo, na ordem do "
        "ranking de popularidade do TMDB.")
    if len(ranked) < LIMIT:
        detail += (f" Foram {len(ranked)} porque só esses do "
                   "ranking existem no seu catálogo com o TMDB "
                   "identificado.")
    return {"status": "done", "kind": kind, "mode": "refresh",
            "category_id": result.get("category_id"),
            "category_name": result.get("category_name")
            or CATEGORY_NAMES[kind],
            "added": result.get("added", 0),
            "removed": result.get("removed", 0),
            "kept": result.get("kept", 0),
            "order_supported": result.get("order_supported"),
            "items": [{k: it[k] for k in
                       ("position", "id", "name", "tmdb_id")}
                      for it in last_items],
            "detail": detail}


def clear(db, target, kind):
    """Desligar: esvazia a categoria (tira a referência dos itens
    e restaura a ordem anterior), mantém a categoria vazia no XUI
    e não apaga filme/série nenhum."""
    if kind not in KINDS:
        raise Top10Error("Tipo inválido (movie ou series).")
    label = LABELS[kind].lower()
    cfg = load_config(db)
    one = cfg[kind]
    result = target.top10_apply(
        kind, CATEGORY_NAMES[kind], one["category_id"], [],
        prev_orders=_prev_orders(one), create=False)
    cfg[kind] = {**one,
                 "category_id": result.get("category_id"),
                 "last_run": _now_label(), "last_items": [],
                 "last_error": "",
                 "order_supported": result.get("order_supported")}
    save_config(db, cfg)
    removed = result.get("removed", 0)
    detail = (
        f"Top 10 de {label} desligado: a categoria "
        f"\"{result.get('category_name') or CATEGORY_NAMES[kind]}\" "
        f"foi esvaziada ({removed} "
        f"{'título saiu' if removed == 1 else 'títulos saíram'}). "
        "Nenhum título foi apagado e a categoria original de cada "
        "um continua a mesma.")
    return {"status": "done", "kind": kind, "mode": "clear",
            "category_id": result.get("category_id"),
            "category_name": result.get("category_name")
            or CATEGORY_NAMES[kind],
            "added": 0, "removed": removed, "kept": 0,
            "order_supported": result.get("order_supported"),
            "items": [], "detail": detail}


def record_error(db, kind, message):
    """Guarda o motivo da última falha para a tela mostrar."""
    try:
        cfg = load_config(db)
        cfg[kind] = {**cfg[kind], "last_error": str(message or "")}
        save_config(db, cfg)
    except Exception:
        pass
