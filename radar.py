import html
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta

import requests

API_URL = "https://api.wegoout.com.br/api/events?future=true&page=1&perPage=9999"

# Cidades no radar (sem acento e em minúsculo)
CIDADES_ALVO = {
    "sao paulo",
    "santo andre", "sao bernardo do campo", "sao caetano do sul", "diadema",
    "guaruja",
    "valinhos",
    "campinas",
    "itu",
    "rio de janeiro",
    "belo horizonte", "nova lima",  # Nova Lima é onde fica o Club415 / região de BH
}

# Acima disso a data de fim é tratada como erro de cadastro (ex.: réveillon 31/12/2026 -> 31/12/2027)
MAX_DIAS_PLAUSIVEL = 60
# Acima disso (e sem dias listados no texto) vira "temporada": marca só a abertura
MAX_DIAS_CONTINUO = 10

VISTOS_FILE = "vistos.json"
ICS_FILE = "docs/agenda.ics"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

MESES = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5, "junho": 6,
    "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}


def normalizar(texto: str) -> str:
    if not texto:
        return ""
    nfkd = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def escapar_ics(texto: str) -> str:
    if not texto:
        return ""
    return (
        texto.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def dobrar_linha_ics(linha: str) -> str:
    """RFC 5545: linhas de no máximo 75 bytes, continuação começa com espaço."""
    saida, atual = [], b""
    for ch in linha:
        b = ch.encode("utf-8")
        limite = 75 if not saida else 74
        if len(atual) + len(b) > limite:
            saida.append(atual.decode("utf-8"))
            atual = b""
        atual += b
    saida.append(atual.decode("utf-8"))
    return "\r\n ".join(saida)


def parse_data(texto):
    """Formato da API: 'YYYY-MM-DD HH:MM'. Retorna datetime ou None."""
    if not texto:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(texto.strip()[:19], fmt)
        except ValueError:
            continue
    return None


def local_id(ev):
    loc = ev.get("location") or {}
    return ev.get("location_id") or loc.get("id") or normalizar(loc.get("name") or "")


def dias_no_texto(ev, ini: date, fim: date):
    """Procura datas tipo '06 de fevereiro' ou '06/02' no about/details/FAQ,
    dentro do intervalo do evento. Serve pra festival em dias separados (ex.: Ame Laroc 06 e 08/02)."""
    bruto = " ".join(str(ev.get(k) or "") for k in ("about", "details", "FAQ"))
    texto = normalizar(re.sub(r"<[^>]+>", " ", html.unescape(bruto)))
    achados = set()

    def adicionar(d, m):
        for ano in {ini.year, fim.year}:
            try:
                dt = date(ano, m, d)
            except ValueError:
                continue
            if ini <= dt <= fim:
                achados.add(dt)

    # Pega "06 de fevereiro", "06 e 08 de fevereiro", "19, 20 e 21 de marco" e "19 a 21 de marco"
    padrao = r"\b((?:\d{1,2}\s*(?:,|\be\b|\ba\b)\s*)*\d{1,2})\s+de\s+(" + "|".join(MESES) + r")\b"
    for lista, mes in re.findall(padrao, texto):
        m = MESES[mes]
        if re.search(r"\d\s*\ba\b\s*\d", lista):  # intervalo "19 a 21": todos os dias do meio
            nums = [int(n) for n in re.findall(r"\d{1,2}", lista)]
            for d in range(min(nums), max(nums) + 1):
                adicionar(d, m)
        else:
            for n in re.findall(r"\d{1,2}", lista):
                adicionar(int(n), m)
    for d, m in re.findall(r"\b(\d{1,2})/(\d{1,2})\b", texto):
        if 1 <= int(m) <= 12:
            adicionar(int(d), int(m))
    return sorted(achados)


def ocorrencias(ev, todos):
    """Decide como o evento entra na agenda.
    Retorna lista de (data_inicio, data_fim_exclusiva, sufixo_titulo, sufixo_uid).
    Lista vazia = não entra (ex.: guarda-chuva do Templo Rio, cujas noites já vêm separadas)."""
    dt_ini = parse_data(ev.get("start_date"))
    dt_fim = parse_data(ev.get("end_date")) or dt_ini
    if not dt_ini:
        return []
    ini, fim = dt_ini.date(), dt_fim.date()
    span = (fim - ini).days

    # Festa que vira a madrugada (termina no dia seguinte de manhã) = 1 noite só
    if span == 1 and dt_fim.hour < 12:
        span, fim = 0, ini

    if span <= 0:
        return [(ini, ini + timedelta(days=1), "", "")]

    if span > MAX_DIAS_PLAUSIVEL:
        # Data de fim absurda: considera só a abertura, sem rótulo de temporada
        return [(ini, ini + timedelta(days=1), "", "")]

    # Dias que já têm evento próprio no mesmo local (ex.: noites do Templo Rio)
    lid = local_id(ev)
    dias_ocupados = set()
    for outro in todos:
        if outro is ev or local_id(outro) != lid:
            continue
        d = parse_data(outro.get("start_date"))
        if d and ini <= d.date() <= fim:
            dias_ocupados.add(d.date())

    if span > MAX_DIAS_CONTINUO and dias_ocupados:
        # Guarda-chuva de temporada cujas datas já aparecem como eventos separados
        return []

    dias = [d for d in dias_no_texto(ev, ini, fim) if d not in dias_ocupados]
    if 2 <= len(dias) < span + 1:  # 1 data solta no texto costuma ser ruído ("compre até...")
        # Festival em dias separados: um evento por dia
        return [(d, d + timedelta(days=1), f" ({d.strftime('%d/%m')})", f"-{d.strftime('%Y%m%d')}") for d in dias]

    if span > MAX_DIAS_CONTINUO:
        return [(ini, ini + timedelta(days=1), f" (Temporada até {fim.strftime('%d/%m')})", "")]

    # Festival contínuo de até 10 dias
    return [(ini, fim + timedelta(days=1), "", "")]


def enviar_telegram(mensagem: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram não configurado, pulando envio.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for tentativa in range(3):
        try:
            r = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            print(f"Erro de rede no Telegram: {e}")
            time.sleep(3)
            continue
        if r.ok:
            return True
        if r.status_code == 429:  # excesso de mensagens: espera o que o Telegram pedir
            espera = (r.json().get("parameters") or {}).get("retry_after", 5)
            time.sleep(espera + 1)
            continue
        print(f"Telegram recusou ({r.status_code}): {r.text[:200]}")
        return False
    return False


def gerar_ics(eventos: list, todos: list):
    os.makedirs(os.path.dirname(ICS_FILE), exist_ok=True)
    linhas = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Radar Eletronica//WeGoOut//PT-BR",
        "X-WR-CALNAME:Radar Eletrônica",
        "X-WR-TIMEZONE:America/Sao_Paulo",
    ]

    agora_utc = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

    for ev in eventos:
        ev_id = ev["id"]
        nome = ev.get("name", "Evento sem nome")
        slug = ev.get("slug", "")
        link_wgo = f"https://wegoout.com.br/eventos/{slug}" if slug else ""
        link_ingresso = ev.get("tickets_link") or link_wgo
        cupom = ev.get("coupon_code")

        loc = ev.get("location") or {}
        local_nome = (loc.get("name") or "").strip()
        endereco = (loc.get("address") or "").strip()
        bairro = (loc.get("neighborhood") or "").strip()
        cidade = ((loc.get("city") or {}).get("name") or "").strip()
        estado = (((loc.get("city") or {}).get("state") or {}).get("abbr") or "").strip()
        local_completo = ", ".join(p for p in [local_nome, endereco, bairro, cidade, estado] if p)

        desc_partes = []
        if ev.get("artists"):
            nomes_artistas = [a.get("name", "") for a in ev["artists"] if a.get("name")]
            if nomes_artistas:
                desc_partes.append("Line-up: " + ", ".join(nomes_artistas))
        if cupom:
            desc_partes.append(f"Cupom We Go Out: {cupom}")
        if link_ingresso:
            desc_partes.append(f"Ingressos: {link_ingresso}")
        if link_wgo and link_wgo != link_ingresso:
            desc_partes.append(f"Detalhes: {link_wgo}")

        for d_ini, d_fim, sufixo, uid_sufixo in ocorrencias(ev, todos):
            linhas.extend([
                "BEGIN:VEVENT",
                f"UID:wegoout-{ev_id}{uid_sufixo}@radar-eletronica",
                f"DTSTAMP:{agora_utc}",
                f"DTSTART;VALUE=DATE:{d_ini.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{d_fim.strftime('%Y%m%d')}",
                f"SUMMARY:{escapar_ics(nome + sufixo)}",
                f"LOCATION:{escapar_ics(local_completo)}",
                f"DESCRIPTION:{escapar_ics(chr(10).join(desc_partes))}",
                "END:VEVENT",
            ])

    linhas.append("END:VCALENDAR")
    with open(ICS_FILE, "w", encoding="utf-8") as f:
        f.write("\r\n".join(dobrar_linha_ics(l) for l in linhas) + "\r\n")


def mensagem_novo(ev, occ):
    e = html.escape
    loc = ev.get("location") or {}
    local_nome = loc.get("name") or "Local a confirmar"
    cidade = (loc.get("city") or {}).get("name", "")
    datas = ", ".join(o[0].strftime("%d/%m/%Y") for o in occ)
    if len(occ) == 1 and occ[0][2]:  # temporada
        datas += occ[0][2]
    link = ev.get("tickets_link") or f"https://wegoout.com.br/eventos/{ev.get('slug', '')}"
    cupom = f"\n🎟️ Cupom: <code>{e(ev['coupon_code'])}</code>" if ev.get("coupon_code") else ""
    return (
        f"🚨 <b>Novo rolê no radar!</b>\n\n"
        f"🎵 <b>{e(ev.get('name', 'Evento sem nome'))}</b>\n"
        f"📅 {e(datas)}\n"
        f"📍 {e(local_nome)} — {e(cidade)}{cupom}\n"
        f"🔗 {e(link)}"
    )


def main():
    resp = requests.get(API_URL, timeout=30)
    resp.raise_for_status()
    todos = resp.json().get("data", [])

    filtrados = [
        ev for ev in todos
        if normalizar(((ev.get("location") or {}).get("city") or {}).get("name", "")) in CIDADES_ALVO
    ]

    gerar_ics(filtrados, filtrados)

    primeira_vez = not os.path.exists(VISTOS_FILE)
    if primeira_vez:
        vistos = set()
    else:
        with open(VISTOS_FILE, "r", encoding="utf-8") as f:
            vistos = set(json.load(f))

    novos = [ev for ev in filtrados if ev["id"] not in vistos]

    if primeira_vez:
        enviar_telegram(
            f"🎧 <b>Radar Eletrônica ativado!</b>\n"
            f"Carreguei {len(filtrados)} eventos futuros na agenda.\n"
            f"A partir de amanhã, aviso aqui só o que entrar de novo."
        )
        vistos.update(ev["id"] for ev in filtrados)
    else:
        for ev in novos:
            occ = ocorrencias(ev, filtrados)
            if not occ:
                vistos.add(ev["id"])  # guarda-chuva sem dia próprio: não avisa
                continue
            if enviar_telegram(mensagem_novo(ev, occ)):
                vistos.add(ev["id"])  # só marca como visto o que chegou de verdade
            time.sleep(1)

    with open(VISTOS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(vistos), f, indent=2)

    print(f"Concluído: {len(filtrados)} eventos no radar, {len(novos)} novos.")


if __name__ == "__main__":
    main()
