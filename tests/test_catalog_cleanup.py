"""Faxina do catálogo.

Cobre: duplicado provável sem confundir Full HD x 4K x cinema
(inclusive qualidade só na categoria), versões informativas,
sem capa/capa quebrada/sem sinopse/sem nota/sem ano, ignorados
não reaparecem, exclusão só dos selecionados, isolamento entre
painéis e catálogo limpo.
"""
import secrets
from datetime import datetime

import pytest

from app import models
from app.panel import catalog_cleanup as faxina
from app.tenant_db import TenantDB


@pytest.fixture()
def panels():
    models.init_db()
    ids = []
    with models.session() as s:
        for _ in range(2):
            panel = models.Panel(
                code="faxina-" + secrets.token_hex(4), status="active",
                expires_at=datetime(2030, 1, 1))
            s.add(panel)
            s.commit()
            ids.append(panel.id)
    return ids


def _movie(cid, name, category="FILMES | AÇÃO", cover="http://img.exemplo.com/c.jpg",
           plot="Sinopse.", rating=7.5, year=2024, tmdb_id=100):
    return {"kind": "movie", "id": cid, "name": name,
            "category": category, "cover": cover, "plot": plot,
            "rating": rating, "year": year, "tmdb_id": tmdb_id,
            "episode_ids": [], "episodes": 0}


class FakeTarget:
    kind = "local"

    def __init__(self, items, db=None):
        self.items = items
        self.db = db

    def catalog_items(self):
        return [dict(it) for it in self.items]


def test_fullhd_4k_cinema_nao_e_duplicidade():
    items = [
        _movie(1, "Filme X (2024) Full HD", category="FILMES | FULL HD"),
        _movie(2, "Filme X (2024) 4K", category="FILMES | 4K"),
        _movie(3, "Filme X (2024)", category="FILMES | CINEMA"),
        # Qualidade só na categoria, nome limpo:
        _movie(4, "Filme Y (2023)", category="FILMES | 4K",
               tmdb_id=200, year=2023),
        _movie(5, "Filme Y (2023)", category="FILMES | FULL HD",
               tmdb_id=200, year=2023),
    ]
    findings, versions = faxina.analyze(items)
    assert findings == []          # nada apontado, catálogo "limpo"
    assert len(versions) == 2      # versões só informativas
    assert {tuple(v["qualities"]) for v in versions} == {
        ("4K", "Cinema", "Full HD"), ("4K", "Full HD")}


def test_duplicado_provavel_mesma_qualidade():
    items = [
        _movie(1, "Filme X (2024) 4K", category="FILMES | 4K"),
        _movie(2, "Filme X 4K", category="FILMES | AÇÃO 4K"),
        _movie(3, "Filme X (2024) Full HD", category="FILMES | FULL HD"),
        # Mesmo título, ano diferente: não é duplicado.
        _movie(4, "Filme X (2020) 4K", category="FILMES | 4K",
               year=2020, tmdb_id=999),
    ]
    findings, versions = faxina.analyze(items)
    dup = {f["key"] for f in findings if "duplicado" in f["reasons"]}
    assert dup == {"movie:1", "movie:2"}
    f1 = next(f for f in findings if f["key"] == "movie:1")
    assert f1["quality"] == "4K" and f1["duplicate_group"]["count"] == 2


def test_motivos_sem_capa_quebrada_sinopse_nota_ano():
    items = [
        _movie(1, "Sem Capa", cover="", tmdb_id=1),
        _movie(2, "Capa Quebrada", cover="http://img.exemplo.com/404.jpg",
               tmdb_id=2),
        _movie(3, "Sem Sinopse", plot="", tmdb_id=3),
        _movie(4, "Sem Nota", rating=0, tmdb_id=4),
        _movie(5, "Sem Ano", year=0, tmdb_id=5),
        _movie(6, "Completo (2024)", tmdb_id=6),
    ]
    findings, _ = faxina.analyze(
        items, broken_covers={"http://img.exemplo.com/404.jpg"})
    by_key = {f["key"]: f["reasons"] for f in findings}
    assert by_key["movie:1"] == ["sem_capa"]
    assert by_key["movie:2"] == ["capa_quebrada"]
    assert by_key["movie:3"] == ["sem_sinopse"]
    assert by_key["movie:4"] == ["sem_nota"]
    assert by_key["movie:5"] == ["sem_ano"]
    assert "movie:6" not in by_key


