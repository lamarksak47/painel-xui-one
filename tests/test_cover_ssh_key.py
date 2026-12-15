"""Acesso das capas pela chave exclusiva do painel.

Cobre: script de conexão automática idempotente (instala a
chave pública uma vez só, troca a linha ao rotacionar, sem
imprimir segredo), chave por painel isolada e reaproveitada ao
gerar código de novo, endpoint da chave pública só com código
válido, redeem registrando host/usuário/porta, teste de
publicação com mock (chave e manual), revogação detectada e
botão de revogar, manual continua funcionando e 401 sem login.
Nada aqui toca máquina real: script com curl/mysql falsos e
storage simulado.
"""
import os
import secrets
import stat
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import models, panel_api
from app.main import app
from app.panel import cover_logo, ssh_key
from app.tenant_db import TenantDB
from test_cover_logo import _host, _make_panel

ROOT = {"X-Alpsync-Host": "alpsync.xyz"}


def _panel(prefix="chave"):
    models.init_db()
    code = f"{prefix}-" + secrets.token_hex(3)
    panel, client = _make_panel(code)
    return panel, code, client


def _generate(client, code):
    r = client.post("/api/connection/code/generate",
                    headers=_host(code))
    assert r.status_code == 200, r.text
    return r.json()


def _redeem(code, **over):
    body = {"code": code, "host": "192.0.2.50", "port": 3306,
            "database": "xui", "username": "alpsync_auto",
            "password": "segredo-banco",
            "ssh_key_installed": True, "ssh_host": "192.0.2.50",
            "ssh_user": "root", "ssh_port": 2222}
    body.update(over)
    return TestClient(app).post(
        "/api/connection/code/redeem", headers=ROOT, json=body)


