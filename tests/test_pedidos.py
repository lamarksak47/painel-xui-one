"""Função Pedidos: página pública, fontes indexadas, inserção
automática, espera, adulto fora, limites e isolamento.

Alvo falso em memória (nunca o XUI real): já existe informa a
categoria e não insere; achou na fonte insere uma vez só; não
achou fica em espera e insere quando a fonte passa a ter; fonte
fora do ar mantém o índice anterior.
"""
import secrets
from datetime import datetime, timedelta

import pytest

from app import models
from app.panel import pedidos
from app.panel.m3u import parse_m3u

M3U_V1 = """#EXTM3U
#EXTINF:-1 tvg-logo="http://img/duna.jpg" group-title="FILMES | AÇÃO",Duna Parte Dois (2024)
http://fonte1.exemplo/movie/user/pass/101.mp4
#EXTINF:-1 group-title="FILMES | DRAMA",Filme Que Ja Tem (2020)
http://fonte1.exemplo/movie/user/pass/102.mp4
#EXTINF:-1 group-title="SÉRIES | DRAMA",Serie Nova S01E01
http://fonte1.exemplo/series/user/pass/201.mp4
#EXTINF:-1 group-title="SÉRIES | DRAMA",Serie Nova S01E02
http://fonte1.exemplo/series/user/pass/202.mp4
#EXTINF:-1 group-title="FILMES | +18",Filme Adulto (2024)
http://fonte1.exemplo/movie/user/pass/103.mp4
#EXTINF:-1 group-title="CANAIS",Globo HD
http://fonte1.exemplo/live/user/pass/301.m3u8
"""

M3U_V2 = M3U_V1 + """#EXTINF:-1 group-title="FILMES | AÇÃO",Filme Esperado (2025)
http://fonte1.exemplo/movie/user/pass/104.mp4
"""


class FakeTarget:
    """XUI falso: catálogo, categorias, inserções e buquês."""
    kind = "xui"

    def __init__(self, catalog=None):
        self.catalog = list(catalog or [])
        self.inserted = []
        self.categories = []
        self.series_rows = []
        self.episode_links = []
        self.bouquet_adds = []
        self._next_id = 900

    def catalog_items(self):
        return [dict(i) for i in self.catalog]

    def ensure_category(self, name, kind, typed=False):
        self.categories.append((name, kind))
        return 77

    def insert(self, item):
        self._next_id += 1
        self.inserted.append(item)
        self.catalog.append({
            "kind": "movie", "id": self._next_id,
            "name": item.name, "category": item.group,
            "year": item.year})
        return self._next_id

    def insert_many(self, items):
        ids = []
        for item in items:
            self._next_id += 1
            ids.append(self._next_id)
            self.inserted.append(item)
        return ids

    def ensure_series_row(self, title, cat_id, meta, existing=None):
        self._next_id += 1
        self.series_rows.append((title, cat_id, meta))
        self.catalog.append({
            "kind": "series", "id": self._next_id, "name": title,
            "category": "SÉRIES | PEDIDOS", "year": 0,
            "episodes": 2})
        return self._next_id

    def insert_episode_links(self, rows):
        self.episode_links.extend(rows)

    def bouquet_add(self, name, col, ids, as_str=False):
        self.bouquet_adds.append((name, col, list(ids), as_str))
        return len(ids)

    def get_tmdb_key(self):
        return "", "pt-BR"


def make_panel():
    models.init_db()
    code = "ped" + secrets.token_hex(4)
    with models.session() as s:
        panel = models.Panel(
            code=code, status="active",
            expires_at=datetime.utcnow() + timedelta(days=365))
        s.add(panel)
        s.commit()
        return panel.id


def add_indexed_source(panel_id, m3u_text=M3U_V1,
                       url="http://fonte1.exemplo/get.php?"
                           "username=u&password=p&type=m3u_plus"):
    source = pedidos.add_source(panel_id, url)
    result = pedidos.refresh_source(
        panel_id, source["id"],
        fetch=lambda _url: parse_m3u(m3u_text))
    assert result["ok"], result
    return source, result


