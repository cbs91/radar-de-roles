import html
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

API_URL = os.environ.get("WEGOOUT_API_URL") or "https://api.wegoout.com.br/api/events?future=true&page=1&perPage=9999"
# Busca pública que o próprio site da Ingresse usa (sem chave). Não é documentada: pode mudar.
INGRESSE_URL = "https://event-search.ingresse.com/1"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
TZ = ZoneInfo("America/Sao_Paulo")

# Produtoras da Ingresse que entram sempre (se estiverem nas cidades do radar)
PRODUTORES_INGRESSE = {
    1610377: "Grupo Laroc (Ame Club, Laroc Valinhos, Laroc Guarujá)",
    887824: "Entourage Live (Só Track Boa, Kobosil com ARCA)",
    1967350: "BOMA",
    688645: "M.E.G.A. (conta que vendeu o M.E.G.A apresenta Maddix)",
}
# Categorias da Ingresse que contam como eletrônica (nome sem acento, minúsculo)
CATEGORIAS_ELETRONICA = {"musica eletronica", "club", "eletronica", "techno", "house"}
# Casas que entram sempre, mesmo sem categoria (trecho do nome do local, sem acento)
CASAS_ALVO = {"ame club", "laroc", "d-edge", "club415", "high club", "crema club", "komplexo tempo", "templo", "arca"}
# Marcas de festa que entram pelo nome do evento, venha da produtora que vier (regex, sem acento)
MARCAS_ALVO = [
    r"\bpiknic\b",                       # Piknic Électronik (Varanda)
    r"\berror+\b",                       # ERRORR (Ruback / Dubdogz)
    r"m\.e\.g\.a|make edm great again",  # M.E.G.A.
    r"\bboma\b",
    r"so track boa",
]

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
        str(texto).replace("\\", "\\\\")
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


def _extrair_url(valor) -> str:
    """Normaliza campos de link que às vezes vêm como dict (ex.: attributes.externalLink da Ingresse)."""
    if isinstance(valor, str):
        return valor.strip()
    if isinstance(valor, dict):
        if valor.get("enabled") is False or valor.get("active") is False:
            return ""
        for chave in ("url", "href", "link", "value"):
            v = valor.get(chave)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for v in valor.values():
            if isinstance(v, str) and v.strip().startswith(("http://", "https://")):
                return v.strip()
    return ""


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



# ---------------------------------------------------------------------------
# Modelo comum: cada fonte vira uma lista de "rolês" com o mesmo formato
# ---------------------------------------------------------------------------

def _novo_role(**kw):
    role = {
        "uid": "", "ids": [], "nome": "", "ocorrencias": [], "local_nome": "", "cidade": "",
        "local_completo": "", "lineup": [], "cupom": None, "links": [], "data_ref": None,
        "fonte": "", "chaves_link": set(),
    }
    role.update(kw)
    return role


def _chaves_ingresse_no_link(link) -> set:
    """Extrai do link de ingresso o que identifica um evento da Ingresse (slug ou uuid do carrinho)."""
    link = _extrair_url(link)
    if not link or "ingresse" not in link:
        return set()
    chaves = set()
    m = re.search(r"cart\.ingresse\.com/([0-9a-f-]{36})", link)
    if m:
        chaves.add(m.group(1))
    m = re.search(r"ingresse\.com/(?:event/)?([a-z0-9][a-z0-9-]+)/?", link)
    if m and m.group(1) not in {"tickets", "event"}:
        chaves.add(m.group(1))
    m = re.search(r"/event/(\d+)", link)
    if m:
        chaves.add(m.group(1))
    return chaves


def buscar_wegoout():
    ultimo_erro = None
    for tentativa in range(2):
        try:
            resp = requests.get(API_URL, headers=HTTP_HEADERS, timeout=(15, 30))
            resp.raise_for_status()
            return resp.json().get("data", [])
        except requests.RequestException as err:
            ultimo_erro = err
            if tentativa == 0:
                time.sleep(3)
    raise ultimo_erro


