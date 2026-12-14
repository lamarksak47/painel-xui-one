"""Aviso de sincronia no Telegram: só envia quando há item novo
adicionado e sem cabeçalho de resumo com totais (pedidos do Alan em
13/12/2026). Erro/aborto continuam avisando; bloqueada pela trava de
quantidade não envia."""
from app.panel import telegram as tg


class FakeDB:
    def __init__(self):
        self.settings = {}
        self.logs = []

    def get_setting(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def log(self, message, level="info", job_id=None):
        self.logs.append((level, message, job_id))


def _summary(**kw):
    base = {"kind": "movie", "status": "done", "inserted": 0,
            "updated": 555, "skipped": 32243, "correction_total": 146,
            "finished_date": "13/12/2026", "added": [], "updated_items": []}
    base.update(kw)
    return base


def test_sem_adicao_nao_envia():
    for kind in ("movie", "series", "channel"):
        assert tg.build_messages(kind, _summary(kind=kind)) == []


def test_bloqueada_nao_envia():
    assert tg.build_messages("movie", _summary(status="blocked")) == []


def test_com_adicao_envia_sem_cabecalho_de_resumo():
    actions = tg.build_messages(
        "movie",
        _summary(inserted=81, correction_total=229,
                 added_by_cat={"Ação": ["Filme Novo"]},
                 added_counts={"Ação": 81}))
    assert actions and actions[0][0] == "msg"
    text = actions[0][1]
    assert text.startswith("📊 SINCRONIZAÇÃO DE FILMES CONCLUÍDA")
    assert "✅ Resumo: 81 novas adições" in text
    assert "Filme Novo" in text
    assert "✅ Sincronia de filmes concluída" not in text
    assert "Inseridos:" not in text
    assert "Atualizados:" not in text
    assert "Pulados:" not in text
    assert "Correções de itens já existentes" not in text


def test_series_com_adicao_envia_direto_a_lista():
    actions = tg.build_messages(
        "series",
        _summary(kind="series", inserted=1,
                 series_added=[{"name": "Série Nova", "category": "Drama",
                                "episodes": 8}],
                 series_updated=[]))
    assert actions and actions[0][0] == "msg"
    assert actions[0][1].startswith("🔥 ATUALIZAÇÃO de series")
    assert "Inseridos:" not in actions[0][1]


def test_lista_grande_vira_documento_sem_cabecalho():
    names = [f"Filme {i:04d} " + "x" * 80 for i in range(200)]
    actions = tg.build_messages(
        "movie",
        _summary(inserted=len(names), added_by_cat={"Ação": names},
                 added_counts={"Ação": len(names)}))
    assert len(actions) == 1
    kind, _caption, _fname, content = actions[0]
    assert kind == "doc"
    assert content.startswith("📊 SINCRONIZAÇÃO DE FILMES CONCLUÍDA")
    assert "Inseridos:" not in content
    assert "Correções de itens já existentes" not in content


def test_erro_e_aborto_continuam_avisando():
    assert tg.build_messages("series", _summary(status="error"))
    assert tg.build_messages("channel", _summary(status="aborted"))


def test_deliver_sem_adicao_nao_chama_telegram(tmp_path, monkeypatch):
    db = FakeDB()
    tg.save_config(db, str(tmp_path), token="token-teste", chat_id="999",
                   enabled={"movie": True})
    sent = []
    monkeypatch.setattr(tg, "send_message",
                        lambda *a: sent.append(a))
    assert tg.notify_sync_finished(db, str(tmp_path), _summary()) is False
    assert sent == []
    assert tg.notify_sync_finished(
        db, str(tmp_path), _summary(inserted=1)) is True
    assert len(sent) == 1