def test_ja_existe_informa_categoria_e_nao_insere():
    panel_id = make_panel()
    add_indexed_source(panel_id)
    target = FakeTarget(catalog=[{
        "kind": "movie", "id": 10, "name": "Filme Que Ja Tem (2020)",
        "category": "FILMES | DRAMA", "year": 2020}])
    out = pedidos.handle_public_request(
        panel_id, "filme que já tem", "any", target, "COMPLETO")
    assert out["result"] == "exists"
    assert out["category"] == "FILMES | DRAMA"
    assert "FILMES | DRAMA" in out["message"]
    assert target.inserted == []


def test_achou_na_fonte_insere_uma_vez_so():
    panel_id = make_panel()
    _source, result = add_indexed_source(panel_id)
    # Adulto e canal fora do índice: 2 filmes, 1 série.
    assert result["movies"] == 2
    assert result["series"] == 1
    assert result["episodes"] == 2
    target = FakeTarget()
    out = pedidos.handle_public_request(
        panel_id, "Duna Parte Dois (2024)", "movie", target,
        "COMPLETO")
    assert out["result"] == "added"
    assert out["category"] == "FILMES | PEDIDOS"
    assert len(target.inserted) == 1
    assert target.inserted[0].group == "FILMES | PEDIDOS"
    assert target.bouquet_adds[0][0] == "COMPLETO"
    assert target.bouquet_adds[0][1] == "bouquet_movies"
    # Pedido repetido não duplica nem insere de novo.
    again = pedidos.handle_public_request(
        panel_id, "Duna Parte Dois (2024)", "movie", target,
        "COMPLETO")
    assert again["result"] == "added"
    assert again["count"] == 2
    assert len(target.inserted) == 1
    assert len(pedidos.list_requests(panel_id)) == 1


def test_serie_insere_episodios_e_buque():
    panel_id = make_panel()
    add_indexed_source(panel_id)
    target = FakeTarget()
    out = pedidos.handle_public_request(
        panel_id, "Serie Nova", "series", target, "COMPLETO")
    assert out["result"] == "added"
    assert out["category"] == "SÉRIES | PEDIDOS"
    assert out["episodes"] == 2
    assert len(target.inserted) == 2
    assert len(target.episode_links) == 2
    assert target.bouquet_adds[0][1] == "bouquet_series"


def test_nao_achou_espera_e_insere_quando_fonte_passa_a_ter():
    panel_id = make_panel()
    source, _ = add_indexed_source(panel_id)
    target = FakeTarget()
    out = pedidos.handle_public_request(
        panel_id, "Filme Esperado (2025)", "any", target,
        "COMPLETO")
    assert out["result"] == "waiting"
    assert target.inserted == []
    # Atualização diária: a fonte passa a ter o título.
    result = pedidos.refresh_source(
        panel_id, source["id"],
        fetch=lambda _url: parse_m3u(M3U_V2))
    assert result["ok"]
    resolved = pedidos.process_waiting(panel_id, target, "COMPLETO")
    assert [r["result"] for r in resolved] == ["added"]
    assert len(target.inserted) == 1
    req = pedidos.list_requests(panel_id)[0]
    assert req["status"] == "added"
    assert req["category"] == "FILMES | PEDIDOS"


def test_adulto_nunca_entra():
    panel_id = make_panel()
    add_indexed_source(panel_id)
    target = FakeTarget()
    out = pedidos.handle_public_request(
        panel_id, "Filme Adulto (2024)", "any", target, "COMPLETO")
    assert out["result"] == "waiting"
    assert target.inserted == []
    # E título adulto já no XUI não tem a categoria revelada.
    panel2 = make_panel()
    add_indexed_source(panel2)
    target2 = FakeTarget(catalog=[{
        "kind": "movie", "id": 11, "name": "Filme Adulto (2024)",
        "category": "FILMES | +18", "year": 2024}])
    out2 = pedidos.handle_public_request(
        panel2, "Filme Adulto (2024)", "any", target2, "COMPLETO")
    assert out2["result"] == "waiting"
    assert "+18" not in out2["message"]
    assert target2.inserted == []


def test_limite_de_14_fontes():
    panel_id = make_panel()
    for i in range(pedidos.MAX_SOURCES):
        pedidos.add_source(
            panel_id, f"http://fonte{i}.exemplo/get.php?u={i}")
    with pytest.raises(ValueError, match="14 fontes"):
        pedidos.add_source(
            panel_id, "http://outra.exemplo/get.php?u=99")
    assert len(pedidos.list_sources(panel_id)) == 14