def roles_wegoout(eventos):
    roles = []
    for ev in eventos:
        occ = ocorrencias(ev, eventos)
        if not occ:
            continue  # guarda-chuva (ex.: Templo Rio temporada)
        loc = ev.get("location") or {}
        local_nome = (loc.get("name") or "").strip()
        cidade = ((loc.get("city") or {}).get("name") or "").strip()
        estado = (((loc.get("city") or {}).get("state") or {}).get("abbr") or "").strip()
        partes = [local_nome, (loc.get("address") or "").strip(), (loc.get("neighborhood") or "").strip(), cidade, estado]
        slug = ev.get("slug", "")
        link_wgo = f"https://wegoout.com.br/eventos/{slug}" if slug else ""
        tickets_link = _extrair_url(ev.get("tickets_link"))
        link_ingresso = tickets_link or link_wgo
        links = [("Ingressos", link_ingresso)] if link_ingresso else []
        if link_wgo and link_wgo != link_ingresso:
            links.append(("Detalhes", link_wgo))
        roles.append(_novo_role(
            uid=f"wegoout-{ev['id']}",
            ids=[ev["id"]],  # ids do WeGoOut continuam numéricos no vistos.json
            nome=ev.get("name") or "Evento sem nome",
            ocorrencias=occ,
            local_nome=local_nome,
            cidade=cidade,
            local_completo=", ".join(p for p in partes if p),
            lineup=[a.get("name") for a in (ev.get("artists") or []) if a.get("name")],
            cupom=ev.get("coupon_code"),
            links=links,
            fonte="WeGoOut",
            chaves_link=_chaves_ingresse_no_link(tickets_link),
        ))
    return roles


