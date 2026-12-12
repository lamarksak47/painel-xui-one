"""Fase 1 — testes locais obrigatórios + isolamento reforçado."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import models, scheduler, services
from app.main import app
from app.tenant_db import TenantDB, utcnow_dt

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}
ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}


def panel_host(code):
    return {"X-Alpsync-Host": f"{code}.alpsync.xyz"}


@pytest.fixture(scope="module")
def ctx():
    models.init_db()
    services.ensure_admin()
    admin = TestClient(app)
    r = admin.post("/api/admin/login", headers=ADMIN,
                   json={"username": "admin",
                         "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    # plano criado no admin (teste 4 usa este mesmo plano)
    r = admin.post("/api/admin/plans", headers=ADMIN,
                   json={"name": "Mensal Teste", "price": 49.90,
                         "period_days": 30, "active": True})
    assert r.status_code == 200, r.text
    plan = r.json()["plan"]
    return {"admin": admin, "plan": plan}


def make_client(ctx, name, email, cpf):
    client = TestClient(app)
    r = client.post("/api/account/register", headers=ROOT, json={
        "name": name, "email": email, "cpf": cpf,
        "whatsapp": "(11) 99999-0000", "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    r = client.post("/api/account/login", headers=ROOT,
                    json={"email": email, "password": "senha-cliente-1"})
    assert r.status_code == 200, r.text
    r = client.post("/api/account/purchases", headers=ROOT,
                    json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text
    payment = r.json()["payment"]
    assert payment["status"] == "pending"
    r = ctx["admin"].post(f"/api/admin/payments/{payment['id']}/confirm",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    data = r.json()
    return client, payment, data


def test_1_cadastro_compra_ativacao(ctx):
    client, payment, data = make_client(
        ctx, "Cliente Um", "um@teste.com", "529.982.247-25")
    panel = data["panel"]
    assert panel["code"] and panel["code"] not in ("admin", "www")
    assert panel["url"] == f"https://{panel['code']}.alpsync.xyz"
    assert panel["status"] == "active"
    assert data["panel_username"] == "admin"
    assert data["panel_temp_password"]
    # vencimento ~30 dias
    from datetime import datetime
    exp = datetime.fromisoformat(panel["expires_at"])
    assert timedelta(days=29) < exp - utcnow_dt() < timedelta(days=31)
    # área do cliente lista o painel
    me = client.get("/api/account/me", headers=ROOT).json()
    assert [p["code"] for p in me["panels"]] == [panel["code"]]
    assert me["payments"][0]["status"] == "paid"
    # login próprio do painel com a senha temporária
    pc = TestClient(app)
    r = pc.post("/api/auth/login", headers=panel_host(panel["code"]),
                json={"username": "admin",
                      "password": data["panel_temp_password"]})
    assert r.status_code == 200, r.text
    me2 = pc.get("/api/auth/me", headers=panel_host(panel["code"])).json()
    assert me2["panel"]["code"] == panel["code"]
    # confirmar de novo não cria outro painel (idempotente)
    r = ctx["admin"].post(f"/api/admin/payments/{payment['id']}/confirm",
                          headers=ADMIN)
    assert r.json()["already_paid"] is True
    me = client.get("/api/account/me", headers=ROOT).json()
    assert len(me["panels"]) == 1
    ctx["client1"] = client
    ctx["panel1"] = panel
    ctx["panel1_client"] = pc


def test_2_isolamento_entre_paineis(ctx):
    client2, _pay, data2 = make_client(
        ctx, "Cliente Dois", "dois@teste.com", "111.444.777-35")
    panel1, panel2 = ctx["panel1"], data2["panel"]
    assert panel1["code"] != panel2["code"]
    pc1 = ctx["panel1_client"]
    pc2 = TestClient(app)
    r = pc2.post("/api/auth/login", headers=panel_host(panel2["code"]),
                 json={"username": "admin",
                       "password": data2["panel_temp_password"]})
    assert r.status_code == 200, r.text

    # config de sincronia só no painel 1
    r = pc1.post("/api/sync/config", headers=panel_host(panel1["code"]),
                 json={"kind": "movie", "url": "http://lista.exemplo/x",
                       "bouquet": "FILMES-DO-UM", "selected": ["Drama"],
                       "mappings": {"Drama": "Drama"}})
    assert r.status_code == 200, r.text
    cfg2 = pc2.get("/api/sync/config?kind=movie",
                   headers=panel_host(panel2["code"])).json()
    assert cfg2["config"] is None

    # conexão XUI só no painel 1
    r = pc1.post("/api/connection/save", headers=panel_host(panel1["code"]),
                 json={"host": "192.0.2.10", "port": 3306, "database": "xui",
                       "username": "alpsync_x", "password": "segredo-teste"})
    assert r.status_code == 200, r.text
    conn2 = pc2.get("/api/connection",
                    headers=panel_host(panel2["code"])).json()
    assert not conn2["host"] and not conn2["has_password"]

    # job + log do painel 1 invisíveis no painel 2
    db1 = TenantDB(panel1["id"])
    db1.save_job("sync-movie-teste1", "movie", "FILMES-DO-UM", "done",
                 {"status": "done", "inserted": 3})
    db1.log("log secreto do cliente um")
    r = pc2.get("/api/jobs/sync-movie-teste1",
                headers=panel_host(panel2["code"]))
    assert r.status_code == 404
    logs2 = pc2.get("/api/logs", headers=panel_host(panel2["code"])).json()
    assert all("secreto" not in l["message"] for l in logs2["logs"])
    jobs2 = pc2.get("/api/jobs", headers=panel_host(panel2["code"])).json()
    assert jobs2["jobs"] == []

    # alvo local (staging) também isolado por painel
    from app.panel.m3u import M3UItem
    from app.panel.target import LocalTarget
    LocalTarget(db1).insert(M3UItem(name="Filme Um", url="http://x/1",
                                    group="Drama", kind="movie"))
    assert LocalTarget(db1).counts()["movie"] == 1
    assert LocalTarget(TenantDB(panel2["id"])).counts()["movie"] == 0

    # sessão do painel 1 não vale no painel 2
    r = pc1.get("/api/auth/me", headers=panel_host(panel2["code"]))
    assert r.status_code == 401

    ctx["client2"], ctx["panel2"], ctx["panel2_client"] = (
        client2, panel2, pc2)


def test_3_vencido_bloqueia_e_renovacao_estende(ctx):
    panel = ctx["panel2"]
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        row.expires_at = utcnow_dt() - timedelta(days=1)
        s.commit()
    pc = ctx["panel2_client"]
    r = pc.get("/", headers=panel_host(panel["code"]))
    assert r.status_code == 200 and "venceu" in r.text
    r = pc.get("/api/status", headers=panel_host(panel["code"]))
    assert r.status_code == 402
    # renovação: pedido na área do cliente + confirmação no admin
    r = ctx["client2"].post(
        f"/api/account/panels/{panel['id']}/renew", headers=ROOT,
        json={"plan_id": ctx["plan"]["id"]})
    assert r.status_code == 200, r.text
    pay = r.json()["payment"]
    r = ctx["admin"].post(f"/api/admin/payments/{pay['id']}/confirm",
                          headers=ADMIN)
    assert r.status_code == 200, r.text
    from datetime import datetime
    exp = datetime.fromisoformat(r.json()["panel"]["expires_at"])
    # vencido: o período conta da confirmação, não do vencimento antigo
    assert timedelta(days=29) < exp - utcnow_dt() < timedelta(days=31)
    r = pc.get("/", headers=panel_host(panel["code"]))
    assert "Painel XUI One" in r.text
    r = pc.get("/api/status", headers=panel_host(panel["code"]))
    assert r.status_code == 200


def test_4_plano_do_admin_aparece_no_site(ctx):
    site = TestClient(app)
    plans = site.get("/api/site/plans", headers=ROOT).json()["plans"]
    assert any(p["name"] == "Mensal Teste" and p["price_cents"] == 4990
               for p in plans)
    # plano inativo não aparece para novas compras
    r = ctx["admin"].post("/api/admin/plans", headers=ADMIN,
                          json={"name": "Plano Oculto", "price": 10,
                                "period_days": 7, "active": False})
    assert r.status_code == 200
    plans = site.get("/api/site/plans", headers=ROOT).json()["plans"]
    assert all(p["name"] != "Plano Oculto" for p in plans)


def test_5_roteamento_por_host(ctx):
    c = TestClient(app)
    r = c.get("/", headers=ROOT)
    assert r.status_code == 200 and "AlpSync" in r.text
    assert "Funcionalidades" in r.text
    r = c.get("/", headers=ADMIN)
    assert r.status_code == 200 and "Administrador" in r.text
    for panel in (ctx["panel1"], ctx["panel2"]):
        r = c.get("/", headers=panel_host(panel["code"]))
        assert r.status_code == 200 and "Painel XUI One" in r.text
    r = c.get("/", headers=panel_host("naoexiste123"))
    assert r.status_code == 404
    # APIs só respondem na sua frente
    assert c.get("/api/admin/dashboard", headers=ROOT).status_code == 404
    assert c.get("/api/account/me", headers=ADMIN).status_code == 404
    assert c.get("/api/status", headers=ROOT).status_code == 404
    assert c.get("/api/site/plans", headers=ADMIN).status_code == 404


def test_extra_codigo_conexao_identifica_painel(ctx):
    panel1, panel2 = ctx["panel1"], ctx["panel2"]
    pc1 = ctx["panel1_client"]
    r = pc1.post("/api/connection/code/generate",
                 headers=panel_host(panel1["code"]))
    assert r.status_code == 200, r.text
    code = r.json()["code"]
    assert panel1["code"] in r.json()["command"]
    # script resgata pela raiz: o código diz de quem é a conexão
    anon = TestClient(app)
    r = anon.post("/api/connection/code/redeem", headers=ROOT, json={
        "code": code, "host": "192.0.2.99", "port": 3306, "database": "xui",
        "username": "alpsync_auto", "password": "segredo-auto"})
    assert r.status_code == 200, r.text
    assert TenantDB(panel1["id"]).get_connection()["host"] == "192.0.2.99"
    assert not (TenantDB(panel2["id"]).get_connection() or {}).get("host")
    # uso único
    r = anon.post("/api/connection/code/redeem", headers=ROOT, json={
        "code": code, "host": "192.0.2.100", "username": "x",
        "password": "y"})
    assert r.status_code == 400


def test_extra_avisos_vencimento_sem_duplicar(ctx):
    panel = ctx["panel1"]
    with models.session() as s:
        row = s.get(models.Panel, panel["id"])
        row.expires_at = utcnow_dt() + timedelta(days=5)
        s.commit()
    scheduler.tick()
    scheduler.tick()  # segunda vez não duplica
    with models.session() as s:
        msgs = (s.query(models.MessageLog)
                .filter_by(panel_id=panel["id"], marco="warn_5").all())
        assert sorted(m.channel for m in msgs) == ["email", "whatsapp"]
        assert all(m.status == "queued" for m in msgs)
