import json
import os
import unicodedata
from datetime import datetime, timedelta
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

VISTOS_FILE = "vistos.json"
ICS_FILE = "docs/agenda.ics"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")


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


def enviar_telegram(mensagem: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram não configurado, pulando envio.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": mensagem,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )


def gerar_ics(eventos: list):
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

        partes_end = [p for p in [local_nome, endereco, bairro, cidade, estado] if p]
        local_completo = ", ".join(partes_end)

        # Datas (formato da API: "YYYY-MM-DD HH:MM")
        try:
            dt_ini = datetime.strptime(ev["start_date"][:10], "%Y-%m-%d")
            dt_fim = datetime.strptime((ev.get("end_date") or ev["start_date"])[:10], "%Y-%m-%d")
            duracao = (dt_fim - dt_ini).days

            if duracao > 10:
                # Evita barra gigante de temporada: marca só no dia de abertura
                nome = f"{nome} (Temporada até {dt_fim.strftime('%d/%m')})"
                dt_fim_ics = dt_ini + timedelta(days=1)
            else:
                # Evento normal ou festival contínuo (até 10 dias)
                dt_fim_ics = dt_fim + timedelta(days=1)
        except Exception:
            continue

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

        linhas.extend([
            "BEGIN:VEVENT",
            f"UID:wegoout-{ev_id}@radar-eletronica",
            f"DTSTAMP:{agora_utc}",
            f"DTSTART;VALUE=DATE:{dt_ini.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{dt_fim_ics.strftime('%Y%m%d')}",
            f"SUMMARY:{escapar_ics(nome)}",
            f"LOCATION:{escapar_ics(local_completo)}",
            f"DESCRIPTION:{escapar_ics(chr(10).join(desc_partes))}",
            "END:VEVENT",
        ])

    linhas.append("END:VCALENDAR")
    with open(ICS_FILE, "w", encoding="utf-8") as f:
        f.write("\r\n".join(linhas) + "\r\n")


def main():
    resp = requests.get(API_URL, timeout=30)
    resp.raise_for_status()
    todos = resp.json().get("data", [])

    filtrados = []
    for ev in todos:
        cidade = ((ev.get("location") or {}).get("city") or {}).get("name", "")
        if normalizar(cidade) in CIDADES_ALVO:
            filtrados.append(ev)

    gerar_ics(filtrados)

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
    else:
        for ev in novos:
            loc = ev.get("location") or {}
            local_nome = loc.get("name", "Local a confirmar")
            cidade = (loc.get("city") or {}).get("name", "")
            data_str = datetime.strptime(ev["start_date"][:10], "%Y-%m-%d").strftime("%d/%m/%Y")
            link = ev.get("tickets_link") or f"https://wegoout.com.br/eventos/{ev.get('slug', '')}"
            cupom = f"\n🎟️ Cupom: <code>{ev['coupon_code']}</code>" if ev.get("coupon_code") else ""

            msg = (
                f"🚨 <b>Novo rolê no radar!</b>\n\n"
                f"🎵 <b>{ev['name']}</b>\n"
                f"📅 {data_str}\n"
                f"📍 {local_nome} — {cidade}{cupom}\n"
                f"🔗 {link}"
            )
            enviar_telegram(msg)

    todos_ids = sorted(vistos.union(ev["id"] for ev in filtrados))
    with open(VISTOS_FILE, "w", encoding="utf-8") as f:
        json.dump(todos_ids, f, indent=2)

    print(f"Concluído: {len(filtrados)} eventos no radar, {len(novos)} novos.")


if __name__ == "__main__":
    main()
