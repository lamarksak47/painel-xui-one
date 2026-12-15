"""Alvo da sincronia e das ferramentas.
Dois alvos com a mesma interface:
- LocalTarget: banco de teste local (SQLite, tabela staging_streams),
  usado no laboratório até o XUI One ser configurado. É nele que a
  sincronia pode ser testada de ponta a ponta sem tocar em produção.
- XuiTarget: banco xui real (MySQL), escrita só em `streams` e só em
  ação confirmada.
Regra central (Alan): só sincroniza se houver diferença de quantidade
entre a lista M3U e o alvo, no tipo/buquê escolhido."""
import json

from .normalize import normalize, normalize_category, normalize_channel, normalize_epg_name

TYPE_MAP = {"channel": 1, "movie": 2, "series": 5}

# Convenção de cat_order já usada no banco XUI (visto no banco real):
# canais começam em 1 de 1 em 1; filmes e séries, em 10 de 10 em 10.
CAT_ORDER_STEP = {"live": (1, 1), "movie": (10, 10), "series": (10, 10)}
XUI_KIND = {"channel": "live", "movie": "movie", "series": "series"}


class LocalTarget:
    kind = "local"

    def __init__(self, db):
        self.db = db

    # -- leitura --
    def counts(self):
        with self.db.conn:
            rows = self.db.conn.execute(
                "SELECT type, COUNT(*) n FROM staging_streams GROUP BY type").fetchall()
        out = {"channel": 0, "movie": 0, "series": 0, "episodes": 0}
        for r in rows:
            if r["type"] == 1:
                out["channel"] = r["n"]
            elif r["type"] == 2:
                out["movie"] = r["n"]
            elif r["type"] == 5:
                out["episodes"] = r["n"]
        out["series"] = len({r["series"] for r in
                             self.db.conn.execute(
                                 "SELECT DISTINCT series FROM staging_streams WHERE type=5 AND series<>''").fetchall()})
        return out

    def categories(self):
        rows = self.db.conn.execute(
            "SELECT id, name, kind FROM staging_categories ORDER BY name").fetchall()
        return [{"id": r["id"], "name": r["name"], "kind": r["kind"],
                 "is_adult": False, "cat_order": r["id"]} for r in rows]

    def list_items(self, kind=None, category=None, limit=500):
        q = "SELECT * FROM staging_streams WHERE 1=1"
        args = []
        if kind:
            q += " AND type=?"; args.append(TYPE_MAP[kind])
        if category:
            q += " AND category=?"; args.append(category)
        q += " ORDER BY name LIMIT ?"; args.append(limit)
        rows = self.db.conn.execute(q, args).fetchall()
        return [self._row(r) for r in rows]

    def monitor_scope(self):
        return None

    def audience_now(self):
        return None

    @staticmethod
    def _row(r):
        return {"id": r["id"], "type": r["type"], "category": r["category"],
                "name": r["name"], "icon": r["icon"],
                "source": json.loads(r["source_json"] or "[]"),
                "epg_id": r["epg_id"], "series": r["series"],
                "season": r["season"], "episode": r["episode"]}

    def find_by_name(self, kind, name):
        norm = normalize_channel(name) if kind == "channel" else normalize(name)
        for item in self.list_items(kind, limit=100000):
            cand = normalize_channel(item["name"]) if kind == "channel" else normalize(item["name"])
            if cand == norm:
                return item
        return None

    def name_index(self, kind):
        """Mapa nome normalizado -> item, carregado uma só vez.
        A sincronia usa ele em vez de buscar item por item."""
        out = {}
        for item in self.list_items(kind, limit=100000):
            key = normalize_channel(item["name"]) if kind == "channel" else normalize(item["name"])
            out.setdefault(key, item)
        return out

    # -- escrita --
    def ensure_category(self, name, kind, is_adult=False,
                        typed=False, cat_order=None):
        # typed=True (categorização automática): só reaproveita
        # categoria do MESMO tipo; cat_order só vale no XUI.
        existing = self.categories()
        for c in existing:
            if normalize_category(c["name"]) == normalize_category(name) \
                    and (not typed or c["kind"] == kind):
                return c["name"]  # reaproveita, nunca duplica
        with self.db.conn:
            self.db.conn.execute(
                "INSERT OR IGNORE INTO staging_categories(name,kind) VALUES(?,?)",
                (name, kind))
        return name

    def insert(self, item):
        with self.db.conn:
            cur = self.db.conn.execute(
                "INSERT INTO staging_streams(type,category,name,icon,source_json,epg_id,series,season,episode)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (TYPE_MAP[item.kind], item.group or "", item.name, item.tvg_logo,
                 json.dumps([item.url] if item.url else []), item.tvg_id,
                 item.series, item.season, item.episode))
            return cur.lastrowid

    def update_source(self, item_id, links):
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE staging_streams SET source_json=? WHERE id=?",
                (json.dumps(links), item_id))

    def insert_many(self, items):
        """Insere vários itens de uma série em lote (alvo local).
        Devolve os ids inseridos, como o alvo XUI."""
        return [self.insert(item) for item in items]

    def update_many(self, pairs):
        """Atualiza o link de vários itens em lote (alvo local).
        pairs: lista de (item_id, [links])."""
        n = 0
        for item_id, links in pairs:
            self.update_source(item_id, links)
            n += 1
        return n

    def series_index(self):
        """Mapa série normalizada -> {chave do episódio: (id, [links])}."""
        from .normalize import SERIES_EP_RE
        from .m3u import series_name_from_title
        out = {}
        for item in self.list_items("series", limit=1000000):
            sname = item.get("series") or series_name_from_title(item.get("name") or "")
            skey = normalize(sname)
            season, episode = item.get("season") or 0, item.get("episode") or 0
            if season and episode:
                ekey = (season, episode)
            else:
                ep = SERIES_EP_RE.search(item.get("name") or "")
                ekey = (int(ep.group(1)), int(ep.group(2))) if ep else ("nome", normalize(item.get("name")))
            out.setdefault(skey, {})[ekey] = {"id": item["id"], "source": item.get("source") or []}
        return out

    def update_icon(self, item_id, icon):
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE staging_streams SET icon=? WHERE id=?", (icon, item_id))

    def update_name(self, item_id, name):
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE staging_streams SET name=? WHERE id=?", (name, item_id))

    def update_epg(self, item_id, epg_id):
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE staging_streams SET epg_id=? WHERE id=?", (epg_id, item_id))

    # -- EPG no alvo local: não há tabelas epg no SQLite de teste --
    def epg_sources(self):
        return []

    def resolve_epg_source(self, value):
        return int(value) if str(value or "").strip().isdigit() else None

    def epg_check(self):
        return {"sources": [], "guides_total": 0, "guides_with_data": 0,
                "total": 0, "with_epg": 0, "without_epg": 0,
                "with_guide": 0, "without_guide": 0, "missing": []}

    def epg_apply(self, ids=None, dry_run=False):
        return {"applied": 0, "applied_ids": [], "without_guide": 0,
                "total_without": 0, "dry_run": bool(dry_run)}

    # -- compatibilidade com a fase de correção (alvo local: sem efeito) --
    def get_tmdb_key(self):
        return "", "pt-BR"

    def stream_details(self, kind):
        out = {}
        for item in self.list_items(kind, limit=100000):
            key = normalize_channel(item["name"]) if kind == "channel" else normalize(item["name"])
            out.setdefault(key, []).append({"id": item["id"], "category_id": "", "direct_source": 0,
                                            "target_container": None, "tmdb_id": None,
                                            "icon": item.get("icon") or "", "movie_properties": "",
                                            "rating": 0})
        return out

    def series_details(self):
        return {}

    def fix_streams(self, rows):
        return 0

    def ensure_series_row(self, title, cat_id, meta, existing=None):
        return None

    def update_series_row(self, series_id, fields):
        return 0

    # -- Correção TMDB no alvo local: sem tabelas do XUI, sem efeito --
    def tmdb_movies(self):
        return []

    def tmdb_series(self):
        return []

    def tmdb_episodes(self):
        return []

    def catalog_items(self):
        """Catálogo para a Faxina (alvo local de teste): filmes e
        séries agrupadas, sem metadados TMDB."""
        out = []
        for it in self.list_items("movie", limit=1000000):
            out.append({"kind": "movie", "id": it["id"],
                        "name": it["name"], "category": it["category"],
                        "cover": it["icon"] or "", "plot": "",
                        "rating": 0, "year": 0, "tmdb_id": None,
                        "episode_ids": [], "episodes": 0})
        series = {}
        for it in self.list_items("series", limit=1000000):
            name = it.get("series") or it["name"]
            row = series.setdefault(name, {
                "kind": "series", "id": it["id"], "name": name,
                "category": it["category"], "cover": it["icon"] or "",
                "plot": "", "rating": 0, "year": 0, "tmdb_id": None,
                "episode_ids": [], "episodes": 0})
            row["episode_ids"].append(it["id"])
            row["episodes"] += 1
        out.extend(series.values())
        return out

    def update_streams_fields(self, rows):
        return 0

    def update_series_fields(self, rows):
        return 0

    # -- logo nas capas (alvo local de teste) --
    def cover_items(self, kind):
        """Filmes (um por linha) ou séries agrupadas com a capa atual,
        para o Refazer capas. Série local não tem linha própria: o id
        é o do primeiro episódio e episode_ids traz todos."""
        if kind == "movie":
            return [{"id": it["id"], "name": it["name"],
                     "cover": it["icon"] or "", "episode_ids": []}
                    for it in self.list_items("movie", limit=1000000)]
        series = {}
        for it in self.list_items("series", limit=1000000):
            name = it.get("series") or it["name"]
            row = series.setdefault(name, {
                "id": it["id"], "name": name,
                "cover": it["icon"] or "", "episode_ids": []})
            if not row["cover"] and it["icon"]:
                row["cover"] = it["icon"]
            row["episode_ids"].append(it["id"])
        return list(series.values())

    def movie_properties_for(self, ids):
        return {}

    def update_stream_covers(self, rows):
        n = 0
        for r in rows or []:
            self.update_icon(int(r["id"]), r["icon"])
            n += 1
        return n

    def update_series_covers(self, rows):
        return 0

    def bouquet_get(self, name):
        return None

    def bouquet_add(self, name, col, ids, as_str=False):
        return 0

    def bouquet_remove(self, name, col, ids, as_str=False):
        return 0

    # -- Top 10 automático (alvo local de teste) --
    def top10_catalog(self, kind):
        """Catálogo local sem TMDB id (o alvo de teste não guarda):
        a montagem do Top 10 pede o XUI conectado antes de chegar
        aqui. Séries agrupadas pelo nome, como nas capas."""
        if kind == "movie":
            return [{"id": it["id"], "name": it["name"],
                     "tmdb_id": None, "adult": False,
                     "category_ids": []}
                    for it in self.list_items("movie", limit=1000000)]
        series = {}
        for it in self.list_items("series", limit=1000000):
            name = it.get("series") or it["name"]
            series.setdefault(name, {"id": it["id"], "name": name,
                                     "tmdb_id": None, "adult": False})
        return list(series.values())

    def top10_apply(self, kind, category_name, known_category_id,
                    ranked_ids, prev_orders=None, create=True):
        """Alvo local: a categoria nasce em staging_categories e os
        membros (na ordem do ranking) ficam numa setting do painel
        — o staging não tem category_id múltiplo como o XUI."""
        rows = self.db.conn.execute(
            "SELECT id, name FROM staging_categories WHERE kind=?",
            (kind,)).fetchall()
        found = None
        for r in rows:
            if known_category_id and r["id"] == known_category_id:
                found = r
                break
            if normalize_category(r["name"]) == \
                    normalize_category(category_name):
                found = r
        if found is None and not create:
            return {"category_id": None,
                    "category_name": category_name, "added": 0,
                    "removed": 0, "kept": 0,
                    "order_supported": False, "current_orders": {}}
        if found is None:
            with self.db.conn:
                cur = self.db.conn.execute(
                    "INSERT INTO staging_categories(name,kind) "
                    "VALUES(?,?)", (category_name, kind))
                category_id = cur.lastrowid
            actual_name = category_name
        else:
            category_id, actual_name = found["id"], found["name"]
        key = f"top10_local_members_{kind}"
        try:
            before = json.loads(self.db.get_setting(key) or "[]")
        except Exception:
            before = []
        ranked = [int(i) for i in (ranked_ids or [])]
        try:
            self.db.set_setting(key, json.dumps(ranked))
        except Exception:
            pass
        return {"category_id": category_id,
                "category_name": actual_name,
                "added": len([i for i in ranked if i not in before]),
                "removed": len([i for i in before if i not in ranked]),
                "kept": len([i for i in ranked if i in before]),
                "order_supported": False, "current_orders": {}}

    # -- Sincronia avançada (alvo local de teste) --
    def advanced_catalog(self, kind):
        """Catálogo local para a avançada: sem TMDB/ano/adulto no
        staging, o casamento é pelo nome — mesmo formato do XUI."""
        if kind == "movie":
            return [{"id": it["id"], "name": it["name"],
                     "tmdb_id": None, "year": 0,
                     "category": it["category"], "adult": False,
                     "source": it.get("source") or []}
                    for it in self.list_items("movie", limit=1000000)]
        from .m3u import series_name_from_title
        from .normalize import SERIES_EP_RE
        series = {}
        for it in self.list_items("series", limit=1000000):
            name = it.get("series") or series_name_from_title(
                it["name"]) or it["name"]
            row = series.setdefault(name, {
                "id": it["id"], "name": name, "tmdb_id": None,
                "year": 0, "category": it["category"],
                "adult": False, "episodes": {}})
            season, episode = it.get("season") or 0, \
                it.get("episode") or 0
            if not season and not episode:
                m = SERIES_EP_RE.search(it["name"] or "")
                if m:
                    season, episode = int(m.group(1)), int(m.group(2))
            row["episodes"][(season, episode)] = {
                "id": it["id"], "name": it["name"],
                "source": it.get("source") or []}
        return list(series.values())

    def delete_advanced(self, kind, stream_ids, series_ids):
        ids = sorted({int(i) for i in (stream_ids or [])})
        if ids:
            with self.db.conn:
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    ph = ",".join(["?"] * len(chunk))
                    self.db.conn.execute(
                        f"DELETE FROM staging_streams "
                        f"WHERE id IN ({ph})", chunk)
        return len(ids)

    # -- sincronia do zero + organizar categorias (alvo local: teste) --
    def wipe_kind(self, kind, categories_in_order):
        """Alvo local: apaga os streams do tipo e recria as categorias
        na ordem da lista."""
        if kind not in ("movie", "series"):
            raise ValueError("wipe_kind só vale para movie ou series")
        with self.db.conn:
            cur = self.db.conn.execute(
                "DELETE FROM staging_streams WHERE type=?", (TYPE_MAP[kind],))
            streams = cur.rowcount
            cur = self.db.conn.execute(
                "DELETE FROM staging_categories WHERE kind=?", (kind,))
            cats_del = cur.rowcount
            for name, _adult in categories_in_order:
                self.db.conn.execute(
                    "INSERT OR IGNORE INTO staging_categories(name,kind) VALUES(?,?)",
                    (name, kind))
        return {"streams": streams, "series_rows": 0, "episode_links": 0,
                "categories_deleted": cats_del,
                "categories_created": len(categories_in_order),
                "bouquets_cleaned": 0}

    def categories_with_counts(self, kind):
        """Categorias do tipo, na ordem de criação, com a quantidade
        de itens de cada uma."""
        rows = self.db.conn.execute(
            "SELECT id, name FROM staging_categories WHERE kind=? ORDER BY id",
            (kind,)).fetchall()
        out = []
        for r in rows:
            n = self.db.conn.execute(
                "SELECT COUNT(*) n FROM staging_streams WHERE type=? AND category=?",
                (TYPE_MAP[kind], r["name"])).fetchone()["n"]
            out.append({"id": r["id"], "name": r["name"], "kind": kind,
                        "cat_order": r["id"], "is_adult": False, "items": n})
        return out

    def set_category_order(self, kind, ids):
        """Alvo local: sem coluna de ordem no SQLite de teste, recria
        as categorias na ordem nova (os streams guardam o NOME da
        categoria, então os ids podem mudar sem quebrar nada).
        Categorias fora da lista vão para o fim, na ordem antiga."""
        rows = self.db.conn.execute(
            "SELECT id, name FROM staging_categories WHERE kind=? ORDER BY id",
            (kind,)).fetchall()
        by_id = {r["id"]: r["name"] for r in rows}
        wanted = [by_id[i] for i in (ids or []) if i in by_id]
        missing = [r["name"] for r in rows if r["name"] not in wanted]
        names = wanted + missing
        if not names:
            return {"updated": 0}
        with self.db.conn:
            self.db.conn.execute(
                "DELETE FROM staging_categories WHERE kind=?", (kind,))
            for name in names:
                self.db.conn.execute(
                    "INSERT INTO staging_categories(name,kind) VALUES(?,?)",
                    (name, kind))
        return {"updated": len(names)}

    def get(self, item_id):
        row = self.db.conn.execute(
            "SELECT * FROM staging_streams WHERE id=?", (item_id,)).fetchone()
        return self._row(row) if row else None