def test_rate_limit_pagina_publica():
    panel_id = make_panel()
    ip_hash = "hash-teste"
    for _ in range(pedidos.RATE_PER_HOUR):
        assert pedidos.check_rate_limit(panel_id, ip_hash) is None
    assert pedidos.check_rate_limit(panel_id, ip_hash)
    # Outro IP do mesmo painel não é punido.
    assert pedidos.check_rate_limit(panel_id, "outro-hash") is None


def test_isolamento_entre_paineis():
    panel_a = make_panel()
    panel_b = make_panel()
    add_indexed_source(panel_a)
    target_b = FakeTarget()
    out = pedidos.handle_public_request(
        panel_b, "Duna Parte Dois (2024)", "movie", target_b,
        "COMPLETO")
    # A fonte do painel A não atende pedido do painel B.
    assert out["result"] == "waiting"
    assert target_b.inserted == []
    assert pedidos.list_sources(panel_b) == []
    assert len(pedidos.list_requests(panel_a)) == 0
    assert len(pedidos.list_requests(panel_b)) == 1


def test_fonte_fora_do_ar_mantem_indice_anterior():
    panel_id = make_panel()
    source, _ = add_indexed_source(panel_id)

    def boom(_url):
        raise RuntimeError(
            "falha http://fonte1.exemplo/get.php?"
            "username=segredo&password=segredo")

    result = pedidos.refresh_source(panel_id, source["id"],
                                    fetch=boom)
    assert result["ok"] is False
    assert "segredo" not in result["last_error"]
    # Índice anterior continua atendendo pedidos.
    target = FakeTarget()
    out = pedidos.handle_public_request(
        panel_id, "Duna Parte Dois (2024)", "movie", target,
        "COMPLETO")
    assert out["result"] == "added"


def test_fonte_nao_expoe_link():
    panel_id = make_panel()
    source = pedidos.add_source(
        panel_id,
        "http://fonte1.exemplo/get.php?username=u&password=p")
    assert "password" not in str(source)
    assert "get.php" not in str(source)
    assert source["host"] == "fonte1.exemplo"
    listed = pedidos.list_sources(panel_id)
    assert "password" not in str(listed)


def test_tela_e_pagina_publica_no_codigo():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    index = (root / "app/static/panel/index.html").read_text()
    app_js = (root / "app/static/panel/app.js").read_text()
    page = (root / "app/static/panel/pedidos.html").read_text()
    assert 'data-view="pedidos"' in index
    assert "app.js?v=20261215-pedidos" in index
    assert "vPedidos" in app_js
    assert "Atualizar fontes agora" in app_js
    assert "/pedidos/buscar" in page
    assert "website" in page  # honeypot


def test_pagina_publica_ligada_desligada_e_honeypot():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.tenant_db import TenantDB

    models.init_db()
    code = "pedpub" + secrets.token_hex(3)
    with models.session() as s:
        panel = models.Panel(
            code=code, status="active",
            expires_at=datetime.utcnow() + timedelta(days=365))
        s.add(panel)
        s.commit()
        panel_id = panel.id
    host = {"X-Alpsync-Host": f"{code}.alpsync.xyz"}
    client = TestClient(app)
    # Desligada: responde educada, sem formulário.
    r = client.get("/pedidos", headers=host)
    assert r.status_code == 200
    assert "indisponível" in r.text
    assert "pedido-form" not in r.text
    r = client.post("/pedidos/buscar", headers=host,
                    json={"title": "Duna", "kind": "movie"})
    assert r.status_code == 403
    # Tela do dono exige login.
    r = client.get("/api/tools/requests", headers=host)
    assert r.status_code in (401, 403)
    # Ligada: formulário aparece; honeypot barra robô; sem XUI
    # conectado não insere em lugar nenhum (503 educado).
    pedidos.save_config(TenantDB(panel_id), {
        "enabled": True, "auto_time": "05:30", "bouquet": ""})
    r = client.get("/pedidos", headers=host)
    assert r.status_code == 200
    assert "pedido-form" in r.text
    r = client.post("/pedidos/buscar", headers=host, json={
        "title": "Duna Parte Dois", "kind": "movie",
        "website": "http://spam.exemplo"})
    assert r.status_code == 400
    r = client.post("/pedidos/buscar", headers=host, json={
        "title": "Duna Parte Dois", "kind": "movie"})
    assert r.status_code == 503
    assert pedidos.list_requests(panel_id) == []
