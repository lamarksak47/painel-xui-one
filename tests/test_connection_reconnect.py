"""Reconectar painel já conectado não quebra a credencial do banco.

Caso real 2026-12-14: Alan rodou a conexão automática de novo
(para ganhar a chave das capas) com a tela Conexão aberta. O
script criou usuário+senha novos e o painel guardou o par novo,
com a chave das capas ativa. Mas o formulário aberto ainda
mostrava o usuário antigo com a senha em branco; salvar esse
formulário voltava o usuário antigo mantendo a senha nova
(save em branco = manter senha guardada) -> "acesso negado"
para o usuário antigo, contadores zerados, chave ativa.

Cobre: redeem de novo troca usuário+senha juntos e ativa a
chave; salvar formulário antigo com senha em branco é recusado
sem tocar na conexão nova; testar formulário antigo avisa para
recarregar em vez de "acesso negado" confuso; redeem
incompleto não consome o código nem sobrescreve conexão boa;
salvar com os mesmos dados e senha em branco continua valendo.
Nada aqui toca máquina real.
"""
import secrets

from fastapi.testclient import TestClient

from app import models
from app.main import app
from app.security import get_fernet
from app import config
from app.tenant_db import TenantDB
from test_cover_logo import _host, _make_panel
from test_cover_ssh_key import _generate, _redeem


def _connected_panel():
    models.init_db()
    code = "reconn-" + secrets.token_hex(3)
    panel, client = _make_panel(code)
    # Conexão antiga já funcionando (usuário da 1ª automática).
    r = client.post("/api/connection/save", headers=_host(code), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_antigo", "password": "senha-antiga"})
    assert r.status_code == 200, r.text
    return panel, code, client


def _stored_password(panel_id):
    conn = TenantDB(panel_id).get_connection()
    return get_fernet(config.DATA_DIR).decrypt(
        conn["password_enc"].encode()).decode()


def test_reconectar_e_salvar_formulario_antigo_nao_quebra():
    panel, code, client = _connected_panel()
    db = TenantDB(panel["id"])

    # Rodar a conexão automática de novo: usuário+senha novos
    # juntos, chave das capas ativa, configurações preservadas.
    gen = _generate(client, code)
    r = _redeem(gen["code"], username="alpsync_novo",
                password="senha-nova")
    assert r.status_code == 200, r.text
    assert r.json()["ssh_key_status"] == "active"
    conn = db.get_connection()
    assert conn["username"] == "alpsync_novo"
    assert _stored_password(panel["id"]) == "senha-nova"

    # Formulário antigo (tela aberta antes) salvo com senha em
    # branco: recusado, conexão nova intacta.
    r = client.post("/api/connection/save", headers=_host(code), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_antigo", "password": ""})
    assert r.status_code == 409, r.text
    assert "Recarregue" in r.json()["detail"]
    conn = db.get_connection()
    assert conn["username"] == "alpsync_novo"
    assert _stored_password(panel["id"]) == "senha-nova"

    # Testar o formulário antigo: aviso claro, sem tentar o par
    # usuário antigo + senha nova no banco.
    r = client.post("/api/connection/test", headers=_host(code), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_antigo", "password": ""})
    assert r.status_code == 409, r.text
    assert "Recarregue" in r.json()["detail"]

    # Salvar com os dados atuais e senha em branco segue valendo
    # (mantém a senha guardada do mesmo usuário).
    r = client.post("/api/connection/save", headers=_host(code), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_novo", "password": ""})
    assert r.status_code == 200, r.text
    assert _stored_password(panel["id"]) == "senha-nova"

    # Trocar o usuário digitando a senha continua permitido.
    r = client.post("/api/connection/save", headers=_host(code), json={
        "host": "192.0.2.50", "port": 3306, "database": "xui",
        "username": "alpsync_manual", "password": "senha-manual"})
    assert r.status_code == 200, r.text
    assert db.get_connection()["username"] == "alpsync_manual"
    assert _stored_password(panel["id"]) == "senha-manual"


def test_redeem_incompleto_nao_queima_codigo_nem_conexao():
    panel, code, client = _connected_panel()
    db = TenantDB(panel["id"])
    gen = _generate(client, code)

    r = _redeem(gen["code"], username="alpsync_novo", password="")
    assert r.status_code == 400, r.text
    # Conexão boa intacta e código ainda utilizável.
    assert db.get_connection()["username"] == "alpsync_antigo"
    assert _stored_password(panel["id"]) == "senha-antiga"
    r = _redeem(gen["code"], username="alpsync_novo",
                password="senha-nova")
    assert r.status_code == 200, r.text
    assert db.get_connection()["username"] == "alpsync_novo"
    assert _stored_password(panel["id"]) == "senha-nova"
