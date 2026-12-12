"""Admin → Integrações: cada card salva somente a sua seção."""
import pytest
from fastapi.testclient import TestClient

from app import models, services
from app.main import app

ADMIN = {"X-Alpsync-Host": "admin.alpsync.xyz"}
ALL_KEYS = set().union(*services.SETTINGS_SECTIONS.values())


@pytest.fixture(scope="module")
def admin():
    models.init_db()
    services.ensure_admin()
    client = TestClient(app)
    r = client.post("/api/admin/login", headers=ADMIN,
                    json={"username": "admin",
                          "password": "senha-admin-teste"})
    assert r.status_code == 200, r.text
    return client


def save(admin, section, settings, expected=200):
    r = admin.put("/api/admin/settings", headers=ADMIN,
                  json={"section": section, "settings": settings})
    assert r.status_code == expected, r.text
    return r


def settings(admin):
    r = admin.get("/api/admin/settings", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


@pytest.fixture()
def seeded(admin):
    # Preserva qualquer configuração deixada por outra suíte e
    # restaura no fim; durante o teste parte de valores conhecidos.
    with models.session() as s:
        snapshot = {
            row.key: (row.value, row.value_enc)
            for row in s.query(models.SystemSetting)
            .filter(models.SystemSetting.key.in_(ALL_KEYS)).all()}
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.in_(ALL_KEYS))
         .delete(synchronize_session=False))
        s.commit()
    save(admin, "mercadopago", {
        "mercadopago_access_token": "token-antigo-1234",
        "mercadopago_public_key": "publica-antiga-5678",
        "mercadopago_force_pix_only": "1",
        "mercadopago_webhook_secret": "webhook-antigo-9012",
        "mercadopago_pix_expiration_minutes": "30"})
    save(admin, "evolution", {
        "evolution_url": "http://evolution-antiga:8080",
        "evolution_instance": "instancia-antiga",
        "evolution_api_key": "chave-evolution-antiga-3456",
        "whatsapp_enabled": "1",
        "evolution_send_delay_seconds": "2",
        "evolution_daily_limit": "200"})
    save(admin, "whatsapp_messages", {
        "whatsapp_templates": {
            "welcome": "Boas-vindas antigas {primeiro_nome}",
            "renewed": "Renovação antiga {primeiro_nome}"},
        "warning_schedule": {"5": True, "3": False}})
    save(admin, "email", {
        "email_enabled": "1",
        "smtp_host": "smtp-antigo.exemplo.com",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "smtp_user": "usuario-antigo",
        "smtp_password": "senha-smtp-antiga-7890",
        "smtp_from_name": "AlpSync Antigo",
        "smtp_from": "antigo@alpsync.xyz"})
    save(admin, "email_templates", {
        "email_templates": {
            "welcome": {"subject": "Assunto antigo",
                        "body": "Corpo antigo {primeiro_nome}"},
            "account_confirmation": {
                "subject": "Confirmação antiga",
                "body": "Confirme {link_confirmacao}"}}})
    save(admin, "support", {
        "support_whatsapp": "5511999990000",
        "support_email": "suporte-antigo@alpsync.xyz"})
    yield
    with models.session() as s:
        (s.query(models.SystemSetting)
         .filter(models.SystemSetting.key.in_(ALL_KEYS))
         .delete(synchronize_session=False))
        for key, (value, value_enc) in snapshot.items():
            s.add(models.SystemSetting(
                key=key, value=value, value_enc=value_enc))
        s.commit()


def assert_other_sections_unchanged(admin, changed):
    current = settings(admin)
    if changed != "mercadopago":
        assert services.get_secret_setting(
            "mercadopago_access_token") == "token-antigo-1234"
        assert current["mercadopago_pix_expiration_minutes"] == "30"
    if changed != "evolution":
        assert current["evolution_url"] == \
            "http://evolution-antiga:8080"
        assert current["evolution_instance"] == "instancia-antiga"
        assert services.get_secret_setting(
            "evolution_api_key") == "chave-evolution-antiga-3456"
    if changed != "whatsapp_messages":
        assert current["whatsapp_templates"]["welcome"] == \
            "Boas-vindas antigas {primeiro_nome}"
        assert current["warning_schedule"] == {"5": True, "3": False}
    if changed != "email":
        assert current["smtp_host"] == "smtp-antigo.exemplo.com"
        assert services.get_secret_setting(
            "smtp_password") == "senha-smtp-antiga-7890"
    if changed != "email_templates":
        assert current["email_templates"]["welcome"] == {
            "subject": "Assunto antigo",
            "body": "Corpo antigo {primeiro_nome}"}
    if changed != "support":
        assert current["support_whatsapp"] == "5511999990000"
        assert current["support_email"] == \
            "suporte-antigo@alpsync.xyz"
    return current


