"""Trava de conflito de horário das funções automáticas do painel.

Regra do Alan, abrangente: duas funções automáticas do mesmo painel
precisam ficar a pelo menos 30 minutos de distância uma da outra —
se a sincronia de filmes está às 03:00, séries (ou Jogos do dia,
backup, qualquer automática) não pode ser salva às 03:00 nem às
03:20; às 03:30 já pode. É o tempo de segurança para uma função
não atropelar a outra.

Este módulo é o lugar central da regra: toda função automática com
horário, ao salvar, monta a lista de horários ocupados do painel e
chama `conflict_message` antes de gravar. Função automática nova só
precisa entrar na lista de ocupados e chamar a mesma verificação —
já nasce coberta.

Cada entrada: {"key", "label", "time" ("HH:MM"), "weekday", "enabled"}.
weekday: -1 = todo dia; 0..6 = dia da semana (segunda=0, como
datetime.weekday()). Conflito só existe a menos de 30 minutos E em
dia que se cruza: todo dia cruza com qualquer dia; dias diferentes
não conflitam. A distância é circular no relógio: 23:50 e 00:10
estão a 20 minutos. Automática desligada não ocupa horário.
"""

MIN_GAP_MINUTES = 30

WEEKDAY_LABEL = ("segunda-feira", "terça-feira", "quarta-feira",
                 "quinta-feira", "sexta-feira", "sábado", "domingo")


def _days_cross(a, b):
    return a == -1 or b == -1 or a == b


def _to_minutes(time):
    try:
        hour, minute = (int(p) for p in str(time).split(":"))
    except (ValueError, AttributeError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _distance(a, b):
    """Distância circular em minutos entre dois horários do dia."""
    diff = abs(a - b) % (24 * 60)
    return min(diff, 24 * 60 - diff)


def find_conflict(entries, key, time, weekday=-1):
    """Entrada de OUTRA função automática ligada a menos de 30
    minutos do horário escolhido, em dia que se cruza, ou None.
    Havendo mais de uma, devolve a mais próxima. A própria função
    (mesma key) nunca conflita consigo: salvar de novo no mesmo
    horário é permitido."""
    base = _to_minutes(time)
    if base is None:
        return None
    closest = None
    closest_dist = None
    for entry in entries:
        if entry.get("key") == key or not entry.get("enabled"):
            continue
        other = _to_minutes(entry.get("time"))
        if other is None:
            continue
        if not _days_cross(int(entry.get("weekday", -1)), int(weekday)):
            continue
        dist = _distance(base, other)
        if dist < MIN_GAP_MINUTES and (
                closest_dist is None or dist < closest_dist):
            closest, closest_dist = entry, dist
    return closest


def suggest_free_time(entries, key, time, weekday=-1):
    """Horário livre mais próximo do escolhido que respeite os 30
    minutos de todas as outras automáticas (busca minuto a minuto
    para frente e para trás, dando a volta no relógio; empate
    prefere o da frente), ou None se o dia estiver lotado."""
    base = _to_minutes(time)
    if base is None:
        return None
    for offset in range(0, 24 * 60 // 2 + 1):
        for cand in ((base + offset) % (24 * 60),
                     (base - offset) % (24 * 60)):
            cand_time = f"{cand // 60:02d}:{cand % 60:02d}"
            if not find_conflict(entries, key, cand_time, weekday):
                return cand_time
    return None


def conflict_message(entries, key, label, time, weekday=-1):
    """Mensagem de recusa em pt-BR nomeando a função vizinha e o
    horário dela, explicando a distância mínima de 30 minutos e
    sugerindo o horário livre mais próximo; None se não há
    conflito."""
    other = find_conflict(entries, key, time, weekday)
    if not other:
        return None
    when = ""
    other_weekday = int(other.get("weekday", -1))
    if other_weekday != -1:
        when = f" ({WEEKDAY_LABEL[other_weekday]})"
    if other.get("time") == time:
        opening = (f"Horário ocupado: {other['label']} já está "
                   f"automática às {time}{when} neste painel.")
    else:
        opening = (f"Horário muito perto: {other['label']} já está "
                   f"automática às {other['time']}{when} neste "
                   f"painel.")
    message = (f"{opening} As funções automáticas precisam ficar a "
               f"pelo menos {MIN_GAP_MINUTES} minutos de distância "
               f"uma da outra, como tempo de segurança — escolha "
               f"outro horário para {label}.")
    suggestion = suggest_free_time(entries, key, time, weekday)
    if suggestion:
        message += (f" Sugestão de horário livre próximo: "
                    f"{suggestion}.")
    return message
