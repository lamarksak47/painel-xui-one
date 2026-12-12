"""Cria/redefine o administrador do sistema (admin.<domínio>).

Uso:
  python -m app.create_admin <email-do-administrador>
  python -m app.create_admin <usuario-antigo> --email <email>

O login do administrador é pelo e-mail (com recuperação de senha
por e-mail); o usuário antigo continua aceito na transição. A senha
é pedida no terminal (getpass) ou vem de ALPSYNC_ADMIN_PASSWORD.
Nunca passe senha como argumento de linha de comando.
"""
import getpass
import os
import sys

from . import models, services
from .models import AdminUser
from .security import hash_password


def main():
    args = sys.argv[1:]
    email = ""
    if "--email" in args:
        pos = args.index("--email")
        if pos + 1 >= len(args):
            print(__doc__)
            return 2
        email = args[pos + 1].strip().lower()
        args = args[:pos] + args[pos + 2:]
    if len(args) != 1:
        print(__doc__)
        return 2
    identifier = args[0].strip()
    if "@" in identifier:
        if email and email != identifier.lower():
            print("Informe um único e-mail do administrador.")
            return 2
        email = identifier.lower()
        username = ""
    else:
        username = identifier
    if email and not services.valid_email(email):
        print("E-mail inválido.")
        return 2
    password = os.environ.get("ALPSYNC_ADMIN_PASSWORD") or getpass.getpass(
        "Senha do administrador: ")
    if len(password) < 10:
        print("Senha muito curta (mínimo 10 caracteres).")
        return 2
    models.init_db()
    with models.session() as s:
        adm = None
        if email:
            adm = s.query(AdminUser).filter_by(email=email).first()
        if adm is None and username:
            adm = s.query(AdminUser).filter_by(username=username).first()
        if adm is not None and email and adm.email and adm.email != email:
            print("Esse administrador já tem outro e-mail cadastrado; "
                  "troque pelo painel do admin (confirmando a senha "
                  "atual).")
            return 2
        if adm is not None and email and not adm.email:
            other = (s.query(AdminUser).filter_by(email=email)
                     .filter(AdminUser.id != adm.id).first())
            if other:
                print("Já existe um administrador com esse e-mail.")
                return 2
        if adm:
            adm.password_hash = hash_password(password)
            if email and not adm.email:
                adm.email = email
            print(f"Senha do administrador '{adm.email or adm.username}' "
                  "redefinida.")
        else:
            adm = AdminUser(
                username=username
                or services._admin_username_for_email(s, email),
                email=email or None,
                password_hash=hash_password(password))
            s.add(adm)
            print(f"Administrador '{adm.email or adm.username}' criado.")
        s.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
