"""Dados pessoais criptografados em repouso + índice cego."""
import sqlite3

from app import config, models, services

models.init_db()


def _raw(sql, args=()):
    path = config.DATABASE_URL.replace("sqlite:///", "")
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def test_cadastro_grava_cifrado_e_busca_por_indice_cego():
    acc = services.create_account(
        "Cliente Sigilo Teste", "sigilo@teste.com", "746.971.314-01",
        "11987654321", "senha-forte-123")
    rows = _raw("SELECT name, email, cpf, whatsapp, email_bidx, cpf_bidx "
                "FROM accounts WHERE id=?", (acc.id,))
    name, email, cpf, whatsapp, eb, cb = rows[0]
    for value in (name, email, cpf, whatsapp):
        assert value.startswith("gAAAA"), value
    assert "sigilo@teste.com" not in str(rows)
    assert "74697131401" not in str(rows)
    assert eb and cb and "sigilo" not in eb
    # leitura transparente
    with models.session() as s:
        got = s.get(models.Account, acc.id)
        assert got.email == "sigilo@teste.com"
        assert got.cpf == "74697131401"
        assert got.name == "Cliente Sigilo Teste"
    # duplicidade por e-mail e CPF continua barrada
    for email2, cpf2 in (("sigilo@teste.com", "390.533.447-05"),
                         ("outro@teste.com", "746.971.314-01")):
        try:
            services.create_account("Outro Cliente", email2, cpf2,
                                    "11987654322", "senha-forte-123")
            raise AssertionError("duplicidade não barrada")
        except services.ServiceError:
            pass
    # destino da mensagem de confirmação também cifrado
    dests = _raw("SELECT destination FROM message_log "
                 "WHERE account_id=?", (acc.id,))
    assert dests and all(d[0].startswith("gAAAA") for d in dests)


def test_migracao_cifra_dado_antigo():
    path = config.DATABASE_URL.replace("sqlite:///", "")
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO accounts (name, email, cpf, whatsapp, "
        "password_hash, status, email_confirmed) VALUES (?,?,?,?,?,?,?)",
        ("Cliente Antigo", "antigo@teste.com", "39053344705",
         "5511987654321", "pbkdf2$x", "active", 0))
    conn.commit(); conn.close()
    models._encrypt_personal_data()
    rows = _raw("SELECT name, email, cpf, whatsapp, email_bidx "
                "FROM accounts WHERE email_bidx IS NOT NULL")
    mine = [r for r in rows if r[1].startswith("gAAAA")]
    assert mine
    with models.session() as s:
        got = (s.query(models.Account)
               .filter_by(email_bidx=services.blind_index(
                   "antigo@teste.com", "email")).first())
        assert got is not None and got.name == "Cliente Antigo"
