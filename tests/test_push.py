"""Web Push do aplicativo: assinatura isolada por painel,
roteamento push-primeiro/WhatsApp-reserva, limpeza de assinatura
morta e payload sem segredo."""
import base64
import json
from datetime import datetime, timedelta

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import models, push


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _make_panel(code):
    models.init_db()
    with models.session() as s:
        panel = s.query(models.Panel).filter_by(code=code).first()
        if not panel:
            panel = models.Panel(
                code=code, status="active",
                expires_at=datetime.utcnow() + timedelta(days=365))
            s.add(panel)
            s.commit()
        return panel.id


def _subscribe(panel_id, endpoint):
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    with models.session() as s:
        s.query(models.PushSubscription).filter_by(
            endpoint=endpoint).delete()
        s.add(models.PushSubscription(
            panel_id=panel_id, endpoint=endpoint,
            p256dh=_b64u(pub), auth=_b64u(b"0123456789abcdef")))
        s.commit()


class _Resp:
    def __init__(self, status):
        self.status_code = status


def test_envio_so_para_aparelhos_do_painel_e_limpa_morta():
    a = _make_panel("pushpainela")
    b = _make_panel("pushpainelb")
    _subscribe(a, "https://push.example/a1")
    _subscribe(a, "https://push.example/a-morta")
    _subscribe(b, "https://push.example/b1")
    calls = []

    def fake_post(endpoint, data=None, headers=None, timeout=None):
        calls.append((endpoint, headers))
        return _Resp(410 if "morta" in endpoint else 201)

    delivered = push.send_to_panel(
        a, "channel_alert",
        "⚠️ AlpSync — canal caído\n\nO link principal de *Globo HD* "
        "parou.\nPainel: pushpainela", _post=fake_post)
    assert delivered == 1
    endpoints = {c[0] for c in calls}
    assert endpoints == {"https://push.example/a1",
                         "https://push.example/a-morta"}
    assert all(c[1]["Authorization"].startswith("vapid t=")
               for c in calls)
    # Assinatura morta apagada; a do outro painel intacta.
    assert push.device_count(a) == 1
    assert push.device_count(b) == 1


def test_roteamento_push_primeiro_whatsapp_reserva(monkeypatch):
    a = _make_panel("pushpainela")
    wa = []
    monkeypatch.setattr(push, "send_to_panel",
                        lambda pid, marco, text, _post=None: 1)
    assert push.route_alert(a, "channel_alert", "x",
                            lambda: wa.append(1) or True)
    assert wa == []  # push entregou: WhatsApp não gasta

    monkeypatch.setattr(push, "send_to_panel",
                        lambda pid, marco, text, _post=None: 0)
    assert push.route_alert(a, "channel_alert", "x",
                            lambda: wa.append(1) or True)
    assert wa == [1]  # sem aparelho: reserva entra


def test_preferencia_whatsapp_e_ambos(monkeypatch):
    a = _make_panel("pushpainela")
    sent = []
    monkeypatch.setattr(push, "send_to_panel",
                        lambda pid, marco, text, _post=None:
                        sent.append(1) or 1)
    with models.session() as s:
        s.get(models.Panel, a).alert_channel = "whatsapp"
        s.commit()
    wa = []
    assert push.route_alert(a, "server_alert", "x",
                            lambda: wa.append(1) or True)
    assert sent == [] and wa == [1]
    with models.session() as s:
        s.get(models.Panel, a).alert_channel = "both"
        s.commit()
    assert push.route_alert(a, "server_alert", "x",
                            lambda: wa.append(1) or True)
    assert sent == [1] and wa == [1, 1]
    with models.session() as s:
        s.get(models.Panel, a).alert_channel = "app"
        s.commit()


def test_payload_curto_sem_link_nem_painel():
    body = push.short_body(
        "⚠️ AlpSync — canal caído\n\nO link principal de *Globo HD* "
        "parou de responder. Veja http://fonte.example/get.php?"
        "username=u&password=p\nPainel: abc123")
    assert "Globo HD" in body
    assert "http" not in body and "password" not in body
    assert "abc123" not in body and "*" not in body


def test_criptografia_payload_formato_aes128gcm():
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    body = push.encrypt_payload(
        json.dumps({"title": "AlpSync"}).encode(),
        _b64u(pub), _b64u(b"0123456789abcdef"))
    # salt(16) + rs(4) + idlen(1) + chave efêmera(65) + cifra
    assert body[20] == 65
    assert len(body) > 16 + 4 + 1 + 65


def test_chave_publica_vapid_formato():
    pub = push.public_key()
    raw = base64.urlsafe_b64decode(pub + "=" * (-len(pub) % 4))
    assert len(raw) == 65 and raw[0] == 4