def test_capa_so_condena_404_nao_timeout():
    items = [_movie(1, "A", cover="http://img.exemplo.com/a.jpg"),
             _movie(2, "B", cover="http://img.exemplo.com/b.jpg"),
             _movie(3, "C", cover="http://img.exemplo.com/c.jpg")]

    def probe(url):
        if url.endswith("a.jpg"):
            return {"status": "morto", "detail": "HTTP 404"}
        if url.endswith("b.jpg"):
            return {"status": "lento", "detail": "timeout"}
        return {"status": "erro", "detail": "HTTP 403"}

    broken = faxina.check_covers(items, probe=probe)
    assert broken == {"http://img.exemplo.com/a.jpg"}


def test_ignorados_nao_reaparecem_e_isolamento(panels):
    a, b = panels
    db_a, db_b = TenantDB(a), TenantDB(b)
    items = [_movie(1, "Sem Capa", cover="", tmdb_id=1),
             _movie(2, "Outro Sem Capa", cover="", tmdb_id=2)]
    target = FakeTarget(items)
    r = faxina.run_scan(db_a, target, probe=lambda url: {"status": "ok"})
    assert r["findings_total"] == 2
    faxina.ignore_items(db_a, [{"key": "movie:1", "name": "Sem Capa"}])
    r = faxina.run_scan(db_a, target, probe=lambda url: {"status": "ok"})
    assert [f["key"] for f in r["findings"]] == ["movie:2"]
    assert r["ignored_total"] == 1
    # Painel B não herda o ignorado nem a varredura do A.
    assert faxina.load_ignored(db_b) == {}
    assert faxina.load_last_scan(db_b) is None
    r_b = faxina.run_scan(db_b, target, probe=lambda url: {"status": "ok"})
    assert r_b["findings_total"] == 2
    # Restaurar traz de volta.
    faxina.restore_ignored(db_a)
    r = faxina.run_scan(db_a, target, probe=lambda url: {"status": "ok"})
    assert r["findings_total"] == 2


def test_catalogo_limpo(panels):
    db = TenantDB(panels[0])
    target = FakeTarget([_movie(1, "Completo (2024)")])
    r = faxina.run_scan(db, target, probe=lambda url: {"status": "ok"})
    assert r["clean"] is True and r["findings"] == []
    assert r["total_items"] == 1


def test_exclusao_so_dos_selecionados_local(panels):
    """Exclusão no alvo local de teste (staging): só sai o
    selecionado; o resto do catálogo fica intacto."""
    db = TenantDB(panels[0])
    conn = db.conn
    with conn:
        for cid, name in ((1, "Apagar"), (2, "Manter"), (3, "Manter 2")):
            conn.execute(
                "INSERT INTO staging_streams"
                "(id,type,category,name,icon,source_json,epg_id,series,"
                "season,episode) VALUES(?,2,'FILMES',?,'','[]','','',0,0)",
                (cid, name))

    class LocalFake:
        kind = "local"

        def __init__(self, db):
            self.db = db

        def catalog_items(self):
            return [_movie(1, "Apagar"), _movie(2, "Manter"),
                    _movie(3, "Manter 2")]

    r = faxina.delete_selected(db, LocalFake(db), ["movie:1", "movie:99"])
    assert r["deleted"] == 1 and r["missing"] == 1
    rows = conn.execute(
        "SELECT id FROM staging_streams ORDER BY id").fetchall()
    assert [row["id"] for row in rows] == [2, 3]
    with pytest.raises(ValueError):
        faxina.delete_selected(db, LocalFake(db), [])
