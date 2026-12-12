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