class XuiTarget:
    """Alvo MySQL (xui.streams). Escritas limitadas às colunas mapeadas."""
    kind = "xui"

    def __init__(self, cfg: dict, password: str):
        self.cfg = cfg
        self.password = password
        self._cached_conn = None
        self._cat_cache = None
        self._persistent = False

    def enable_persistent(self):
        """Reutiliza UMA conexão MySQL por instância (para a sincronia:
        abrir uma conexão nova a cada item deixava as inserções a 1-2/s)."""
        self._persistent = True

    def close(self):
        """Fecha a conexão em cache (fim da sincronia)."""
        if self._cached_conn is not None:
            try:
                self._cached_conn.close()
            except Exception:
                pass
            self._cached_conn = None
        self._cat_cache = None
        self._persistent = False

    def _release(self, conn):
        # Sem modo persistente, cada método abre e fecha a própria conexão
        # (comportamento antigo). Com ele, a conexão em cache fica aberta.
        if not self._persistent and conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _conn(self):
        from .xui import connect
        if self._persistent:
            if self._cached_conn is not None:
                # Reutiliza direto: um ping por chamada custaria 1 RTT e
                # anularia o ganho da conexão persistente. Só verifica se
                # ficou parada (aí o servidor pode ter fechado a sessão).
                import time as _time
                if _time.monotonic() - getattr(self, "_conn_last_use", 0) < 30:
                    self._conn_last_use = _time.monotonic()
                    return self._cached_conn
                try:
                    self._cached_conn.ping(reconnect=True)
                    self._conn_last_use = _time.monotonic()
                    return self._cached_conn
                except Exception:
                    self._cached_conn = None
            self._cached_conn = connect(self.cfg, self.password)
            try:
                self._cached_conn.autocommit(True)
            except Exception:
                pass
            import time as _time
            self._conn_last_use = _time.monotonic()
            return self._cached_conn
        return connect(self.cfg, self.password)

    def _commit(self, conn):
        # Com autocommit (conexão persistente) o commit explícito seria
        # só mais 1 RTT por item; sem ele, o commit continua necessário.
        try:
            if not conn.get_autocommit():
                conn.commit()
        except Exception:
            conn.commit()

    def counts(self):
        from .xui import connect
        conn = connect(self.cfg, self.password)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT type, COUNT(*) n FROM streams GROUP BY type")
                rows = cur.fetchall()
            out = {"channel": 0, "movie": 0, "series": 0, "episodes": 0}
            for r in rows:
                if r["type"] == 1:
                    out["channel"] = r["n"]
                elif r["type"] == 2:
                    out["movie"] = r["n"]
                elif r["type"] == 5:
                    out["episodes"] = r["n"]
            return out
        finally:
            conn.close()

    def categories(self):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, category_name, category_type, is_adult, cat_order FROM streams_categories ORDER BY category_name")
                return [{"id": r["id"], "name": r["category_name"], "kind": str(r["category_type"]),
                         "is_adult": bool(r["is_adult"]),
                         "cat_order": r.get("cat_order") or 0}
                        for r in cur.fetchall()]
        finally:
            self._release(conn)

    def list_items(self, kind=None, category=None, limit=500):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                # streams.category_id vem em dois formatos: id puro ('387',
                # episódios) e array JSON em texto ('[140]', canais e
                # filmes). O JOIN antigo (c.id=s.category_id) nunca casava
                # canais/filmes, então o nome da categoria vinha NULL e o
                # filtro por categoria devolvia 0 itens (ex.: Trocar capas).
                # O REPLACE tira os colchetes e o CAST normaliza os dois
                # formatos para o id numérico.
                q = ("SELECT s.id, s.type, c.category_name AS category, s.stream_display_name AS name,"
                     " s.stream_icon AS icon, s.stream_source AS source_json, s.epg_id AS epg_id"
                     " FROM streams s LEFT JOIN streams_categories c"
                     " ON c.id=CAST(REPLACE(REPLACE(s.category_id,'[',''),']','') AS UNSIGNED) WHERE 1=1")
                args = []
                if kind:
                    q += " AND s.type=%s"; args.append(TYPE_MAP[kind])
                if category:
                    # Resolve o id da categoria pelo nome (e pelo tipo,
                    # quando informado) e filtra pelos dois formatos.
                    cat_q = "SELECT id FROM streams_categories WHERE category_name=%s"
                    cat_args = [category]
                    if kind:
                        cat_q += " AND category_type=%s"
                        cat_args.append({"channel": "live", "movie": "movie",
                                         "series": "series"}[kind])
                    cur.execute(cat_q, cat_args)
                    row = cur.fetchone()
                    if not row:
                        return []
                    cat_id = row["id"]
                    # Item pode ter mais de uma categoria no array
                    # JSON ("[437, 900]" — ex.: categoria original +
                    # Top 10): casa o id em qualquer posição, com ou
                    # sem espaço depois da vírgula.
                    q += (" AND (s.category_id=%s OR s.category_id=%s"
                          " OR s.category_id LIKE %s"
                          " OR s.category_id LIKE %s"
                          " OR s.category_id LIKE %s"
                          " OR s.category_id LIKE %s"
                          " OR s.category_id LIKE %s)")
                    args.extend([
                        str(cat_id), f"[{cat_id}]",
                        f"[{cat_id},%", f"%, {cat_id}]",
                        f"%,{cat_id}]", f"%, {cat_id},%",
                        f"%,{cat_id},%"])
                q += " ORDER BY s.stream_display_name LIMIT %s"; args.append(limit)
                cur.execute(q, args)
                out = []
                for r in cur.fetchall():
                    try:
                        src = json.loads(r["source_json"] or "[]")
                        if isinstance(src, str):
                            src = [src]
                    except Exception:
                        src = [r["source_json"]] if r["source_json"] else []
                    out.append({"id": r["id"], "type": r["type"], "category": r["category"],
                                "name": r["name"], "icon": r["icon"], "source": src,
                                "epg_id": r["epg_id"], "series": "", "season": 0, "episode": 0})
                return out
        finally:
            self._release(conn)


    def monitor_scope(self):
        """Quem está assistido/online agora, somente leitura.

        Conferido no XUI real (2026-12-14): lines_live.stream_id
        liga direto ao canal que o cliente está assistindo (69
        canais, 99 conexões na leitura) e streams_servers.pid
        marca o canal rodando no servidor (433 canais; os
        não-on-demand ficam sempre rodando e os on-demand sobem
        no clique). Assistido sem pid = cliente clicou e o canal
        não startou. Só ids de canal saem daqui — nenhum dado do
        cliente final. Instalação sem uma das tabelas/colunas
        devolve só o sinal que existir."""
        conn = self._conn()
        try:
            watched, online, signals = set(), set(), []
            with conn.cursor() as cur:
                def columns(table):
                    try:
                        cur.execute(f"SHOW COLUMNS FROM {table}")
                        return {r["Field"] for r in cur.fetchall()}
                    except Exception:
                        return set()
                if "stream_id" in columns("lines_live"):
                    cur.execute(
                        "SELECT DISTINCT ll.stream_id AS id"
                        " FROM lines_live ll"
                        " JOIN streams s ON s.id = ll.stream_id"
                        " AND s.type = 1"
                        " WHERE ll.stream_id IS NOT NULL")
                    watched = {int(r["id"]) for r in cur.fetchall()}
                    signals.append("assistidos")
                ss_cols = columns("streams_servers")
                if {"stream_id", "pid"} <= ss_cols:
                    cur.execute(
                        "SELECT DISTINCT ss.stream_id AS id"
                        " FROM streams_servers ss"
                        " JOIN streams s ON s.id = ss.stream_id"
                        " AND s.type = 1"
                        " WHERE ss.pid IS NOT NULL AND ss.pid <> 0")
                    online = {int(r["id"]) for r in cur.fetchall()}
                    signals.append("online")
            return {"watched_ids": watched, "online_ids": online,
                    "signals": signals}
        finally:
            self._release(conn)

    def audience_now(self):
        """Espectadores por canal ao vivo AGORA, somente leitura.

        Mesma fonte conferida no XUI real para o monitor
        (2026-12-14): cada linha de lines_live é uma conexão e
        stream_id é o canal assistido. Aqui só sai a contagem
        agregada por canal (nome + categoria + quantos), nenhum
        dado do cliente final. Instalação sem lines_live/stream_id
        devolve None (sem fonte), nunca número inventado."""
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                try:
                    cur.execute("SHOW COLUMNS FROM lines_live")
                    cols = {r["Field"] for r in cur.fetchall()}
                except Exception:
                    return None
                if "stream_id" not in cols:
                    return None
                cur.execute(
                    "SELECT ll.stream_id AS id,"
                    " s.stream_display_name AS name,"
                    " c.category_name AS category,"
                    " COUNT(*) AS viewers"
                    " FROM lines_live ll"
                    " JOIN streams s ON s.id = ll.stream_id"
                    " AND s.type = 1"
                    " LEFT JOIN streams_categories c"
                    " ON c.id = CAST(REPLACE(REPLACE(s.category_id,"
                    "'[',''),']','') AS UNSIGNED)"
                    " WHERE ll.stream_id IS NOT NULL"
                    " GROUP BY ll.stream_id, s.stream_display_name,"
                    " c.category_name"
                    " ORDER BY viewers DESC")
                return [{"id": int(r["id"]), "name": r["name"] or "",
                         "category": r["category"] or "",
                         "viewers": int(r["viewers"])}
                        for r in cur.fetchall()]
        finally:
            self._release(conn)

    def find_by_name(self, kind, name):
        norm = normalize_channel(name) if kind == "channel" else normalize(name)
        for item in self.list_items(kind, limit=100000):
            cand = normalize_channel(item["name"]) if kind == "channel" else normalize(item["name"])
            if cand == norm:
                return item
        return None

    def name_index(self, kind):
        """Mapa nome normalizado -> item, carregado uma só vez."""
        out = {}
        for item in self.list_items(kind, limit=100000):
            key = normalize_channel(item["name"]) if kind == "channel" else normalize(item["name"])
            out.setdefault(key, item)
        return out

    def _category_id(self, conn, name, kind, is_adult=False,
                     typed=False, cat_order=None):
        """Devolve o id da categoria (cria se não existir).
        is_adult=True: cria já marcada como adulta (streams_categories.
        is_adult=1) e, se a categoria já existir sem a marca, marca ela.
        Nunca desmarca uma categoria que já era adulta.
        typed=True (categorização automática): só reaproveita
        categoria do MESMO tipo (nome igual em outro tipo não
        serve) e a nova nasce com o cat_order informado, para as
        categorias automáticas entrarem agrupadas e ordenadas sem
        mexer na ordem das que já existem."""
        key = normalize_category(name)
        xui_kind = {"channel": "live", "movie": "movie",
                    "series": "series"}.get(kind, "live")
        if self._cat_cache is None:
            self._cat_cache = {}
            with conn.cursor() as cur:
                cur.execute("SELECT id, category_name, category_type, is_adult, cat_order FROM streams_categories")
                for r in cur.fetchall():
                    entry = {"id": r["id"],
                             "is_adult": bool(r["is_adult"]),
                             "kind": str(r.get("category_type") or ""),
                             "cat_order": r.get("cat_order") or 0}
                    name_key = normalize_category(r["category_name"])
                    self._cat_cache[(entry["kind"], name_key)] = entry
                    # Chave antiga (só nome), para o fluxo manual
                    # continuar reaproveitando como sempre.
                    self._cat_cache.setdefault(name_key, entry)
        cache_key = (xui_kind, key) if typed else key
        if cache_key in self._cat_cache:
            entry = self._cat_cache[cache_key]
            if is_adult and not entry["is_adult"]:
                with conn.cursor() as cur:
                    cur.execute("UPDATE streams_categories SET is_adult=1 WHERE id=%s",
                                (entry["id"],))
                self._commit(conn)
                entry["is_adult"] = True
            return entry["id"]
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO streams_categories(category_type, category_name, parent_id, cat_order, is_adult)"
                " VALUES(%s,%s,0,%s,%s)",
                (xui_kind, name,
                 int(cat_order) if cat_order is not None else 0,
                 1 if is_adult else 0))
            self._commit(conn)
            entry = {"id": cur.lastrowid,
                     "is_adult": bool(is_adult), "kind": xui_kind,
                     "cat_order": int(cat_order or 0)}
            self._cat_cache[(xui_kind, key)] = entry
            self._cat_cache.setdefault(key, entry)
            return cur.lastrowid

    def ensure_category(self, name, kind, is_adult=False,
                        typed=False, cat_order=None):
        conn = self._conn()
        try:
            return self._category_id(conn, name, kind,
                                     is_adult=is_adult, typed=typed,
                                     cat_order=cat_order)
        finally:
            self._release(conn)

    def insert(self, item):
        conn = self._conn()
        try:
            cat_id = (item.category_id if getattr(item, "category_id", None)
                      else self._category_id(conn, item.group or "Sem categoria", item.kind))
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO streams(type, category_id, stream_display_name, stream_source,"
                    " stream_icon, epg_id, direct_source, target_container, tmdb_id, year,"
                    " rating, movie_properties) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    self._insert_row(item, cat_id))
            self._commit(conn)
            return cur.lastrowid
        finally:
            self._release(conn)

    @staticmethod
    def _cat_value(cat_id, kind):
        """Formato que o XUI One espera em streams.category_id.
        Causa do 'No Category': o painel gravava 437 e o XUI lê '[437]'
        (array JSON — um stream pode ter várias categorias). Filmes e
        canais usam '[id]'; episódios de série usam o id puro ('387'),
        como já estão os episódios originais no banco."""
        if kind in ("movie", "channel"):
            return f"[{cat_id}]"
        return str(cat_id)

    @staticmethod
    def _insert_row(item, cat_id):
        """Linha de INSERT de filme/série/canal. Filmes e séries sobem
        como Direct Source (direct_source=1) e container mp4 — sem isso
        o XUI não reproduz. Canais ao vivo mantêm o padrão original
        (direct_source=0, sem container)."""
        kind = item.kind
        direct = 1 if kind in ("movie", "series") else 0
        container = "mp4" if kind in ("movie", "series") else None
        try:
            tmdb = int(item.tmdb_id) if item.tmdb_id else None
        except Exception:
            tmdb = None
        try:
            year = int(item.year) if item.year else None
        except Exception:
            year = None
        try:
            rating = float(item.rating) if item.rating else 0.0
        except Exception:
            rating = 0.0
        return (TYPE_MAP[kind], XuiTarget._cat_value(cat_id, kind), item.name,
                json.dumps([item.url] if item.url else []),
                item.tvg_logo or item.cover or "", item.tvg_id or None,
                direct, container, tmdb, year, rating,
                item.movie_properties or None)

    def update_source(self, item_id, links):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE streams SET stream_source=%s WHERE id=%s",
                            (json.dumps(links), item_id))
            self._commit(conn)
        finally:
            self._release(conn)

    def insert_many(self, items):
        """Insere os episódios de uma série em lote: UM único INSERT com
        vários VALUES + 1 commit. Antes era executemany — e o executemany
        do PyMySQL executa 1 INSERT por linha, ou seja, 1 ida e volta à
        rede por episódio (~6 s parado numa série com ~45 episódios para
        atualizar). Devolve a lista dos ids inseridos (o INSERT de várias
        linhas aloca ids consecutivos a partir de lastrowid).
        Em lotes de 500 linhas para não estourar o pacote máximo."""
        items = list(items)
        if not items:
            return []
        conn = self._conn()
        try:
            all_ids = []
            cols = ("type, category_id, stream_display_name, stream_source,"
                    " stream_icon, epg_id, direct_source, target_container, tmdb_id, year,"
                    " rating, movie_properties")
            for _i in range(0, len(items), 500):
                batch = items[_i:_i + 500]
                rows = []
                for item in batch:
                    cat_id = (item.category_id if getattr(item, "category_id", None)
                      else self._category_id(conn, item.group or "Sem categoria", item.kind))
                    rows.append(self._insert_row(item, cat_id))
                one = "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                sql = (f"INSERT INTO streams({cols}) VALUES "
                       + ",".join([one] * len(rows)))
                flat = [v for row in rows for v in row]
                with conn.cursor() as cur:
                    cur.execute(sql, flat)
                    first_id = cur.lastrowid
                self._commit(conn)
                if first_id:
                    all_ids.extend(range(first_id, first_id + len(rows)))
            return all_ids
        finally:
            self._release(conn)

    def series_episode_links(self, series_ids):
        """{(series_id, season, episode): stream_id} já vinculados em
        streams_episodes — usado para não duplicar vínculos no reparo."""
        ids = [int(i) for i in (series_ids or []) if i]
        if not ids:
            return {}
        conn = self._conn()
        try:
            out = {}
            for _i in range(0, len(ids), 1000):
                chunk = ids[_i:_i + 1000]
                ph = ",".join(["%s"] * len(chunk))
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT series_id, season_num, episode_num, stream_id"
                        f" FROM streams_episodes WHERE series_id IN ({ph})", chunk)
                    for r in cur.fetchall():
                        out[(r["series_id"], r["season_num"], r["episode_num"])] = r["stream_id"]
            return out
        finally:
            self._release(conn)

    def insert_episode_links(self, rows):
        """Cria vínculos episódio→série em streams_episodes (é dessa
        tabela que o XUI tira SEASONS e EPISODES da tela TV Series — o
        painel nunca a preencheu, por isso as séries sincronizadas
        mostravam 0 temporadas e 0 episódios). rows: (series_id, season,
        episode, stream_id). UM único INSERT por lote de 1000."""
        rows = [(int(sid), int(sea), int(ep), int(stid))
                for sid, sea, ep, stid in (rows or [])]
        if not rows:
            return 0
        conn = self._conn()
        try:
            n = 0
            for _i in range(0, len(rows), 1000):
                batch = rows[_i:_i + 1000]
                sql = ("INSERT INTO streams_episodes(season_num, episode_num, series_id, stream_id)"
                       " VALUES " + ",".join(["(%s,%s,%s,%s)"] * len(batch)))
                flat = [v for row in batch for v in (row[1], row[2], row[0], row[3])]
                with conn.cursor() as cur:
                    cur.execute(sql, flat)
                self._commit(conn)
                n += len(batch)
            return n
        finally:
            self._release(conn)

    def get_tmdb_key(self):
        """Chave TMDB já configurada no próprio XUI One (settings).
        Lida na hora, nunca guardada em arquivo ou código. Devolve
        (chave, idioma) — chave vazia quando não há nenhuma."""
        if getattr(self, "_tmdb_key", None) is not None:
            return self._tmdb_key
        self._tmdb_key = ("", "pt-BR")
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT tmdb_api_key, tmdb_language FROM settings LIMIT 1")
                r = cur.fetchone()
            if r:
                self._tmdb_key = (r.get("tmdb_api_key") or "", r.get("tmdb_language") or "pt-BR")
        except Exception:
            pass
        finally:
            self._release(conn)
        return self._tmdb_key

    def stream_details(self, kind):
        """{nome normalizado: [linhas]} de TODOS os streams do tipo —
        usado pela fase de correção para decidir o que precisa ser
        corrigido, sem buscar item por item. É uma LISTA por nome porque
        o banco pode ter o mesmo nome mais de uma vez (linhas duplicadas
        de sincronias antigas): a correção precisa alcançar todas, não
        só a primeira."""
        conn = self._conn()
        try:
            out = {}
            last_id = 0
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, stream_display_name, category_id, direct_source,"
                        " target_container, tmdb_id, stream_icon, movie_properties, rating,"
                        " stream_source"
                        " FROM streams WHERE type=%s AND id>%s ORDER BY id LIMIT 50000",
                        (TYPE_MAP[kind], last_id))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    key = normalize_channel(r["stream_display_name"]) if kind == "channel" else normalize(r["stream_display_name"])
                    try:
                        _src = json.loads(r.get("stream_source") or "[]")
                        if isinstance(_src, str):
                            _src = [_src]
                    except Exception:
                        _src = [r["stream_source"]] if r.get("stream_source") else []
                    out.setdefault(key, []).append({
                        "id": r["id"], "category_id": r["category_id"],
                        "direct_source": r["direct_source"],
                        "target_container": r["target_container"],
                        "tmdb_id": r["tmdb_id"], "icon": r["stream_icon"] or "",
                        "movie_properties": r["movie_properties"] or "",
                        "rating": r["rating"] or 0, "source": _src})
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def series_details(self):
        """{título normalizado: linha de streams_series} de todas as séries."""
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, title, category_id, cover, tmdb_id, plot, genre,"
                            " rating, release_date, director FROM streams_series")
                out = {}
                for r in cur.fetchall():
                    out.setdefault(normalize(r["title"]), {
                        "id": r["id"], "title": r["title"], "category_id": r["category_id"],
                        "cover": r["cover"] or "", "tmdb_id": r["tmdb_id"],
                        "plot": r["plot"] or "", "genre": r["genre"] or "",
                        "rating": r["rating"] or 0, "release_date": r["release_date"] or "",
                        "director": r["director"] or ""})
                return out
        finally:
            self._release(conn)

    def fix_streams(self, rows):
        """Corrige em lote streams que já existem (fase de correção).
        rows: dicts com id + as colunas a corrigir (category_id,
        direct_source, target_container, tmdb_id, stream_icon,
        movie_properties, rating). 1 executemany + 1 commit por lote."""
        rows = [r for r in rows if r.get("id")]
        if not rows:
            return 0
        conn = self._conn()
        try:
            n = 0
            for i in range(0, len(rows), 200):
                batch = rows[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        "UPDATE streams SET category_id=%s, direct_source=%s,"
                        " target_container=%s, tmdb_id=%s, stream_icon=%s,"
                        " movie_properties=%s, rating=%s WHERE id=%s",
                        [(r.get("category_id"), r.get("direct_source"),
                          r.get("target_container"), r.get("tmdb_id"),
                          r.get("stream_icon"), r.get("movie_properties"),
                          r.get("rating"), r["id"]) for r in batch])
                self._commit(conn)
                n += len(batch)
            return n
        finally:
            self._release(conn)

    def ensure_series_row(self, title, cat_id, meta, existing=None):
        """Garante a linha da série em streams_series (o XUI mostra a
        série a partir dela). Se já existe, devolve o id. Se não existe,
        cria com categoria '[id]', capa e metadados do provedor/TMDB."""
        if existing is None:
            existing = self.series_details()
        row = existing.get(normalize(title))
        if row:
            return row["id"]
        import time as _time
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO streams_series(title, category_id, cover, cover_big, genre,"
                    " plot, cast, rating, director, release_date, last_modified, tmdb_id,"
                    " episode_run_time, backdrop_path, youtube_trailer, plex_uuid, similar)"
                    " VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (title, f"[{cat_id}]", meta.get("cover") or "", meta.get("cover") or "",
                     meta.get("genre") or "", meta.get("plot") or "", meta.get("cast") or "",
                     meta.get("rating") or 0, meta.get("director") or "",
                     meta.get("release_date") or "", int(_time.time()),
                     int(meta["tmdb_id"]) if meta.get("tmdb_id") else None,
                     meta.get("runtime") or 0,
                     json.dumps([meta["backdrop"]]) if meta.get("backdrop") else None,
                     meta.get("trailer") or "", "", "{}"))
            self._commit(conn)
            return cur.lastrowid
        finally:
            self._release(conn)

    def update_series_row(self, series_id, fields):
        """Atualiza só os campos informados de uma linha de streams_series."""
        if not fields:
            return 0
        allowed = {"cover", "cover_big", "genre", "plot", "cast", "rating",
                   "director", "release_date", "tmdb_id", "episode_run_time",
                   "backdrop_path", "youtube_trailer", "category_id"}
        sets = []
        args = []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=%s")
                args.append(v)
        if not sets:
            return 0
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE streams_series SET {', '.join(sets)} WHERE id=%s",
                            args + [series_id])
            self._commit(conn)
            return cur.rowcount
        finally:
            self._release(conn)

    # -- logo nas capas: leitura em páginas + troca em lote --
    def cover_items(self, kind):
        """Filmes (streams type=2) ou séries (streams_series) com a
        capa atual, para o Refazer capas. Só id/nome/capa — nada de
        link de fonte. Leitura paginada por id."""
        conn = self._conn()
        try:
            out, last_id = [], 0
            if kind == "movie":
                sql = ("SELECT id, stream_display_name AS name,"
                       " stream_icon AS cover FROM streams"
                       " WHERE type=2 AND id>%s ORDER BY id LIMIT 50000")
            else:
                sql = ("SELECT id, title AS name, cover"
                       " FROM streams_series"
                       " WHERE id>%s ORDER BY id LIMIT 50000")
            while True:
                with conn.cursor() as cur:
                    cur.execute(sql, (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    out.append({"id": r["id"], "name": r["name"] or "",
                                "cover": r["cover"] or "",
                                "episode_ids": []})
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def movie_properties_for(self, ids):
        """{id: movie_properties} só dos filmes do lote (o Refazer
        capas troca cover_big/movie_image dentro do JSON sem
        carregar o JSON de dezenas de milhares de filmes de uma vez)."""
        ids = [int(i) for i in (ids or []) if i]
        if not ids:
            return {}
        conn = self._conn()
        try:
            out = {}
            for i in range(0, len(ids), 1000):
                chunk = ids[i:i + 1000]
                ph = ",".join(["%s"] * len(chunk))
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT id, movie_properties FROM streams"
                        f" WHERE id IN ({ph})", chunk)
                    for r in cur.fetchall():
                        out[r["id"]] = r["movie_properties"] or ""
            return out
        finally:
            self._release(conn)

    def update_stream_covers(self, rows):
        """Troca stream_icon (e movie_properties, quando informado)
        em lote: 1 executemany + 1 commit por lote de 200."""
        rows = [r for r in (rows or []) if r.get("id")]
        if not rows:
            return 0
        conn = self._conn()
        try:
            n = 0
            with_props = [r for r in rows if r.get("movie_properties")]
            without = [r for r in rows if not r.get("movie_properties")]
            for i in range(0, len(without), 200):
                batch = without[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        "UPDATE streams SET stream_icon=%s WHERE id=%s",
                        [(r["icon"], int(r["id"])) for r in batch])
                self._commit(conn)
                n += len(batch)
            for i in range(0, len(with_props), 200):
                batch = with_props[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        "UPDATE streams SET stream_icon=%s,"
                        " movie_properties=%s WHERE id=%s",
                        [(r["icon"], r["movie_properties"], int(r["id"]))
                         for r in batch])
                self._commit(conn)
                n += len(batch)
            return n
        finally:
            self._release(conn)

    def update_series_covers(self, rows):
        """Troca cover/cover_big de streams_series em lote."""
        rows = [r for r in (rows or []) if r.get("id")]
        if not rows:
            return 0
        conn = self._conn()
        try:
            n = 0
            for i in range(0, len(rows), 200):
                batch = rows[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        "UPDATE streams_series SET cover=%s,"
                        " cover_big=%s WHERE id=%s",
                        [(r["cover"], r["cover"], int(r["id"]))
                         for r in batch])
                self._commit(conn)
                n += len(batch)
            return n
        finally:
            self._release(conn)

    # -- Top 10 automático: catálogo + categoria especial --
    def _adult_category_ids(self, conn):
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM streams_categories "
                        "WHERE is_adult=1")
            return {int(r["id"]) for r in cur.fetchall()}

    def top10_catalog(self, kind):
        """Catálogo do tipo para cruzar com o ranking do TMDB: id,
        nome, TMDB id e se está em categoria adulta. Filme mora em
        streams (type=2); série, na linha de streams_series (é ela
        que referencia a categoria — episódio não entra aqui).
        Somente leitura, paginado por id."""
        from .top10 import parse_category_ids
        conn = self._conn()
        try:
            adult_ids = self._adult_category_ids(conn)
            out, last_id = [], 0
            while True:
                with conn.cursor() as cur:
                    if kind == "movie":
                        cur.execute(
                            "SELECT id, stream_display_name AS name,"
                            " tmdb_id, category_id FROM streams"
                            " WHERE type=2 AND id>%s ORDER BY id"
                            " LIMIT 50000", (last_id,))
                    else:
                        cur.execute(
                            "SELECT id, title AS name, tmdb_id,"
                            " category_id FROM streams_series"
                            " WHERE id>%s ORDER BY id LIMIT 50000",
                            (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    cats = parse_category_ids(r.get("category_id"))
                    out.append({
                        "id": int(r["id"]), "name": r["name"] or "",
                        "tmdb_id": r.get("tmdb_id"),
                        "category_ids": cats,
                        "adult": any(c in adult_ids for c in cats)})
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def _order_column(self, conn, table):
        """A tabela tem coluna de ordem dos itens? Confirmado em
        leitura (SHOW COLUMNS) e guardado na instância — coluna
        que não existe nunca é inventada na escrita."""
        cache = getattr(self, "_order_col_cache", None)
        if cache is None:
            cache = self._order_col_cache = {}
        if table not in cache:
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SHOW COLUMNS FROM {table}")
                    fields = {r["Field"] for r in cur.fetchall()}
                cache[table] = "order" in fields
            except Exception:
                cache[table] = False
        return cache[table]

    def top10_apply(self, kind, category_name, known_category_id,
                    ranked_ids, prev_orders=None, create=True):
        """Deixa a categoria especial exatamente com ranked_ids (na
        ordem do ranking), referenciando os mesmos itens: o id da
        categoria entra/sai do array JSON category_id do item, sem
        duplicar filme/série e sem tirar a categoria original.
        ranked_ids vazio esvazia (desligar). A categoria é achada
        pelo id guardado (mesmo se renomeada no XUI), senão pelo
        nome+tipo (reaproveita, nunca duplica), senão criada no
        topo (cat_order 0, antes do 10 da convenção de
        filmes/séries) — create=False não cria só para esvaziar.
        Com coluna de ordem na tabela, grava a posição 1..10 e
        restaura a anterior de quem sai (prev_orders)."""
        from .top10 import (format_category_ids, parse_category_ids,
                            plan_updates)
        xui_kind = XUI_KIND[kind]
        table = "streams" if kind == "movie" else "streams_series"
        ranked = [int(i) for i in (ranked_ids or [])]
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, category_name FROM streams_categories"
                    " WHERE category_type=%s ORDER BY id", (xui_kind,))
                cats = cur.fetchall()
            found = None
            for c in cats:
                if known_category_id \
                        and int(c["id"]) == int(known_category_id):
                    found = c
                    break
            if found is None:
                for c in cats:
                    if normalize_category(c["category_name"]) == \
                            normalize_category(category_name):
                        found = c
                        break
            if found is None and not create:
                return {"category_id": None,
                        "category_name": category_name, "added": 0,
                        "removed": 0, "kept": 0,
                        "order_supported": None,
                        "current_orders": {}}
            if found is None:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO streams_categories"
                        "(category_type, category_name, parent_id,"
                        " cat_order, is_adult) VALUES(%s,%s,0,0,0)",
                        (xui_kind, category_name))
                    category_id = int(cur.lastrowid)
                self._commit(conn)
                self._cat_cache = None
                actual_name = category_name
            else:
                category_id = int(found["id"])
                actual_name = found["category_name"]
            order_supported = self._order_column(conn, table)
            order_sel = ", `order` AS item_order" \
                if order_supported else ""
            items, last_id = [], 0
            while True:
                with conn.cursor() as cur:
                    if kind == "movie":
                        cur.execute(
                            "SELECT id, category_id" + order_sel +
                            " FROM streams WHERE type=2 AND id>%s"
                            " ORDER BY id LIMIT 50000", (last_id,))
                    else:
                        cur.execute(
                            "SELECT id, category_id" + order_sel +
                            " FROM streams_series WHERE id>%s"
                            " ORDER BY id LIMIT 50000", (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    items.append({
                        "id": int(r["id"]),
                        "category_ids": parse_category_ids(
                            r.get("category_id")),
                        "order": (r.get("item_order")
                                  if order_supported else None)})
                if len(rows) < 50000:
                    break
            current_orders = {
                it["id"]: it["order"] for it in items
                if it["id"] in ranked and it["order"] is not None}
            plan = plan_updates(items, category_id, ranked,
                                prev_orders=prev_orders)
            with_order = [u for u in plan["updates"]
                          if u["order"] is not None]
            without = [u for u in plan["updates"]
                       if u["order"] is None]
            for i in range(0, len(without), 200):
                batch = without[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        f"UPDATE {table} SET category_id=%s"
                        " WHERE id=%s",
                        [(format_category_ids(u["category_ids"]),
                          u["id"]) for u in batch])
                self._commit(conn)
            for i in range(0, len(with_order), 200):
                batch = with_order[i:i + 200]
                with conn.cursor() as cur:
                    cur.executemany(
                        f"UPDATE {table} SET category_id=%s,"
                        " `order`=%s WHERE id=%s",
                        [(format_category_ids(u["category_ids"]),
                          u["order"], u["id"]) for u in batch])
                self._commit(conn)
            return {"category_id": category_id,
                    "category_name": actual_name,
                    "added": plan["added"],
                    "removed": plan["removed"],
                    "kept": plan["kept"],
                    "order_supported": order_supported,
                    "current_orders": current_orders}
        finally:
            self._release(conn)

    # -- Correção TMDB: leitura e escrita só dos campos de metadados --
    def tmdb_movies(self):
        """Todos os filmes com os campos que a Correção TMDB avalia."""
        conn = self._conn()
        try:
            out, last_id = [], 0
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, stream_display_name, stream_icon, tmdb_id,"
                        " year, rating, movie_properties FROM streams"
                        " WHERE type=2 AND id>%s ORDER BY id LIMIT 50000",
                        (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    out.append({"id": r["id"], "name": r["stream_display_name"] or "",
                                "icon": r["stream_icon"] or "",
                                "tmdb_id": r["tmdb_id"], "year": r["year"],
                                "rating": r["rating"] or 0,
                                "movie_properties": r["movie_properties"] or ""})
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def tmdb_series(self):
        """Todas as séries (streams_series) com os campos de metadados."""
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, title, cover, cover_big, tmdb_id, plot, genre,"
                    " cast, rating, director, release_date, episode_run_time,"
                    " backdrop_path, youtube_trailer FROM streams_series"
                    " ORDER BY id")
                return [{"id": r["id"], "title": r["title"] or "",
                         "cover": r["cover"] or "", "cover_big": r["cover_big"] or "",
                         "tmdb_id": r["tmdb_id"], "plot": r["plot"] or "",
                         "genre": r["genre"] or "", "cast": r["cast"] or "",
                         "rating": r["rating"] or 0,
                         "director": r["director"] or "",
                         "release_date": r["release_date"] or "",
                         "episode_run_time": r["episode_run_time"] or 0,
                         "backdrop_path": r["backdrop_path"] or "",
                         "youtube_trailer": r["youtube_trailer"] or ""}
                        for r in cur.fetchall()]
        finally:
            self._release(conn)

    def tmdb_episodes(self):
        """Episódios vinculados (streams_episodes + streams type=5) com
        temporada/número do banco e os metadados atuais do episódio."""
        conn = self._conn()
        try:
            out, last_id = [], 0
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT se.id AS link_id, se.series_id, se.season_num,"
                        " se.episode_num, s.id AS stream_id,"
                        " s.stream_display_name, s.stream_icon, s.tmdb_id,"
                        " s.year, s.rating, s.movie_properties,"
                        " ss.title AS series_title, ss.tmdb_id AS series_tmdb_id,"
                        " ss.cover AS series_cover"
                        " FROM streams_episodes se"
                        " JOIN streams s ON s.id = se.stream_id AND s.type=5"
                        " LEFT JOIN streams_series ss ON ss.id = se.series_id"
                        " WHERE se.id>%s ORDER BY se.id LIMIT 50000",
                        (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["link_id"]
                    out.append({"stream_id": r["stream_id"],
                                "series_id": r["series_id"],
                                "season": r["season_num"] or 0,
                                "episode": r["episode_num"] or 0,
                                "name": r["stream_display_name"] or "",
                                "icon": r["stream_icon"] or "",
                                "tmdb_id": r["tmdb_id"], "year": r["year"],
                                "rating": r["rating"] or 0,
                                "movie_properties": r["movie_properties"] or "",
                                "series_title": r["series_title"] or "",
                                "series_tmdb_id": r["series_tmdb_id"],
                                "series_cover": r["series_cover"] or ""})
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def catalog_items(self):
        """Catálogo para a Faxina, somente leitura: filmes (streams
        type=2) e séries (streams_series + ids dos episódios), com
        categoria, capa, sinopse, nota, ano e tmdb_id. A sinopse do
        filme mora em movie_properties (plot/description)."""
        conn = self._conn()
        try:
            out = []
            with conn.cursor() as cur:
                last_id = 0
                while True:
                    cur.execute(
                        "SELECT s.id, s.stream_display_name AS name,"
                        " c.category_name AS category,"
                        " s.stream_icon AS cover, s.tmdb_id, s.year,"
                        " s.rating, s.movie_properties"
                        " FROM streams s"
                        " LEFT JOIN streams_categories c"
                        " ON c.id = CAST(REPLACE(REPLACE(s.category_id,"
                        "'[',''),']','') AS UNSIGNED)"
                        " WHERE s.type=2 AND s.id>%s"
                        " ORDER BY s.id LIMIT 50000", (last_id,))
                    rows = cur.fetchall()
                    if not rows:
                        break
                    for r in rows:
                        last_id = r["id"]
                        try:
                            props = json.loads(
                                r["movie_properties"] or "{}")
                            if not isinstance(props, dict):
                                props = {}
                        except Exception:
                            props = {}
                        out.append({
                            "kind": "movie", "id": r["id"],
                            "name": r["name"] or "",
                            "category": r["category"] or "",
                            "cover": r["cover"] or props.get("cover_big")
                                     or props.get("movie_image") or "",
                            "plot": props.get("plot")
                                    or props.get("description") or "",
                            "rating": r["rating"] or props.get("rating") or 0,
                            "year": r["year"] or 0,
                            "tmdb_id": r["tmdb_id"],
                            "episode_ids": [], "episodes": 0})
                    if len(rows) < 50000:
                        break
                episodes = {}
                cur.execute(
                    "SELECT series_id, stream_id FROM streams_episodes")
                for r in cur.fetchall():
                    episodes.setdefault(r["series_id"], []).append(
                        r["stream_id"])
                cur.execute(
                    "SELECT ss.id, ss.title AS name,"
                    " c.category_name AS category, ss.cover,"
                    " ss.cover_big, ss.plot, ss.rating,"
                    " ss.release_date, ss.tmdb_id"
                    " FROM streams_series ss"
                    " LEFT JOIN streams_categories c"
                    " ON c.id = CAST(REPLACE(REPLACE(ss.category_id,"
                    "'[',''),']','') AS UNSIGNED)"
                    " ORDER BY ss.title")
                for r in cur.fetchall():
                    ep_ids = episodes.get(r["id"], [])
                    out.append({
                        "kind": "series", "id": r["id"],
                        "name": r["name"] or "",
                        "category": r["category"] or "",
                        "cover": r["cover"] or r["cover_big"] or "",
                        "plot": r["plot"] or "",
                        "rating": r["rating"] or 0,
                        "year": r["release_date"] or 0,
                        "tmdb_id": r["tmdb_id"],
                        "episode_ids": ep_ids,
                        "episodes": len(ep_ids)})
            return out
        finally:
            self._release(conn)

    def advanced_catalog(self, kind):
        """Catálogo para a Sincronia avançada, somente leitura e
        paginado: filmes com id/nome/TMDB/ano/categoria/adulto e os
        links atuais (para comparar e, se o cliente quiser, manter o
        antigo como reserva); séries com os episódios vinculados por
        temporada/número. Nenhum link sai daqui para tela/log — quem
        consome é o casamento, em memória."""
        from .top10 import parse_category_ids
        conn = self._conn()
        try:
            adult_ids = self._adult_category_ids(conn)
            cat_names = {}
            with conn.cursor() as cur:
                cur.execute("SELECT id, category_name "
                            "FROM streams_categories")
                cat_names = {int(r["id"]): r["category_name"] or ""
                             for r in cur.fetchall()}

            def _src(raw):
                try:
                    src = json.loads(raw or "[]")
                    return [src] if isinstance(src, str) else list(src)
                except Exception:
                    return [raw] if raw else []

            out, last_id = [], 0
            if kind == "movie":
                while True:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT id, stream_display_name AS name,"
                            " tmdb_id, year, category_id, stream_source"
                            " FROM streams WHERE type=2 AND id>%s"
                            " ORDER BY id LIMIT 50000", (last_id,))
                        rows = cur.fetchall()
                    if not rows:
                        break
                    for r in rows:
                        last_id = r["id"]
                        cats = parse_category_ids(r.get("category_id"))
                        out.append({
                            "id": int(r["id"]),
                            "name": r["name"] or "",
                            "tmdb_id": r.get("tmdb_id"),
                            "year": r.get("year") or 0,
                            "category": cat_names.get(
                                cats[0], "") if cats else "",
                            "adult": any(c in adult_ids for c in cats),
                            "source": _src(r.get("stream_source"))})
                    if len(rows) < 50000:
                        break
                return out
            series = {}
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, title AS name, tmdb_id,"
                        " category_id, release_date"
                        " FROM streams_series WHERE id>%s"
                        " ORDER BY id LIMIT 50000", (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    cats = parse_category_ids(r.get("category_id"))
                    year = 0
                    raw_year = str(r.get("release_date") or "")
                    if len(raw_year) >= 4 and raw_year[:4].isdigit():
                        year = int(raw_year[:4])
                    row = {
                        "id": int(r["id"]), "name": r["name"] or "",
                        "tmdb_id": r.get("tmdb_id"), "year": year,
                        "category": cat_names.get(cats[0], "")
                        if cats else "",
                        "adult": any(c in adult_ids for c in cats),
                        "episodes": {}}
                    series[row["id"]] = row
                    out.append(row)
                if len(rows) < 50000:
                    break
            last_link = 0
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT se.id AS link_id, se.series_id,"
                        " se.season_num, se.episode_num, s.id,"
                        " s.stream_display_name AS name,"
                        " s.stream_source"
                        " FROM streams_episodes se"
                        " JOIN streams s ON s.id=se.stream_id"
                        " AND s.type=5 WHERE se.id>%s"
                        " ORDER BY se.id LIMIT 50000", (last_link,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_link = r["link_id"]
                    owner = series.get(int(r["series_id"]))
                    if owner is None:
                        continue
                    owner["episodes"][
                        (int(r["season_num"] or 0),
                         int(r["episode_num"] or 0))] = {
                        "id": int(r["id"]),
                        "name": r["name"] or "",
                        "source": _src(r.get("stream_source"))}
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def delete_advanced(self, kind, stream_ids, series_ids):
        """Remove SÓ o que o cliente mandou remover na prévia da
        avançada (grupo só no banco), reaproveitando a exclusão
        segura do Verificar links: vínculos, séries vazias e buquês
        limpos, sem resíduo."""
        from .catalog_cleanup import _delete_empty_series_xui
        from .linkcheck import _delete_xui
        stream_ids = sorted({int(i) for i in stream_ids or []})
        series_ids = sorted({int(i) for i in series_ids or []})
        if stream_ids:
            _delete_xui(self, [], stream_ids)
        if kind == "series" and series_ids:
            # Séries cujos episódios saíram já foram limpas pelo
            # _delete_xui; série sem episódio nenhum sai aqui.
            _delete_empty_series_xui(self, series_ids)
        return len(stream_ids)

    def _update_fields_batch(self, table, allowed, rows):
        """UPDATE em lote só das colunas informadas (agrupa linhas com o
        mesmo conjunto de campos para usar executemany). rows: dicts com
        id + campos. Nunca toca em link/categoria/buquê: a lista de
        colunas permitidas é fechada."""
        groups = {}
        for r in rows or []:
            if not r.get("id"):
                continue
            fields = tuple(sorted(k for k in r if k in allowed))
            if fields:
                groups.setdefault(fields, []).append(r)
        if not groups:
            return 0
        conn = self._conn()
        try:
            n = 0
            for fields, batch in groups.items():
                sets = ", ".join(f"{k}=%s" for k in fields)
                sql = f"UPDATE {table} SET {sets} WHERE id=%s"
                for i in range(0, len(batch), 200):
                    chunk = batch[i:i + 200]
                    with conn.cursor() as cur:
                        cur.executemany(
                            sql, [tuple(r[k] for k in fields) + (r["id"],)
                                  for r in chunk])
                    self._commit(conn)
                    n += len(chunk)
            return n
        finally:
            self._release(conn)

    def update_streams_fields(self, rows):
        """Corrige metadados de streams (filmes/episódios) em lote."""
        return self._update_fields_batch(
            "streams",
            {"stream_display_name", "stream_icon", "tmdb_id", "year",
             "rating", "movie_properties"},
            rows)

    def update_series_fields(self, rows):
        """Corrige metadados de streams_series em lote."""
        return self._update_fields_batch(
            "streams_series",
            {"cover", "cover_big", "genre", "plot", "cast", "rating",
             "director", "release_date", "tmdb_id", "episode_run_time",
             "backdrop_path", "youtube_trailer"},
            rows)

    def bouquet_get(self, name):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, bouquet_name, bouquet_movies, bouquet_series,"
                            " bouquet_channels FROM bouquets WHERE bouquet_name=%s", (name,))
                return cur.fetchone()
        finally:
            self._release(conn)

    def bouquet_add(self, name, col, ids, as_str=False):
        """Inclui ids de streams no buquê (coluna JSON do buquê).
        Filmes guardam os ids como texto; séries, como número.
        Devolve quantos ids foram acrescentados."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return 0
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {col} FROM bouquets WHERE bouquet_name=%s", (name,))
                row = cur.fetchone()
                if not row:
                    return 0
                try:
                    current = json.loads(row[col] or "[]")
                except Exception:
                    current = []
                have = set(current)
                added = 0
                for _id in ids:
                    v = str(_id) if as_str else int(_id)
                    if v not in have and _id not in have:
                        current.append(v)
                        have.add(v)
                        added += 1
                if added:
                    cur.execute(f"UPDATE bouquets SET {col}=%s WHERE bouquet_name=%s",
                                (json.dumps(current), name))
                    self._commit(conn)
                return added
        finally:
            self._release(conn)

    def bouquet_remove(self, name, col, ids, as_str=False):
        """Tira ids de streams do buquê (coluna JSON do buquê).
        Devolve quantos ids foram retirados. Usado para mover conteúdo
        adulto do buquê normal para o buquê adulto (e vice-versa)."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return 0
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {col} FROM bouquets WHERE bouquet_name=%s", (name,))
                row = cur.fetchone()
                if not row:
                    return 0
                try:
                    current = json.loads(row[col] or "[]")
                except Exception:
                    current = []
                removed = 0
                for _id in ids:
                    for _v in (str(_id), int(_id) if str(_id).isdigit() else None):
                        if _v is not None and _v in current:
                            current.remove(_v)
                            removed += 1
                if removed:
                    cur.execute(f"UPDATE bouquets SET {col}=%s WHERE bouquet_name=%s",
                                (json.dumps(current), name))
                    self._commit(conn)
                return removed
        finally:
            self._release(conn)

    def update_many(self, pairs):
        """Atualiza o link de vários episódios em lote: UM único UPDATE
        com CASE + 1 commit. Antes era executemany — 1 UPDATE por linha
        no PyMySQL, ou seja, 1 ida e volta à rede por episódio (a
        sincronia parava ~6 s numa série com ~45 links para trocar).
        Em lotes de 500 pares."""
        pairs = list(pairs)
        if not pairs:
            return 0
        conn = self._conn()
        try:
            n = 0
            for _i in range(0, len(pairs), 500):
                batch = pairs[_i:_i + 500]
                cases = " ".join(["WHEN %s THEN %s"] * len(batch))
                ids = [int(item_id) for item_id, _links in batch]
                args = []
                for item_id, links in batch:
                    args.extend([int(item_id), json.dumps(links)])
                sql = (f"UPDATE streams SET stream_source = CASE id {cases} END"
                       f" WHERE id IN ({','.join(['%s'] * len(ids))})")
                with conn.cursor() as cur:
                    cur.execute(sql, args + ids)
                self._commit(conn)
                n += len(batch)
            return n
        finally:
            self._release(conn)

    def series_index(self):
        """Mapa série normalizada -> {chave do episódio: (id, [links])},
        com TODOS os episódios do alvo. O índice por nome (name_index) é
        limitado a 100 mil itens e o alvo tem 266 mil episódios, então ele
        não cobre tudo — série que existe mas cai fora do limite pareceria
        nova e seria inserida de novo."""
        from .normalize import SERIES_EP_RE
        from .m3u import series_name_from_title
        conn = self._conn()
        try:
            out = {}
            last_id = 0
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, stream_display_name, stream_source FROM streams "
                        "WHERE type=5 AND id>%s ORDER BY id LIMIT 50000", (last_id,))
                    rows = cur.fetchall()
                if not rows:
                    break
                for r in rows:
                    last_id = r["id"]
                    name = r["stream_display_name"] or ""
                    skey = normalize(series_name_from_title(name))
                    ep = SERIES_EP_RE.search(name)
                    ekey = (int(ep.group(1)), int(ep.group(2))) if ep else ("nome", normalize(name))
                    try:
                        src = json.loads(r["stream_source"] or "[]")
                        if isinstance(src, str):
                            src = [src]
                    except Exception:
                        src = [r["stream_source"]] if r["stream_source"] else []
                    out.setdefault(skey, {})[ekey] = {"id": r["id"], "source": src}
                if len(rows) < 50000:
                    break
            return out
        finally:
            self._release(conn)

    def update_icon(self, item_id, icon):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE streams SET stream_icon=%s WHERE id=%s", (icon, item_id))
            self._commit(conn)
        finally:
            self._release(conn)

    def update_name(self, item_id, name):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE streams SET stream_display_name=%s WHERE id=%s", (name, item_id))
            self._commit(conn)
        finally:
            self._release(conn)

    def update_epg(self, item_id, epg_id):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE streams SET epg_id=%s WHERE id=%s", (epg_id, item_id))
            self._commit(conn)
        finally:
            self._release(conn)

    # -- EPG (usa SÓ o EPG que já está no SQL do XUI) --
    # Como o EPG é ligado no banco (confirmado por leitura):
    # - streams.epg_id é int: o id da fonte EPG na tabela `epg` (1 = "EPG").
    # - o guia de cada canal é casado pelo NOME: epg_channels.channel_id
    #   (ex.: "Globo Bahia SD") e epg_data.channel_id guardam os nomes dos
    #   guias; a programação de fato está em epg_data (204 canais com dados).
    # - streams.epg_api é 0 em todos os canais (API Gracenote não usada).
    # Por isso a sugestão de guia é por nome exato após normalização
    # (normalize_epg_name: sem maiúsculas/acentos, sem tokens de
    # qualidade/formato — 4K, 1080p, H.265... — e sem marcadores de
    # variante LEG/LEGENDADO), nunca por aproximação: um guia parecido
    # pode ser o canal errado (ex.: aplicar o guia de "Band SP" num
    # "Band Bahia"). O LEG/LEGENDADO entra na limpeza porque os próprios
    # guias usam "LEG" como variante do mesmo canal e, sem ele, nenhum
    # canal sem EPG casava (medido no banco: 0 com só qualidade).
    @classmethod
    def _epg_key(cls, name):
        return normalize_epg_name(name)

    def epg_sources(self):
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, epg_name FROM epg ORDER BY id")
                return [{"id": r["id"], "name": r["epg_name"] or f"EPG {r['id']}"}
                        for r in cur.fetchall()]
        finally:
            self._release(conn)

    def resolve_epg_source(self, value):
        """Resolve o valor da associação manual para o id numérico da
        fonte EPG. Aceita o id da fonte ("1"), ou o nome exato de um guia
        em epg_channels (ex.: "Globo Bahia SD") -> epg_id da fonte dele.
        Retorna None quando não resolve (não inventa guia)."""
        if value is None or str(value).strip() == "":
            return None
        text = str(value).strip()
        if text.isdigit():
            return int(text)
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT epg_id FROM epg_channels WHERE channel_id=%s OR name=%s LIMIT 1",
                            (text, text))
                row = cur.fetchone()
                return int(row["epg_id"]) if row and row["epg_id"] else None
        finally:
            self._release(conn)

    def epg_check(self):
        """Verificação de EPG (só leitura): lê TODOS os canais ao vivo e,
        para cada canal sem epg_id, procura o guia correspondente entre os
        guias que já existem no SQL (epg_channels), por nome exato após
        normalização. Não importa nada de fora e não escreve nada."""
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, epg_name FROM epg ORDER BY id")
                sources = [{"id": r["id"], "name": r["epg_name"] or f"EPG {r['id']}"}
                           for r in cur.fetchall()]
                cur.execute("SELECT channel_id, name, epg_id FROM epg_channels "
                            "WHERE channel_id IS NOT NULL AND channel_id<>''")
                guides = cur.fetchall()
                cur.execute("SELECT DISTINCT channel_id FROM epg_data "
                            "WHERE channel_id IS NOT NULL AND channel_id<>''")
                with_data = {self._epg_key(r["channel_id"]) for r in cur.fetchall()}
                cur.execute("SELECT s.id, s.stream_display_name AS name, "
                            "c.category_name AS category, s.epg_id "
                            "FROM streams s LEFT JOIN streams_categories c "
                            "ON c.id=CAST(REPLACE(REPLACE(s.category_id,'[',''),']','') AS UNSIGNED) "
                            "WHERE s.type=1 ORDER BY s.stream_display_name")
                channels = cur.fetchall()
        finally:
            self._release(conn)
        # Índice de guias por nome normalizado. Quando há várias variantes
        # do mesmo guia (SD/HD/FHD/[Alter]), prefere a que tem programação
        # em epg_data; desempate: nome mais curto, depois menor id da fonte.
        index = {}
        for g in guides:
            key = self._epg_key(g["channel_id"] or g["name"] or "")
            if not key:
                continue
            cand = {"guide": g["channel_id"] or g["name"],
                    "source_id": g["epg_id"],
                    "has_data": key in with_data}
            prev = index.get(key)
            if prev is None or (cand["has_data"] and not prev["has_data"]) or (
                    cand["has_data"] == prev["has_data"]
                    and len(cand["guide"]) < len(prev["guide"])):
                index[key] = cand
        missing = []
        with_epg = 0
        with_guide = 0
        for ch in channels:
            if ch["epg_id"]:
                with_epg += 1
                continue
            cand = index.get(self._epg_key(ch["name"] or ""))
            if cand:
                with_guide += 1
            missing.append({"id": ch["id"], "name": ch["name"],
                            "category": ch["category"] or "",
                            "guide": cand["guide"] if cand else None,
                            "guide_source_id": cand["source_id"] if cand else None,
                            "guide_has_data": bool(cand["has_data"]) if cand else False})
        return {"sources": sources,
                "guides_total": len(index),
                "guides_with_data": len(with_data),
                "total": len(channels),
                "with_epg": with_epg,
                "without_epg": len(missing),
                "with_guide": with_guide,
                "without_guide": len(missing) - with_guide,
                "missing": missing}

    def epg_apply(self, ids=None, dry_run=False):
        """Aplica o EPG em lote: grava o epg_id da fonte do guia sugerido
        nos canais sem EPG que têm guia correspondente. Canais sem guia
        não são alterados e canais que já têm EPG nunca são tocados.
        Com ids, aplica só nesses canais (sem EPG); sem ids, em todos os
        canais sem EPG com guia. Com dry_run, só conta, sem escrever."""
        check = self.epg_check()
        eligible = {m["id"]: m for m in check["missing"] if m["guide"]}
        if ids is not None:
            wanted = {int(i) for i in ids}
            eligible = {i: m for i, m in eligible.items() if i in wanted}
        if dry_run or not eligible:
            return {"applied": 0, "applied_ids": [],
                    "without_guide": check["without_guide"],
                    "total_without": check["without_epg"],
                    "dry_run": bool(dry_run)}
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.executemany("UPDATE streams SET epg_id=%s WHERE id=%s",
                                [(m["guide_source_id"], m["id"])
                                 for m in eligible.values()])
            self._commit(conn)
        finally:
            self._release(conn)
        return {"applied": len(eligible), "applied_ids": sorted(eligible),
                "without_guide": check["without_guide"],
                "total_without": check["without_epg"],
                "dry_run": False}

    # Fontes EPG do sistema cadastradas no XUI (nome + link na
    # source; o cron do XUI baixa e atualiza a grade sozinho).
    EPG_SOURCES = [
        ("AlpSync EPG 1",
         "https://raw.githubusercontent.com/limaalef/BrazilTVEPG/main/claro.xml"),
        ("AlpSync EPG 2",
         "https://raw.githubusercontent.com/limaalef/BrazilTVEPG/main/epg.xml"),
    ]
    EPG_LEGACY_NAME = "AlpSync EPG"  # importação anterior -> AlpSync EPG 1

    def epg_import_external(self, guides):
        """Cadastra as fontes AlpSync EPG 1 e AlpSync EPG 2 no XUI conectado
        (tabela epg: nome + link na source, days_keep=7, offset=0),
        do jeito da tela de EPG's do XUI: o próprio XUI baixa a
        grade pelo link e mantém atualizada no cron dele.

        guides: [{"name", "source", "channels", "programmes"}] na
        ordem de EPG_SOURCES (grade pode vir vazia se o download
        falhou aqui — o cadastro acontece do mesmo jeito e o cron
        do XUI busca pelo link). Com grade, preenche na hora
        epg_channels/epg_data da fonte, para o Verificar/Aplicar já
        enxergar os guias sem esperar o cron.

        Idempotente: fonte já cadastrada (pelo nome ou pela source)
        não duplica, só atualiza a source se mudou. A fonte
        "AlpSync EPG" da importação anterior migra para AlpSync EPG 1.
        Fontes que o cliente já tinha nunca são tocadas. Tudo numa
        transação.
        """
        import json as _json
        import time as _time
        guides = list(guides or [])
        by_name = {}
        for idx, (name, url) in enumerate(self.EPG_SOURCES):
            guide = guides[idx] if idx < len(guides) else {}
            by_name[name] = {"name": name, "source": url,
                             "channels": guide.get("channels") or [],
                             "programmes": guide.get("programmes") or []}
        # channel_id cabe em varchar(50) no epg_data: guia e programas
        # usam o mesmo nome truncado, para o casamento continuar exato.
        def guide_name(cid):
            return (cid or "").strip()[:50]
        now = int(_time.time())
        from .xui import connect as _connect
        conn = _connect(self.cfg, self.password)
        results = []
        try:
            with conn.cursor() as cur:
                names = [n for n, _ in self.EPG_SOURCES]
                urls = [u for _, u in self.EPG_SOURCES]
                cur.execute(
                    "SELECT id, epg_name, epg_file FROM epg"
                    " WHERE epg_name IN (%s,%s,%s)"
                    " OR epg_file IN (%s,%s) ORDER BY id",
                    (*names, self.EPG_LEGACY_NAME, *urls))
                existing = [dict(r) for r in (cur.fetchall() or [])]
                claimed = {}

                def claim(name, url, allow_legacy=False):
                    """Linha já cadastrada desta fonte, sem reusar a
                    mesma linha para duas fontes. Prioridade: nome,
                    depois source, depois a fonte antiga (só ALP 1)."""
                    taken = {id(r) for r in claimed.values()}
                    for key, value in (("epg_name", name),
                                       ("epg_file", url)):
                        for row in existing:
                            if id(row) not in taken and \
                                    (row.get(key) or "") == value:
                                claimed[name] = row
                                return row
                    if allow_legacy:
                        for row in existing:
                            if id(row) not in taken and \
                                    (row.get("epg_name") or "") == \
                                    self.EPG_LEGACY_NAME:
                                claimed[name] = row
                                return row
                    return None

                for idx, (name, url) in enumerate(self.EPG_SOURCES):
                    guide = by_name[name]
                    channel_rows = []
                    seen = set()
                    for ch in guide["channels"]:
                        gid = guide_name(ch.get("id"))
                        if not gid or gid in seen:
                            continue
                        seen.add(gid)
                        channel_rows.append(
                            (gid, (ch.get("name") or gid).strip()[:256]))
                    prog_rows = [
                        (None, (p.get("title") or "")[:255], "",
                         int(p["start"]), int(p.get("end") or p["start"]),
                         (p.get("description") or "")[:60000],
                         guide_name(p.get("channel")))
                        for p in guide["programmes"]
                        if guide_name(p.get("channel")) in seen]
                    has_guide = bool(channel_rows and prog_rows)
                    data_json = _json.dumps(
                        {gid: {"display_name": nm, "langs": ["pt"]}
                         for gid, nm in channel_rows},
                        ensure_ascii=False)
                    row = claim(name, url, allow_legacy=(idx == 0))
                    created = migrated = False
                    if row:
                        epg_id = int(row["id"])
                        migrated = (row.get("epg_name") or "") != name
                        if has_guide:
                            cur.execute(
                                "UPDATE epg SET epg_name=%s, epg_file=%s,"
                                " last_updated=%s, days_keep=7, `data`=%s,"
                                " `offset`=0 WHERE id=%s",
                                (name, url, now, data_json, epg_id))
                        else:
                            # Sem grade agora: só o cadastro (nome/link);
                            # dados atuais ficam, o cron do XUI busca.
                            cur.execute(
                                "UPDATE epg SET epg_name=%s, epg_file=%s,"
                                " days_keep=7, `offset`=0 WHERE id=%s",
                                (name, url, epg_id))
                    else:
                        cur.execute(
                            "INSERT INTO epg(epg_name, epg_file,"
                            " last_updated, days_keep, `data`, `offset`)"
                            " VALUES(%s,%s,%s,7,%s,0)",
                            (name, url, now if has_guide else 0,
                             data_json if has_guide else "{}"))
                        epg_id = int(cur.lastrowid)
                        created = True
                    replaced_channels = replaced_programmes = 0
                    if has_guide:
                        # Preenchimento imediato: substitui só os
                        # canais/programas desta fonte.
                        cur.execute(
                            "DELETE FROM epg_data WHERE epg_id=%s",
                            (epg_id,))
                        replaced_programmes = cur.rowcount
                        cur.execute(
                            "DELETE FROM epg_channels WHERE epg_id=%s",
                            (epg_id,))
                        replaced_channels = cur.rowcount
                        cur.executemany(
                            "INSERT INTO epg_channels(epg_id, channel_id,"
                            " `name`, langs) VALUES(%s,%s,%s,%s)",
                            [(epg_id, gid, nm, '["pt"]')
                             for gid, nm in channel_rows])
                        rows = [(epg_id, *r[1:]) for r in prog_rows]
                        for i in range(0, len(rows), 1000):
                            cur.executemany(
                                "INSERT INTO epg_data(epg_id, title, lang,"
                                " `start`, `end`, description, channel_id)"
                                " VALUES(%s,%s,%s,%s,%s,%s,%s)",
                                rows[i:i + 1000])
                    results.append({
                        "source_id": epg_id, "source_name": name,
                        "source_url": url, "created_source": created,
                        "migrated_source": migrated,
                        "filled": has_guide,
                        "channels_imported": len(channel_rows)
                        if has_guide else 0,
                        "programmes_imported": len(prog_rows)
                        if has_guide else 0,
                        "channels_replaced": replaced_channels,
                        "programmes_replaced": replaced_programmes})
                # Sobras nossas (duplicadas ou a fonte antiga quando o
                # ALP 1 já existia): remove sem deixar órfã, apontando
                # canais já aplicados para a fonte que ficou.
                claimed_ids = {int(r["id"]) for r in claimed.values()}
                fallback_id = results[0]["source_id"]
                removed = 0
                for row in existing:
                    rid = int(row["id"])
                    if rid in claimed_ids:
                        continue
                    cur.execute(
                        "UPDATE streams SET epg_id=%s WHERE epg_id=%s",
                        (fallback_id, rid))
                    cur.execute("DELETE FROM epg_data WHERE epg_id=%s",
                                (rid,))
                    cur.execute(
                        "DELETE FROM epg_channels WHERE epg_id=%s",
                        (rid,))
                    cur.execute("DELETE FROM epg WHERE id=%s", (rid,))
                    removed += 1
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()
        return {
            "sources": results,
            "source_name": " + ".join(r["source_name"] for r in results),
            "created_source": any(r["created_source"] for r in results),
            "removed_duplicates": removed,
            "channels_imported": sum(
                r["channels_imported"] for r in results),
            "programmes_imported": sum(
                r["programmes_imported"] for r in results),
            "channels_replaced": sum(
                r["channels_replaced"] for r in results),
            "programmes_replaced": sum(
                r["programmes_replaced"] for r in results)}

    def wipe_kind(self, kind, categories_in_order):
        """Sincronia do zero: APAGA TODO o conteúdo de um tipo do XUI
        (filmes ou séries) e recria as categorias na ordem da lista.
        categories_in_order: [(nome, is_adult)] na ordem em que as
        categorias aparecem na lista M3U. Devolve as contagens do que
        foi apagado/criado. DESTRUTIVO — só chamar com confirmação.
        Filmes: apaga streams type=2 e limpa os ids de bouquet_movies
        de TODOS os buquês. Séries: apaga os vínculos em
        streams_episodes, as linhas de streams_series, os streams
        type=5 e limpa os ids de bouquet_series de todos os buquês.
        providers_streams está vazia e streams_servers só tem canais,
        então não há nada a limpar nelas; não há FKs nessas tabelas
        (verificado no banco real). As categorias do tipo são apagadas
        e recriadas na ordem da lista, com cat_order sequencial
        (10, 20, 30...) e o flag adulto do mapeamento. Tudo numa só
        transação: se falhar no meio, desfaz tudo."""
        if kind not in ("movie", "series"):
            raise ValueError("wipe_kind só vale para movie ou series")
        xui_kind = XUI_KIND[kind]
        bq_col = "bouquet_movies" if kind == "movie" else "bouquet_series"
        stream_type = TYPE_MAP[kind]
        out = {"streams": 0, "series_rows": 0, "episode_links": 0,
               "categories_deleted": 0, "categories_created": 0,
               "bouquets_cleaned": 0}
        from .xui import connect as _connect
        conn = _connect(self.cfg, self.password)
        try:
            with conn.cursor() as cur:
                if kind == "series":
                    cur.execute("SELECT id FROM streams_series")
                    series_ids = [r["id"] for r in cur.fetchall()]
                    out["series_rows"] = len(series_ids)
                    # Vínculos episódio->série (é de lá que o XUI tira
                    # SEASONS/EPISODES): apaga em lotes de 1000 ids.
                    for _i in range(0, len(series_ids), 1000):
                        chunk = series_ids[_i:_i + 1000]
                        ph = ",".join(["%s"] * len(chunk))
                        cur.execute(f"DELETE FROM streams_episodes WHERE series_id IN ({ph})", chunk)
                        out["episode_links"] += cur.rowcount
                    cur.execute("DELETE FROM streams_series")
                    cur.execute("DELETE FROM streams WHERE type=%s", (stream_type,))
                    out["streams"] = cur.rowcount
                else:
                    cur.execute("DELETE FROM streams WHERE type=%s", (stream_type,))
                    out["streams"] = cur.rowcount
                # Como TODO o conteúdo do tipo foi apagado, TODA a lista
                # do buquê daquele tipo vira órfã (inclusive ids velhos
                # que já não existiam mais no banco): limpa a coluna
                # inteira em todos os buquês, sem deixar resto.
                cur.execute(f"UPDATE bouquets SET {bq_col}='[]' WHERE {bq_col} IS NOT NULL"
                            f" AND {bq_col}<>'' AND {bq_col}<>'[]'")
                out["bouquets_cleaned"] = cur.rowcount
                # Categorias: apaga todas do tipo e recria na ordem da
                # lista, com cat_order sequencial (10, 20, 30...).
                cur.execute("DELETE FROM streams_categories WHERE category_type=%s", (xui_kind,))
                out["categories_deleted"] = cur.rowcount
                start, step = CAT_ORDER_STEP[xui_kind]
                for n, (_name, _adult) in enumerate(categories_in_order):
                    cur.execute(
                        "INSERT INTO streams_categories(category_type, category_name, parent_id, cat_order, is_adult)"
                        " VALUES(%s,%s,0,%s,%s)",
                        (xui_kind, _name, start + n * step, 1 if _adult else 0))
                    out["categories_created"] += 1
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass
        # O cache de categorias foi carregado antes da limpeza: invalida
        # para o ensure_category da sincronia reler as categorias novas.
        self._cat_cache = None
        return out

    def categories_with_counts(self, kind):
        """Categorias de um tipo, na ordem do XUI (cat_order), com a
        quantidade de itens de cada uma. kind: channel|movie|series.
        Em séries, a quantidade é de episódios (streams type 5)."""
        xui_kind = XUI_KIND.get(kind)
        if not xui_kind:
            raise ValueError("tipo inválido")
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, category_name, cat_order, is_adult FROM streams_categories"
                            " WHERE category_type=%s ORDER BY cat_order, id", (xui_kind,))
                cats = [{"id": r["id"], "name": r["category_name"], "kind": xui_kind,
                         "cat_order": r["cat_order"], "is_adult": bool(r["is_adult"]), "items": 0}
                        for r in cur.fetchall()]
                # Contagem por categoria: category_id vem como '[id]'
                # (filmes/canais), '[id, id]' (item em mais de uma
                # categoria, ex.: original + Top 10) ou 'id'
                # (episódios). Agrupa pelo texto e soma cada id do
                # array — item em duas categorias conta nas duas.
                from .top10 import parse_category_ids
                cur.execute(
                    "SELECT category_id, COUNT(*) n FROM streams"
                    " WHERE type=%s AND category_id IS NOT NULL"
                    " AND category_id<>'' GROUP BY category_id",
                    (TYPE_MAP[kind],))
                counts = {}
                for r in cur.fetchall():
                    for cid in parse_category_ids(r["category_id"]):
                        counts[cid] = counts.get(cid, 0) + r["n"]
            for c in cats:
                c["items"] = counts.get(c["id"], 0)
            return cats
        finally:
            self._release(conn)

    def set_category_order(self, kind, ids):
        """Grava a ordem das categorias em streams_categories.cat_order.
        kind: channel|movie|series. ids: lista de ids na ordem nova.
        Segue a convenção já usada no banco: canais 1, 2, 3...; filmes
        e séries 10, 20, 30... (deixa espaço para inserir no meio).
        Só altera categorias do tipo informado; ids de outro tipo ou
        inexistentes são ignorados. Devolve quantas foram atualizadas."""
        xui_kind = XUI_KIND.get(kind)
        if not xui_kind:
            raise ValueError("tipo inválido")
        ids = [int(i) for i in (ids or [])]
        if not ids:
            return {"updated": 0}
        start, step = CAT_ORDER_STEP[xui_kind]
        conn = self._conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM streams_categories WHERE category_type=%s", (xui_kind,))
                valid = {r["id"] for r in cur.fetchall()}
                pairs = [(start + n * step, _id) for n, _id in enumerate(ids) if _id in valid]
                if pairs:
                    cur.executemany("UPDATE streams_categories SET cat_order=%s WHERE id=%s", pairs)
                    self._commit(conn)
                return {"updated": len(pairs)}
        finally:
            self._release(conn)

    def get(self, item_id):
        items = self.list_items(limit=100000)
        for it in items:
            if it["id"] == item_id:
                return it
        return None