def test_salvar_mercadopago_nao_mexe_nas_outras_secoes(admin, seeded):
    save(admin, "mercadopago", {
        "mercadopago_access_token": "",
        "mercadopago_public_key": "",
        "mercadopago_force_pix_only": "0",
        "mercadopago_webhook_secret": "",
        "mercadopago_pix_expiration_minutes": "45"})
    current = assert_other_sections_unchanged(admin, "mercadopago")
    assert current["mercadopago_force_pix_only"] == "0"
    assert current["mercadopago_pix_expiration_minutes"] == "45"
    # Segredos em branco mantêm os valores salvos.
    assert services.get_secret_setting(
        "mercadopago_access_token") == "token-antigo-1234"
    assert services.get_secret_setting(
        "mercadopago_public_key") == "publica-antiga-5678"
    assert services.get_secret_setting(
        "mercadopago_webhook_secret") == "webhook-antigo-9012"


def test_salvar_evolution_nao_mexe_nas_outras_secoes(admin, seeded):
    save(admin, "evolution", {
        "evolution_url": "http://evolution-nova:8080",
        "evolution_instance": "instancia-nova",
        "evolution_api_key": "",
        "whatsapp_enabled": "0",
        "evolution_send_delay_seconds": "7",
        "evolution_daily_limit": "90"})
    current = assert_other_sections_unchanged(admin, "evolution")
    assert current["evolution_url"] == "http://evolution-nova:8080"
    assert current["evolution_instance"] == "instancia-nova"
    assert current["whatsapp_enabled"] == "0"
    assert current["evolution_send_delay_seconds"] == "7"
    assert current["evolution_daily_limit"] == "90"
    assert services.get_secret_setting(
        "evolution_api_key") == "chave-evolution-antiga-3456"


def test_salvar_mensagens_whatsapp_nao_mexe_nas_outras(admin, seeded):
    save(admin, "whatsapp_messages", {
        "whatsapp_templates": {
            "welcome": "Boas-vindas novas {primeiro_nome}"},
        "warning_schedule": {"5": False}})
    current = assert_other_sections_unchanged(
        admin, "whatsapp_messages")
    assert current["whatsapp_templates"]["welcome"] == \
        "Boas-vindas novas {primeiro_nome}"
    # Payload parcial não apaga os outros modelos nem marcos.
    assert current["whatsapp_templates"]["renewed"] == \
        "Renovação antiga {primeiro_nome}"
    assert current["warning_schedule"] == {"5": False, "3": False}


def test_salvar_email_nao_mexe_nas_outras_secoes(admin, seeded):
    save(admin, "email", {
        "email_enabled": "0",
        "smtp_host": "smtp-novo.exemplo.com",
        "smtp_port": "465",
        "smtp_security": "ssl",
        "smtp_user": "usuario-novo",
        "smtp_password": "",
        "smtp_from_name": "AlpSync Novo",
        "smtp_from": "novo@alpsync.xyz"})
    current = assert_other_sections_unchanged(admin, "email")
    assert current["email_enabled"] == "0"
    assert current["smtp_host"] == "smtp-novo.exemplo.com"
    assert current["smtp_port"] == "465"
    assert services.get_secret_setting(
        "smtp_password") == "senha-smtp-antiga-7890"


def test_salvar_modelos_email_nao_mexe_nas_outras(admin, seeded):
    save(admin, "email_templates", {
        "email_templates": {
            "welcome": {"subject": "Assunto novo",
                        "body": "Corpo novo {primeiro_nome}"}}})
    current = assert_other_sections_unchanged(
        admin, "email_templates")
    assert current["email_templates"]["welcome"] == {
        "subject": "Assunto novo", "body": "Corpo novo {primeiro_nome}"}
    assert current["email_templates"]["account_confirmation"] == {
        "subject": "Confirmação antiga",
        "body": "Confirme {link_confirmacao}"}


def test_salvar_suporte_nao_mexe_nas_outras_secoes(admin, seeded):
    save(admin, "support", {
        "support_whatsapp": "5511888880000",
        "support_email": "suporte-novo@alpsync.xyz"})
    current = assert_other_sections_unchanged(admin, "support")
    assert current["support_whatsapp"] == "5511888880000"
    assert current["support_email"] == "suporte-novo@alpsync.xyz"


def test_payload_de_outra_secao_e_recusado_sem_alterar(admin, seeded):
    r = save(admin, "mercadopago", {
        "mercadopago_pix_expiration_minutes": "99",
        "support_email": "invasor@alpsync.xyz"}, expected=400)
    assert "outra seção" in r.json()["detail"]
    current = assert_other_sections_unchanged(admin, "")
    assert current["mercadopago_pix_expiration_minutes"] == "30"

    save(admin, "secao-inexistente",
         {"support_email": "x@alpsync.xyz"}, expected=400)
    assert_other_sections_unchanged(admin, "")
