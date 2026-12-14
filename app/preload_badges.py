"""Pré-carga da biblioteca de escudos do Canal de jogos.

Uso no servidor (como o usuário do serviço, com o .env carregado):
    .venv/bin/python -m app.preload_badges

Busca os principais times (brasileiros, sul-americanos e europeus)
com a mesma busca paciente da geração e salva na biblioteca
compartilhada; quem já está lá não é buscado de novo, então rodar
de novo é barato. A biblioteca também cresce sozinha com o uso.
"""
from . import config
from .panel import canal_jogos


def main():
    library = canal_jogos.badge_library_dir(config.DATA_DIR)
    print(f"Biblioteca de escudos: {library}", flush=True)
    print(f"Antes: {canal_jogos.badge_library_stats(library)}",
          flush=True)

    def progress(done, total, found):
        if done % 10 == 0 or done == total:
            print(f"  {done}/{total} times, {found} com escudo",
                  flush=True)

    result = canal_jogos.preload_badge_library(
        library, progress_cb=progress)
    print(f"Pré-carga: {result['com_escudo']}/{result['total']} "
          f"com escudo ({result['ja_estavam']} já estavam, "
          f"{result['sem_escudo']} não encontrados na fonte).",
          flush=True)
    print(f"Biblioteca agora: {result['biblioteca']}", flush=True)


if __name__ == "__main__":
    main()