# ---------------- script idempotente ----------------
def test_script_instala_chave_uma_vez_so(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    pubkey = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTest"
              "Only1234567890 alpsync-capas-painel-teste")
    (bindir / "curl").write_text(
        "#!/bin/bash\n"
        "for a in \"$@\"; do\n"
        "  case \"$a\" in\n"
        "    *ifconfig.me*) echo 192.0.2.50; exit 0;;\n"
        f"    *public-key*) echo '{pubkey}'; exit 0;;\n"
        "    *redeem*) echo '{\"ok\":true}'; exit 0;;\n"
        "  esac\n"
        "done\n"
        "exit 0\n")
    (bindir / "mysql").write_text("#!/bin/bash\nexit 0\n")
    for name in ("curl", "mysql"):
        os.chmod(bindir / name, 0o755)
    env = {**os.environ,
           "PATH": f"{bindir}:{os.environ['PATH']}",
           "PANEL_URL": "https://painel-teste.alpsync.xyz",
           "ALPSYNC_AUTHORIZED_KEYS_HOME": str(home)}
    script = os.path.join(os.path.dirname(__file__), "..",
                          "scripts", "xui-connect.sh")
    auth = home / ".ssh" / "authorized_keys"
    for _ in range(2):  # rodar de novo não duplica
        r = subprocess.run(["bash", script, "CODIGO123"],
                           env=env, capture_output=True, text=True,
                           timeout=30)
        assert r.returncode == 0, r.stderr + r.stdout
        assert "segredo" not in r.stdout
        assert pubkey.split()[1] not in r.stdout  # não imprime a chave
    lines = [ln for ln in auth.read_text().splitlines() if ln.strip()]
    assert lines == [pubkey]
    assert stat.S_IMODE(os.stat(auth).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(home / ".ssh").st_mode) == 0o700

    # Cliente revogou removendo a linha: rodar de novo reinstala.
    auth.write_text("")
    r = subprocess.run(["bash", script, "CODIGO456"], env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr + r.stdout
    assert auth.read_text().splitlines() == [pubkey]


# ---------------- chave por painel / fluxo ----------------
def test_chave_isolada_reaproveitada_e_redeem_ativa():
    panel_a, code_a, ca = _panel("chave-a")
    panel_b, code_b, cb = _panel("chave-b")

    gen_a = _generate(ca, code_a)
    assert gen_a["ssh_key_status"] == "pending"
    db_a, db_b = TenantDB(panel_a["id"]), TenantDB(panel_b["id"])
    pub_a = db_a.get_setting("ssh_key_public")
    assert pub_a.endswith(f"alpsync-capas-{code_a}")
    # Privada guardada criptografada, nunca em texto puro.
    enc = db_a.get_setting("ssh_key_private_enc")
    assert enc and "PRIVATE KEY" not in enc
    # Painel B não ganhou chave nem acesso do A.
    assert not db_b.get_setting("ssh_key_public")
    st_b = cb.get("/api/sync/cover-logo?kind=movie",
                  headers=_host(code_b)).json()
    assert st_b["access"]["mode"] == "falta"

    # Chave pública só com código válido; não consome o código.
    anon = TestClient(app)
    r = anon.get("/api/connection/code/public-key",
                 params={"code": gen_a["code"]}, headers=ROOT)
    assert r.status_code == 200 and r.text.strip() == pub_a
    assert "PRIVATE" not in r.text
    assert anon.get("/api/connection/code/public-key",
                    params={"code": "INVALIDO1234"},
                    headers=ROOT).status_code == 400

    # Redeem (script rodou) ativa o acesso com host/usuário/porta.
    r = _redeem(gen_a["code"])
    assert r.status_code == 200, r.text
    assert r.json()["ssh_key_status"] == "active"
    st_a = ca.get("/api/sync/cover-logo?kind=movie",
                  headers=_host(code_a)).json()
    assert st_a["access"]["mode"] == "automatica"
    assert st_a["access"]["key"]["host"] == "192.0.2.50"
    assert st_a["access"]["key"]["port"] == 2222
    assert st_a["ssh_configured"] is True
    # Código usado não entrega mais a chave pública.
    assert anon.get("/api/connection/code/public-key",
                    params={"code": gen_a["code"]},
                    headers=ROOT).status_code == 400

    # Já conectado rodando de novo: mesma chave (sem duplicar na
    # máquina dele) e configuração da logo preservada.
    ca.post("/api/sync/cover-logo/config", headers=_host(code_a),
            json={"kind": "movie", "enabled": False,
                  "server_url": "http://192.0.2.50:8080",
                  "position": "top-left"})
    gen2 = _generate(ca, code_a)
    assert gen2["ssh_key_status"] == "active"
    assert db_a.get_setting("ssh_key_public") == pub_a
    assert _redeem(gen2["code"]).status_code == 200
    cfg = cover_logo.load_config(db_a)
    assert cfg["movie"]["position"] == "top-left"
    assert cfg["movie"]["server_url"] == "http://192.0.2.50:8080"

    # Chave do B é outra, exclusiva dele.
    _generate(cb, code_b)
    assert db_b.get_setting("ssh_key_public") != pub_a
    assert db_b.get_setting("ssh_key_public").endswith(
        f"alpsync-capas-{code_b}")


def test_sem_chave_instalada_fica_pendente():
    panel, code, client = _panel("chave-pend")
    gen = _generate(client, code)
    # Script antigo/falha na instalação: banco conecta, capas
    # ficam pendentes com aviso, sem quebrar nada.
    r = _redeem(gen["code"], ssh_key_installed=False)
    assert r.status_code == 200
    assert r.json()["ssh_key_status"] == "pending"
    st = client.get("/api/sync/cover-logo?kind=series",
                    headers=_host(code)).json()
    assert st["access"]["mode"] == "pendente"
    assert st["ssh_configured"] is False


# ---------------- teste de publicação ----------------
class _FakeStorage:
    calls = []
    fail_auth = False

    def __init__(self, host, port, user, password, server_url,
                 panel_code, token, private_key_pem=""):
        _FakeStorage.calls.append({
            "host": host, "port": port, "user": user,
            "password": password, "server_url": server_url,
            "private_key_pem": private_key_pem})

    def ensure_ready(self, example_jpeg=None):
        if _FakeStorage.fail_auth:
            raise cover_logo.CoverAuthError(
                "o servidor do cliente recusou a chave")
        _FakeStorage.example = example_jpeg
        return {"root": "/home/xui/www",
                "remote_dir": "/home/xui/www/alpsync-capas/x",
                "base_url": "http://192.0.2.50:8080/alpsync-capas/x",
                "example_url": ("http://192.0.2.50:8080/"
                                "alpsync-capas/x/exemplo.jpg")}

    def close(self):
        pass


@pytest.fixture()
def fake_storage(monkeypatch):
    _FakeStorage.calls = []
    _FakeStorage.fail_auth = False
    monkeypatch.setattr(panel_api.cover_logo, "SshCoverStorage",
                        _FakeStorage)
    return _FakeStorage


def test_publicacao_com_chave_e_revogacao_detectada(fake_storage):
    panel, code, client = _panel("chave-pub")
    gen = _generate(client, code)
    assert _redeem(gen["code"]).status_code == 200
    client.post("/api/sync/cover-logo/config",
                headers=_host(code),
                json={"kind": "movie", "enabled": False,
                      "server_url": "http://192.0.2.50:8080"})

    r = client.post("/api/sync/cover-logo/test",
                    headers=_host(code), json={"kind": "movie"})
    assert r.status_code == 200, r.text
    assert "chave da conexão automática" in r.json()["message"]
    # Link direto da imagem de exemplo, nunca link de pasta:
    # pasta sem índice dá 403 e confundia o cliente.
    assert r.json()["example_url"].endswith("/exemplo.jpg")
    assert "base_url" not in r.json()
    assert "remote_dir" not in r.json()
    assert "403" in r.json()["message"]
    assert fake_storage.example  # capa de exemplo foi gravada
    call = fake_storage.calls[-1]
    assert call["host"] == "192.0.2.50" and call["port"] == 2222
    assert call["password"] == ""  # sem senha SSH nenhuma
    assert "PRIVATE KEY" in call["private_key_pem"]
    assert call["private_key_pem"] not in r.text  # nunca exibida

    # Cliente removeu a chave da máquina dele: teste detecta,
    # marca revogado e avisa; sincronia não é afetada.
    fake_storage.fail_auth = True
    r = client.post("/api/sync/cover-logo/test",
                    headers=_host(code), json={"kind": "movie"})
    assert r.status_code == 400
    st = client.get("/api/sync/cover-logo?kind=movie",
                    headers=_host(code)).json()
    assert st["access"]["key"]["status"] == "revoked"
    assert st["access"]["mode"] == "pendente"

    # Botão revogar apaga a privada guardada.
    r = client.post("/api/connection/ssh-key/revoke",
                    headers=_host(code), json={})
    assert r.status_code == 200, r.text
    db = TenantDB(panel["id"])
    assert not db.get_setting("ssh_key_private_enc")
    assert not db.get_setting("ssh_key_public")
    assert r.json()["access"]["mode"] == "falta"


def test_manual_legado_funciona_ate_reconectar(fake_storage):
    """Quem já tinha SSH manual salvo (antes do campo sair da
    tela) continua funcionando; ao rodar a conexão automática
    e ativar a chave, a senha manual guardada é apagada."""
    from app import config
    from app.security import get_fernet
    panel, code, client = _panel("chave-manual")
    db = TenantDB(panel["id"])
    db.set_setting("ssh_host", "192.0.2.60")
    db.set_setting("ssh_user", "root")
    db.set_setting("ssh_port", "22")
    db.set_setting("ssh_password_enc", get_fernet(config.DATA_DIR)
                   .encrypt(b"senha-manual").decode())
    # Campo/endpoint de SSH manual não existem mais.
    r = client.post("/api/connection/ssh", headers=_host(code),
                    json={"host": "192.0.2.61", "password": "x"})
    assert r.status_code in (404, 405)
    client.post("/api/sync/cover-logo/config",
                headers=_host(code),
                json={"kind": "series", "enabled": False,
                      "server_url": "http://192.0.2.60:8080"})
    st = client.get("/api/sync/cover-logo?kind=series",
                    headers=_host(code)).json()
    assert st["access"]["mode"] == "manual"
    r = client.post("/api/sync/cover-logo/test",
                    headers=_host(code), json={"kind": "series"})
    assert r.status_code == 200, r.text
    assert "manual" in r.json()["message"].lower()
    call = fake_storage.calls[-1]
    assert call["password"] == "senha-manual"
    assert call["private_key_pem"] == ""

    # Reconectou pela chave: senha manual apagada, modo vira
    # automática e nenhuma senha SSH fica guardada.
    gen = _generate(client, code)
    assert _redeem(gen["code"]).status_code == 200
    assert not db.get_setting("ssh_password_enc")
    assert not db.get_setting("ssh_host")
    st = client.get("/api/sync/cover-logo?kind=series",
                    headers=_host(code)).json()
    assert st["access"]["mode"] == "automatica"


def test_sem_acesso_teste_avisa_sem_quebrar(fake_storage):
    _panel_obj, code, client = _panel("chave-sem")
    client.post("/api/sync/cover-logo/config",
                headers=_host(code),
                json={"kind": "movie", "enabled": False,
                      "server_url": "http://192.0.2.70:8080"})
    r = client.post("/api/sync/cover-logo/test",
                    headers=_host(code), json={"kind": "movie"})
    assert r.status_code == 400
    assert "conexão automática" in r.json()["detail"]
    assert fake_storage.calls == []  # nem tentou conectar


def test_endpoints_sem_login_401():
    _panel_obj, code, _client = _panel("chave-401")
    anon = TestClient(app)
    for method, path in [
            ("POST", "/api/sync/cover-logo/test"),
            ("POST", "/api/connection/ssh-key/revoke"),
            ("POST", "/api/connection/code/generate")]:
        r = anon.request(method, path, headers=_host(code),
                         json={"kind": "movie"})
        assert r.status_code == 401, (method, path, r.status_code)


def test_storage_recusa_de_chave_vira_erro_de_revogacao():
    import paramiko
    private_pem, public_line, _fp = ssh_key.generate_keypair(
        "painel-teste")
    assert public_line.endswith("alpsync-capas-painel-teste")
    assert ssh_key.load_private_key(private_pem).get_name() == \
        "ssh-ed25519"

    class _Client:
        def connect(self, *a, **kw):
            assert kw.get("pkey") is not None
            assert not kw.get("password")
            raise paramiko.AuthenticationException(
                "Authentication failed.")

        def close(self):
            pass

    storage = cover_logo.SshCoverStorage(
        "192.0.2.50", 22, "root", "",
        "http://192.0.2.50:8080", "painel-teste", "t" * 24,
        client_factory=_Client, private_key_pem=private_pem)
    with pytest.raises(cover_logo.CoverAuthError,
                       match="revogação"):
        storage.ensure_ready()
