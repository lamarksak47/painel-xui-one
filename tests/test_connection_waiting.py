"""Tela Conexão "aguardando conexão" (pedido do Alan 2026-12-14,
comparando com o concorrente): ao gerar o código, a página
consulta GET /api/connection/code/status a cada poucos segundos
e, quando o cliente roda o comando no SSH, mostra conectado
sozinha, sem refresh manual.

Cobre: waiting logo após gerar (com contagem), connected depois
do redeem (com usuário novo e sem credencial no payload),
expired quando passa da validade sem usar, código de outro
painel = unknown (isolamento) e 401 sem login. Nada aqui toca
máquina real.
"""
import secrets
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models
from app.main import app
from app.tenant_db import utcnow_dt
from test_cover_logo import _host, _make_panel
from test_cover_ssh_key import _generate, _redeem


def _panel(prefix="aguarda"):
    models.init_db()
    code = f"{prefix}-" + secrets.token_hex(3)
    panel, client = _make_panel(code)
    return panel, code, client


def _status(client, panel_code, connect_code):
    return client.get(
        f"/api/connection/code/status?code={connect_code}",
        headers=_host(panel_code))


def test_aguardando_depois_conectado():
    panel, code, client = _panel()
    gen = _generate(client, code)
    assert gen["seconds_remaining"] == 600

    r = _status(client, code, gen["code"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "waiting"
    assert 0 < body["seconds_remaining"] <= 600
    assert "connection" not in body

    # Cliente roda o comando no SSH: redeem acontece fora da tela.
    r = _redeem(gen["code"], username="alpsync_novo",
                password="senha-nova")
    assert r.status_code == 200, r.text

    r = _status(client, code, gen["code"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "connected"
    assert body["connection"]["username"] == "alpsync_novo"
    assert body["connection"]["has_password"] is True
    assert body["connection"]["cover_access"]["mode"] == "automatica"
    # Nenhuma credencial no payload da consulta.
    assert "senha-nova" not in r.text
    assert "password_enc" not in r.text


def test_codigo_expirado():
    panel, code, client = _panel("expira")
    gen = _generate(client, code)
    with models.session() as s:
        row = s.get(models.ConnectCode, gen["code"])
        row.expires_at = utcnow_dt() - timedelta(minutes=1)
        s.commit()
    r = _status(client, code, gen["code"])
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "expired"
    assert r.json()["seconds_remaining"] == 0


def test_isolamento_e_sem_login():
    panel, code, client = _panel("dono")
    other_panel, other_code, other_client = _panel("outro")
    gen = _generate(client, code)

    # Código de outro painel: unknown, sem vazar estado nem dados.
    r = _status(other_client, other_code, gen["code"])
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "unknown"
    assert "connection" not in r.json()

    # Código inexistente também é unknown.
    r = _status(client, code, "NAOEXISTE123")
    assert r.json()["state"] == "unknown"

    # Sem login: 401.
    anon = TestClient(app)
    r = anon.get(
        f"/api/connection/code/status?code={gen['code']}",
        headers=_host(code))
    assert r.status_code == 401, r.text