def buscar_ingresse():
    """Baixa todos os eventos futuros da busca pública da Ingresse (são poucas centenas no Brasil todo)."""
    eventos, offset, tamanho = [], 0, 50
    for _ in range(60):  # trava de segurança: no máximo 3000 eventos
        r = requests.get(
            INGRESSE_URL,
            params={"size": tamanho, "offset": offset, "from": "now-6h", "orderBy": "sessions.dateTime"},
            headers=HTTP_HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        dados = r.json().get("data") or {}
        hits = [h.get("_source") or {} for h in dados.get("hits") or []]
        eventos.extend(hits)
        offset += len(hits)
        if not hits or offset >= (dados.get("total") or 0):
            break
        time.sleep(0.5)
    return eventos


def _eh_eletronica_ingresse(ev, casas_wegoout):
    if ev.get("producerId") in PRODUTORES_INGRESSE:
        return True
    cats = {normalizar(c.get("name") or "") for c in ev.get("categories") or []}
    if cats & CATEGORIAS_ELETRONICA:
        return True
    titulo = normalizar(ev.get("title") or "")
    if any(re.search(p, titulo) for p in MARCAS_ALVO):
        return True
    local = normalizar((ev.get("place") or {}).get("name") or "")
    if any(re.search(r"\b" + re.escape(casa) + r"\b", local) for casa in CASAS_ALVO):
        return True
    # Casa que o WeGoOut já divulga = casa de eletrônica
    return bool(local) and local in casas_wegoout


def roles_ingresse(eventos, casas_wegoout):
    hoje = datetime.now(TZ).date()
    roles = []
    for ev in eventos:
        place = ev.get("place") or {}
        cidade = (place.get("city") or "").strip()
        if normalizar(cidade) not in CIDADES_ALVO:
            continue
        if not _eh_eletronica_ingresse(ev, casas_wegoout):
            continue
        status = normalizar((ev.get("status") or {}).get("name") or "published")
        if status not in {"published", "publicado"}:
            continue
        try:
            tz = ZoneInfo(ev.get("timezone") or "America/Sao_Paulo")
        except Exception:
            tz = TZ
        dias = set()
        for s in ev.get("sessions") or []:
            if normalizar(s.get("status") or "") in {"finished", "cancelled", "canceled"}:
                continue
            try:
                dt = datetime.fromisoformat((s.get("dateTime") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            d = dt.astimezone(tz).date()
            if d >= hoje:
                dias.add(d)
        if not dias:
            continue
        dias = sorted(dias)
        if len(dias) == 1:
            occ = [(dias[0], dias[0] + timedelta(days=1), "", "")]
        else:
            occ = [(d, d + timedelta(days=1), f" ({d.strftime('%d/%m')})", f"-{d.strftime('%Y%m%d')}") for d in dias]
        slug = ev.get("slug") or ""
        link = _extrair_url((ev.get("attributes") or {}).get("externalLink")) or (f"https://www.ingresse.com/{slug}" if slug else "")
        chaves = {slug, str(ev.get("id"))} | _chaves_ingresse_no_link(link)
        chaves.discard("")
        partes = [place.get("name"), place.get("street"), cidade, place.get("state")]
        roles.append(_novo_role(
            uid=f"ingresse-{ev['id']}",
            ids=[f"ing-{ev['id']}"],
            nome=ev.get("title") or "Evento sem nome",
            ocorrencias=occ,
            local_nome=(place.get("name") or "").strip(),
            cidade=cidade,
            local_completo=", ".join(str(p).strip() for p in partes if p),
            links=[("Ingressos (Ingresse)", link)] if link else [],
            fonte="Ingresse",
            chaves_link=chaves,
        ))
    return roles


PALAVRAS_GENERICAS = {
    "club", "clube", "apresenta", "ingressos", "desconto", "com", "festa", "the", "and", "no", "na", "em",
    "de", "do", "da", "sp", "rj", "bh", "rio", "sao", "paulo", "janeiro", "2026", "2027", "2028", "live",
    "feat", "mais", "open", "air", "edicao", "noite", "night",
}


def _tokens(texto):
    return {t for t in re.findall(r"[a-z0-9]{3,}", normalizar(texto)) if t not in PALAVRAS_GENERICAS}


def mesmo_role(a, b):
    """WeGoOut x Ingresse: mesmo evento? Primeiro pelo link de ingresso; senão por dia + cidade + nome/local parecido."""
    if a["chaves_link"] & b["chaves_link"]:
        return True
    dias_a = {o[0] for o in a["ocorrencias"]}
    dias_b = {o[0] for o in b["ocorrencias"]}
    if not dias_a & dias_b or normalizar(a["cidade"]) != normalizar(b["cidade"]):
        return False
    local_igual = bool(_tokens(a["local_nome"]) & _tokens(b["local_nome"]))
    nome_igual = len(_tokens(a["nome"]) & _tokens(b["nome"])) >= 1
    return local_igual and nome_igual


def juntar(wgo, ing):
    """Une as fontes. Quando bate, fica o rolê do WeGoOut (tem cupom e line-up)
    com as datas da Ingresse (sessões reais, dia a dia) e o link dela."""
    resultado = list(wgo)
    for r in ing:
        par = next((w for w in wgo if mesmo_role(w, r)), None)
        if par is None:
            resultado.append(r)
            continue
        par["ids"] = par["ids"] + r["ids"]
        par["ocorrencias"] = r["ocorrencias"]
        if not any(isinstance(l, str) and "ingresse" in l for _, l in par["links"]):
            par["links"] = par["links"] + r["links"]
        par["fonte"] = "WeGoOut + Ingresse"
    return resultado


# ---------------------------------------------------------------------------
# Saídas: agenda.ics e Telegram
# ---------------------------------------------------------------------------

def _vevents_wegoout_preservados(roles_atuais: list) -> list:
    """Se o WeGoOut falhar, preserva na agenda.ics os VEVENTs futuros do WeGoOut já salvos."""
    if not os.path.exists(ICS_FILE):
        return []
    hoje_str = datetime.now(TZ).date().strftime("%Y%m%d")
    chaves_atuais = set()
    for r in roles_atuais:
        chaves_atuais.update(r.get("chaves_link") or set())
    try:
        with open(ICS_FILE, "r", encoding="utf-8") as f:
            conteudo = re.sub(r"\r?\n[ \t]", "", f.read())
    except OSError:
        return []

    preservados = []
    for bloco in re.findall(r"BEGIN:VEVENT[\s\S]*?END:VEVENT", conteudo):
        if "\nUID:wegoout-" not in f"\n{bloco}":
            continue
        m_fim = re.search(r"DTEND(?:;[^:]*)?:(\d{8})", bloco)
        if m_fim and m_fim.group(1) <= hoje_str:
            continue
        if chaves_atuais:
            urls = re.findall(r"https?://[^\s\\]+", bloco)
            if any(_chaves_ingresse_no_link(u) & chaves_atuais for u in urls):
                continue
        preservados.extend(bloco.splitlines())
    return preservados


def gerar_ics(roles: list, preservar_wegoout: bool = False):
    os.makedirs(os.path.dirname(ICS_FILE), exist_ok=True)
    extras = _vevents_wegoout_preservados(roles) if preservar_wegoout else []
    linhas = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Radar Eletronica//WeGoOut+Ingresse//PT-BR",
        "X-WR-CALNAME:Radar Eletrônica",
        "X-WR-TIMEZONE:America/Sao_Paulo",
    ]
    agora_utc = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

    for r in sorted(roles, key=lambda x: (x["ocorrencias"][0][0], x["nome"])):
        desc = []
        if r["lineup"]:
            desc.append("Line-up: " + ", ".join(r["lineup"]))
        if r["cupom"]:
            desc.append(f"Cupom We Go Out: {r['cupom']}")
        desc.extend(f"{rot}: {link}" for rot, link in r["links"])
        desc.append(f"Fonte: {r['fonte']}")

        for d_ini, d_fim, sufixo, uid_sufixo in r["ocorrencias"]:
            linhas.extend([
                "BEGIN:VEVENT",
                f"UID:{r['uid']}{uid_sufixo}@radar-eletronica",
                f"DTSTAMP:{agora_utc}",
                f"DTSTART;VALUE=DATE:{d_ini.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{d_fim.strftime('%Y%m%d')}",
                f"SUMMARY:{escapar_ics(r['nome'] + sufixo)}",
                f"LOCATION:{escapar_ics(r['local_completo'])}",
                f"DESCRIPTION:{escapar_ics(chr(10).join(desc))}",
                "END:VEVENT",
            ])

    linhas.extend(extras)
    linhas.append("END:VCALENDAR")
    with open(ICS_FILE, "w", encoding="utf-8") as f:
        f.write("\r\n".join(dobrar_linha_ics(l) for l in linhas) + "\r\n")


def mensagem_novo(r):
    e = lambda v: html.escape(str(v or ""))
    occ = r["ocorrencias"]
    datas = ", ".join(o[0].strftime("%d/%m/%Y") for o in occ)
    if len(occ) == 1 and occ[0][2]:  # temporada
        datas += occ[0][2]
    link = _extrair_url(r["links"][0][1]) if r["links"] else ""
    cupom = f"\n🎟️ Cupom: <code>{e(r['cupom'])}</code>" if r["cupom"] else ""
    linha_link = f"🔗 {e(link)}\n" if link else ""
    return (
        f"🚨 <b>Novo rolê no radar!</b>\n\n"
        f"🎵 <b>{e(r['nome'])}</b>\n"
        f"📅 {e(datas)}\n"
        f"📍 {e(r['local_nome'] or 'Local a confirmar')} — {e(r['cidade'])}{cupom}\n"
        f"{linha_link}"
        f"<i>via {e(r['fonte'])}</i>"
    )


def main():
    todos, wgo, wegoout_ok = [], [], False
    try:
        todos = buscar_wegoout()
        filtrados = [
            ev for ev in todos
            if normalizar(((ev.get("location") or {}).get("city") or {}).get("name", "")) in CIDADES_ALVO
        ]
        wgo = roles_wegoout(filtrados)
        wegoout_ok = True
    except Exception as err:
        print(f"::warning::WeGoOut indisponível, seguindo só com Ingresse: {err}")

    # Ingresse é complementar: se falhar, o radar segue só com o WeGoOut
    ing, ingresse_ok = [], False
    try:
        casas_wegoout = {normalizar((ev.get("location") or {}).get("name") or "") for ev in todos}
        casas_wegoout.discard("")
        ing = roles_ingresse(buscar_ingresse(), casas_wegoout)
        ingresse_ok = True
    except Exception as err:
        print(f"::warning::Ingresse indisponível, seguindo só com WeGoOut: {err}")

    if not wegoout_ok and not ingresse_ok:
        raise RuntimeError("Nenhuma fonte disponível (WeGoOut e Ingresse falharam).")

    roles = juntar(wgo, ing)
    gerar_ics(roles, preservar_wegoout=not wegoout_ok)

    primeira_vez = not os.path.exists(VISTOS_FILE)
    vistos = set()
    if not primeira_vez:
        with open(VISTOS_FILE, "r", encoding="utf-8") as f:
            vistos = set(json.load(f))

    # Primeira vez de cada fonte: carrega tudo em silêncio, sem disparar uma enxurrada de avisos
    fonte_nova_ingresse = ingresse_ok and not any(str(v).startswith("ing-") for v in vistos)

    novos = [r for r in roles if not any(i in vistos for i in r["ids"])]

    if primeira_vez:
        enviar_telegram(
            f"🎧 <b>Radar Eletrônica ativado!</b>\n"
            f"Carreguei {len(roles)} rolês futuros na agenda.\n"
            f"A partir de amanhã, aviso aqui só o que entrar de novo."
        )
        for r in roles:
            vistos.update(r["ids"])
        if ingresse_ok:
            vistos.add("ing-carga-inicial")
    else:
        avisar = []
        for r in roles:
            ja_visto = any(i in vistos for i in r["ids"])
            if ja_visto:
                vistos.update(r["ids"])  # ex.: rolê já avisado pelo WeGoOut que agora também bateu na Ingresse
            elif fonte_nova_ingresse and all(str(i).startswith("ing-") for i in r["ids"]):
                vistos.update(r["ids"])  # carga inicial da Ingresse: silencioso
            else:
                avisar.append(r)
        if fonte_nova_ingresse:
            vistos.add("ing-carga-inicial")  # marca que a Ingresse já foi carregada uma vez
            so_ingresse = sum(1 for r in roles if all(str(i).startswith("ing-") for i in r["ids"]))
            enviar_telegram(
                f"🎫 <b>Ingresse adicionada ao radar!</b>\n"
                f"Entraram {so_ingresse} rolês que o WeGoOut não tinha. "
                f"Daqui pra frente aviso os novos das duas fontes."
            )
        for r in avisar:
            try:
                if enviar_telegram(mensagem_novo(r)):
                    vistos.update(r["ids"])  # só marca como visto o que chegou de verdade
            except Exception as err:
                print(f"::warning::Erro ao avisar rolê {r.get('uid')}: {err}")
            time.sleep(1)

    with open(VISTOS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(vistos, key=lambda v: (isinstance(v, str), str(v).zfill(12))), f, indent=2)

    print(
        f"Concluído: {len(roles)} rolês ({len(wgo)} WeGoOut [{'ok' if wegoout_ok else 'falhou'}], "
        f"{len(ing)} Ingresse [{'ok' if ingresse_ok else 'falhou'}] antes de juntar), {len(novos)} novos."
    )


if __name__ == "__main__":
    main()
