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
# API pública oficial (somente leitura, sem chave) da Zig Tickets
ZIG_URL = "https://m.zig.tickets/api/public/v1/events"
ZIG_ESTADOS = ("SP", "RJ", "MG")
# Páginas SSR públicas da Shotgun Live (gêneros oficiais de /api/data/music-genres; não há slug "edm")
SHOTGUN_BASE = "https://shotgun.live"
SHOTGUN_CIDADES = (
    ("sao-paulo", "São Paulo"),
    ("rio-de-janeiro", "Rio de Janeiro"),
    ("belo-horizonte", "Belo Horizonte"),
    ("campinas", "Campinas"),
)
SHOTGUN_GENEROS = ("bass-music", "trance", "techno", "house", "hard-music")
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
HTML_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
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
# Slugs de organizadores da Zig Tickets que entram sempre (se estiverem nas cidades do radar)
PRODUTORES_ZIG = {}
# Termos específicos de eletrônica para filtrar a Zig Tickets (a API não retorna categoria/tag)
GENEROS_ZIG = [
    r"\btechno\b",
    r"\b(?:tech|afro|deep|acid|progressive|melodic|electro)\s+house\b",
    r"\bpsy\s*trance\b",
    r"\btrance\b",
    r"\bdrum\s*(?:and|&|n)\s*bass\b",
    r"\bminimal\b",
    r"\beletronic[ao]\b",
    r"\brave\b",
    r"\bhardstyle\b",
    r"\bboiler\s*room\b",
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


def _chaves_zig_no_link(link) -> set:
    """Extrai o slug do evento em links da Zig Tickets (com prefixo para não colidir com outras fontes)."""
    link = _extrair_url(link)
    if not link or "zig.tickets" not in link:
        return set()
    m = re.search(r"zig\.tickets/evento/([a-z0-9][a-z0-9-]+)", link)
    return {f"zig:{m.group(1)}"} if m else set()


def _chaves_shotgun_no_link(link) -> set:
    """Extrai o slug do evento em links da Shotgun (com prefixo para não colidir com outras fontes)."""
    link = _extrair_url(link)
    if not link or "shotgun.live" not in link:
        return set()
    m = re.search(r"shotgun\.live/(?:[a-z]{2}(?:-[a-z]{2})?/)?events/([a-z0-9][a-z0-9-]+)", link)
    return {f"sg:{m.group(1)}"} if m else set()


def _chaves_no_link(link) -> set:
    return _chaves_ingresse_no_link(link) | _chaves_zig_no_link(link) | _chaves_shotgun_no_link(link)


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
            chaves_link=_chaves_no_link(tickets_link),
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


def _get_zig_paginas(params_base: dict):
    """Pagina GET /events da Zig Tickets sem usar q= (que ignora filtro de estado)."""
    itens, pagina = [], 1
    while pagina <= 20:
        params = dict(params_base, page=pagina, per_page=50)
        ultimo_erro = None
        dados = None
        for tentativa in range(2):
            try:
                r = requests.get(ZIG_URL, params=params, headers=HTTP_HEADERS, timeout=30)
                r.raise_for_status()
                dados = r.json()
                break
            except requests.RequestException as err:
                ultimo_erro = err
                if tentativa == 0:
                    time.sleep(2)
        if dados is None:
            raise ultimo_erro
        lote = dados.get("data") or []
        itens.extend(lote)
        meta = dados.get("meta") or {}
        last_page = meta.get("last_page") or pagina
        if not lote or pagina >= last_page:
            break
        pagina += 1
        time.sleep(0.3)
    return itens


def buscar_zig():
    """Baixa eventos futuros da API pública oficial da Zig Tickets para os estados e organizadores alvo."""
    por_id = {}
    for uf in ZIG_ESTADOS:
        for ev in _get_zig_paginas({"state": uf}):
            if ev.get("id") is not None:
                por_id[ev["id"]] = ev
    for slug_org in PRODUTORES_ZIG:
        for ev in _get_zig_paginas({"organization": slug_org}):
            if ev.get("id") is not None:
                ev["_produtor_zig"] = slug_org
                por_id[ev["id"]] = ev
    return list(por_id.values())


def _eh_eletronica_zig(ev, casas_wegoout):
    titulo = normalizar(ev.get("name") or "")
    if re.search(r"^(?:teste|test)\b|\bteste\s*-", titulo):
        return False
    if ev.get("_produtor_zig") in PRODUTORES_ZIG:
        return True
    if any(re.search(p, titulo) for p in MARCAS_ALVO):
        return True
    if any(re.search(p, titulo) for p in GENEROS_ZIG):
        return True
    local = normalizar((ev.get("location") or {}).get("name") or "")
    if local and any(re.search(r"\b" + re.escape(casa) + r"\b", local) for casa in CASAS_ALVO):
        return True
    return bool(local) and local in casas_wegoout


def _parse_iso_zig(texto, tz):
    if not texto:
        return None
    try:
        dt = datetime.fromisoformat(str(texto).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def roles_zig(eventos, casas_wegoout):
    hoje = datetime.now(TZ).date()
    roles = []
    for ev in eventos:
        if ev.get("is_closed") or ev.get("is_online"):
            continue
        status = normalizar(ev.get("status") or "")
        if status and status in {"cancelado", "canceled", "encerrado", "inativo", "draft", "rascunho"}:
            continue
        loc = ev.get("location") or {}
        cidade = (loc.get("city") or "").strip()
        if normalizar(cidade) not in CIDADES_ALVO:
            continue
        if not _eh_eletronica_zig(ev, casas_wegoout):
            continue
        try:
            tz = ZoneInfo(ev.get("timezone") or "America/Sao_Paulo")
        except Exception:
            tz = TZ
        dt_ini = _parse_iso_zig(ev.get("starts_at"), tz)
        dt_fim = _parse_iso_zig(ev.get("ends_at"), tz) or dt_ini
        if not dt_ini:
            continue
        ini, fim = dt_ini.date(), dt_fim.date()
        if ini < hoje:
            continue
        span = (fim - ini).days
        if span == 1 and dt_fim.hour < 12:
            span, fim = 0, ini
        if span <= 0 or span > MAX_DIAS_PLAUSIVEL:
            occ = [(ini, ini + timedelta(days=1), "", "")]
        elif span > MAX_DIAS_CONTINUO:
            occ = [(ini, ini + timedelta(days=1), f" (Temporada até {fim.strftime('%d/%m')})", "")]
        else:
            occ = [(ini, fim + timedelta(days=1), "", "")]
        slug = (ev.get("slug") or "").strip()
        link = _extrair_url(ev.get("url")) or (f"https://m.zig.tickets/evento/{slug}" if slug else "")
        chaves = _chaves_zig_no_link(link)
        if slug:
            chaves.add(f"zig:{slug}")
        local_nome = (loc.get("name") or "").strip()
        endereco = (loc.get("formatted_address") or "").strip()
        local_completo = ", ".join(p for p in [local_nome, endereco] if p) or cidade
        roles.append(_novo_role(
            uid=f"zig-{ev['id']}",
            ids=[f"zig-{ev['id']}"],
            nome=ev.get("name") or "Evento sem nome",
            ocorrencias=occ,
            local_nome=local_nome,
            cidade=cidade,
            local_completo=local_completo,
            links=[("Ingressos (Zig)", link)] if link else [],
            fonte="Zig Tickets",
            chaves_link=chaves,
        ))
    return roles


def _extrair_jsonld_evento(pagina_html: str):
    """Retorna o primeiro bloco JSON-LD MusicEvent/Event encontrado no HTML da Shotgun."""
    for bloco in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>', pagina_html, re.I):
        try:
            dado = json.loads(bloco.strip())
        except json.JSONDecodeError:
            continue
        candidatos = dado if isinstance(dado, list) else (dado.get("@graph") if isinstance(dado, dict) and isinstance(dado.get("@graph"), list) else [dado])
        for item in candidatos:
            if isinstance(item, dict) and item.get("@type") in {"MusicEvent", "Event"}:
                return item
    return None


def _get_shotgun_html(sessao, url: str, params=None) -> str:
    r = sessao.get(url, params=params, headers=HTML_HEADERS, timeout=(15, 30))
    if r.status_code in {403, 429}:
        raise PermissionError(f"Shotgun bloqueou requisição ({r.status_code}) em {url}")
    if r.status_code == 404:
        return ""
    r.raise_for_status()
    return r.text


def buscar_shotgun():
    """Coleta eventos futuros das páginas SSR da Shotgun por cidade/gênero e lê o JSON-LD de cada slug único."""
    sessao = requests.Session()
    slugs_por_cidade = {}  # slug -> nome legível da cidade
    for cidade_slug, cidade_nome in SHOTGUN_CIDADES:
        for genero in SHOTGUN_GENEROS:
            url = f"{SHOTGUN_BASE}/pt-br/cities/{cidade_slug}/{genero}"
            vistos_pagina = set()
            for pagina in range(6):  # paginação cumulativa ?page=N (~80 eventos máx. por cidade/gênero)
                params = {"page": pagina} if pagina > 0 else None
                pagina_html = _get_shotgun_html(sessao, url, params=params)
                if not pagina_html:
                    break
                achados = set(re.findall(r'href="(?:/(?:pt-br|en))?/events/([a-z0-9][a-z0-9-]+)"', pagina_html))
                novos = achados - vistos_pagina
                for slug in novos:
                    slugs_por_cidade.setdefault(slug, cidade_nome)
                vistos_pagina |= achados
                if not novos or "Ver mais" not in pagina_html:
                    break
                time.sleep(0.35)
            time.sleep(0.25)

    if not slugs_por_cidade:
        raise RuntimeError("Shotgun retornou 0 eventos nas listagens (possível bloqueio ou mudança no HTML).")

    eventos = []
    bloqueios_seguidos = 0
    for slug, cidade_nome in slugs_por_cidade.items():
        url = f"{SHOTGUN_BASE}/pt-br/events/{slug}"
        try:
            pagina_html = _get_shotgun_html(sessao, url)
            bloqueios_seguidos = 0
        except PermissionError:
            bloqueios_seguidos += 1
            if bloqueios_seguidos >= 3:
                raise
            time.sleep(2)
            continue
        except requests.RequestException as err:
            print(f"Shotgun: falha ao ler {slug}: {err}")
            continue
        if not pagina_html:
            continue
        ev = _extrair_jsonld_evento(pagina_html)
        if ev:
            ev["_slug"] = slug
            ev["_cidade_nome"] = cidade_nome
            eventos.append(ev)
        time.sleep(0.35)
    if not eventos:
        raise RuntimeError("Shotgun: nenhum evento com JSON-LD encontrado nas páginas de detalhe.")
    return eventos


def roles_shotgun(eventos):
    hoje = datetime.now(TZ).date()
    roles = []
    for ev in eventos:
        status = str(ev.get("eventStatus") or "")
        if "Cancelled" in status or "Canceled" in status:
            continue
        slug = (ev.get("_slug") or "").strip()
        if not slug:
            continue
        dt_ini = _parse_iso_zig(ev.get("startDate"), TZ)
        dt_fim = _parse_iso_zig(ev.get("endDate"), TZ) or dt_ini
        if not dt_ini:
            continue
        ini, fim = dt_ini.date(), dt_fim.date()
        if ini < hoje:
            continue
        span = (fim - ini).days
        if span == 1 and dt_fim.hour < 12:
            span, fim = 0, ini
        if span <= 0 or span > MAX_DIAS_PLAUSIVEL:
            occ = [(ini, ini + timedelta(days=1), "", "")]
        elif span > MAX_DIAS_CONTINUO:
            occ = [(ini, ini + timedelta(days=1), f" (Temporada até {fim.strftime('%d/%m')})", "")]
        else:
            occ = [(ini, fim + timedelta(days=1), "", "")]
        loc = ev.get("location") or {}
        if isinstance(loc, list):
            loc = loc[0] if loc else {}
        local_nome = html.unescape(str(loc.get("name") or "")).strip()
        addr = loc.get("address") or {}
        endereco = html.unescape(str(addr.get("streetAddress") if isinstance(addr, dict) else addr or "")).strip()
        cidade = (ev.get("_cidade_nome") or "").strip()
        local_completo = ", ".join(p for p in [local_nome, endereco] if p) or cidade
        perf = ev.get("performer") or []
        if isinstance(perf, dict):
            perf = [perf]
        lineup = [html.unescape(str(p.get("name"))).strip() for p in perf if isinstance(p, dict) and p.get("name")]
        link = _extrair_url(ev.get("url")) or f"{SHOTGUN_BASE}/pt-br/events/{slug}"
        chaves = {f"sg:{slug}"} | _chaves_shotgun_no_link(link)
        nome = html.unescape(str(ev.get("name") or "Evento sem nome")).strip()
        roles.append(_novo_role(
            uid=f"shotgun-{slug}",
            ids=[f"sg-{slug}"],
            nome=nome,
            ocorrencias=occ,
            local_nome=local_nome,
            cidade=cidade,
            local_completo=local_completo,
            lineup=lineup,
            links=[("Ingressos (Shotgun)", link)],
            fonte="Shotgun",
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


def _mesclar_fonte(resultado, novos, dominio_link: str, nome_fonte: str, atualizar_ocorrencias: bool = False):
    base = list(resultado)
    for r in novos:
        par = next((w for w in base if mesmo_role(w, r)), None)
        if par is None:
            resultado.append(r)
            continue
        par["ids"] = par["ids"] + r["ids"]
        if atualizar_ocorrencias:
            par["ocorrencias"] = r["ocorrencias"]
        if not par.get("lineup") and r.get("lineup"):
            par["lineup"] = r["lineup"]
        if not any(isinstance(l, str) and dominio_link in l for _, l in par["links"]):
            par["links"] = par["links"] + r["links"]
        if nome_fonte not in par["fonte"]:
            par["fonte"] = f"{par['fonte']} + {nome_fonte}"


def juntar(wgo, ing, zig=None, sg=None):
    """Une as fontes. Quando bate, fica o rolê do WeGoOut (tem cupom e line-up)
    com as datas da Ingresse (sessões reais, dia a dia), line-up da Shotgun se faltar, e os links das ticketeiras."""
    resultado = list(wgo)
    _mesclar_fonte(resultado, ing, "ingresse", "Ingresse", atualizar_ocorrencias=True)
    if zig:
        _mesclar_fonte(resultado, zig, "zig.tickets", "Zig Tickets", atualizar_ocorrencias=False)
    if sg:
        _mesclar_fonte(resultado, sg, "shotgun.live", "Shotgun", atualizar_ocorrencias=False)
    return resultado


# ---------------------------------------------------------------------------
# Saídas: agenda.ics e Telegram
# ---------------------------------------------------------------------------

def _vevents_preservados(roles_atuais: list, prefixos_preservar: set) -> list:
    """Se alguma fonte falhar, preserva na agenda.ics os VEVENTs futuros dela já salvos."""
    if not prefixos_preservar or not os.path.exists(ICS_FILE):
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
        bloco_com_nl = f"\n{bloco}"
        if not any(f"\nUID:{pref}" in bloco_com_nl for pref in prefixos_preservar):
            continue
        m_fim = re.search(r"DTEND(?:;[^:]*)?:(\d{8})", bloco)
        if m_fim and m_fim.group(1) <= hoje_str:
            continue
        if chaves_atuais:
            urls = re.findall(r"https?://[^\s\\]+", bloco)
            if any(_chaves_no_link(u) & chaves_atuais for u in urls):
                continue
        preservados.extend(bloco.splitlines())
    return preservados


def gerar_ics(roles: list, prefixos_preservar=None):
    os.makedirs(os.path.dirname(ICS_FILE), exist_ok=True)
    extras = _vevents_preservados(roles, set(prefixos_preservar or ()))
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
        print(f"::warning::WeGoOut indisponível, seguindo com as demais fontes: {err}")

    casas_wegoout = {normalizar((ev.get("location") or {}).get("name") or "") for ev in todos}
    casas_wegoout.discard("")

    # Ingresse é complementar: se falhar, o radar segue com as outras fontes
    ing, ingresse_ok = [], False
    try:
        ing = roles_ingresse(buscar_ingresse(), casas_wegoout)
        ingresse_ok = True
    except Exception as err:
        print(f"::warning::Ingresse indisponível, seguindo com as demais fontes: {err}")

    # Zig Tickets é complementar (API pública oficial)
    zig, zig_ok = [], False
    try:
        zig = roles_zig(buscar_zig(), casas_wegoout)
        zig_ok = True
    except Exception as err:
        print(f"::warning::Zig Tickets indisponível, seguindo com as demais fontes: {err}")

    # Shotgun Live é complementar (HTML SSR + JSON-LD; pode sofrer bloqueio anti-bot)
    sg, shotgun_ok = [], False
    try:
        sg = roles_shotgun(buscar_shotgun())
        shotgun_ok = True
    except Exception as err:
        print(f"::warning::Shotgun indisponível, seguindo com as demais fontes: {err}")

    if not wegoout_ok and not ingresse_ok and not zig_ok and not shotgun_ok:
        raise RuntimeError("Nenhuma fonte disponível (WeGoOut, Ingresse, Zig Tickets e Shotgun falharam).")

    prefixos_preservar = set()
    if not wegoout_ok:
        prefixos_preservar.add("wegoout-")
    if not ingresse_ok:
        prefixos_preservar.add("ingresse-")
    if not zig_ok:
        prefixos_preservar.add("zig-")
    if not shotgun_ok:
        prefixos_preservar.add("shotgun-")

    roles = juntar(wgo, ing, zig, sg)
    gerar_ics(roles, prefixos_preservar=prefixos_preservar)

    primeira_vez = not os.path.exists(VISTOS_FILE)
    vistos = set()
    if not primeira_vez:
        with open(VISTOS_FILE, "r", encoding="utf-8") as f:
            vistos = set(json.load(f))

    # Primeira vez de cada fonte: carrega tudo em silêncio, sem disparar uma enxurrada de avisos
    fonte_nova_ingresse = ingresse_ok and not any(str(v).startswith("ing-") for v in vistos)
    fonte_nova_zig = zig_ok and not any(str(v).startswith("zig-") for v in vistos)
    fonte_nova_shotgun = shotgun_ok and not any(str(v).startswith("sg-") for v in vistos)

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
        if zig_ok:
            vistos.add("zig-carga-inicial")
        if shotgun_ok:
            vistos.add("sg-carga-inicial")
    else:
        avisar = []
        for r in roles:
            ja_visto = any(i in vistos for i in r["ids"])
            if ja_visto:
                vistos.update(r["ids"])  # ex.: rolê já avisado em uma fonte que agora bateu em outra
            elif fonte_nova_ingresse and all(str(i).startswith("ing-") for i in r["ids"]):
                vistos.update(r["ids"])  # carga inicial da Ingresse: silencioso
            elif fonte_nova_zig and all(str(i).startswith("zig-") for i in r["ids"]):
                vistos.update(r["ids"])  # carga inicial da Zig: silencioso
            elif fonte_nova_shotgun and all(str(i).startswith("sg-") for i in r["ids"]):
                vistos.update(r["ids"])  # carga inicial da Shotgun: silencioso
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
        if fonte_nova_zig:
            vistos.add("zig-carga-inicial")  # marca que a Zig já foi carregada uma vez
            so_zig = sum(1 for r in roles if all(str(i).startswith("zig-") for i in r["ids"]))
            detalhe = (
                f"Entraram {so_zig} rolês exclusivos da Zig."
                if so_zig else "Integração ativa (nenhum rolê exclusivo no momento)."
            )
            enviar_telegram(
                f"🎫 <b>Zig Tickets adicionada ao radar!</b>\n"
                f"{detalhe} Daqui pra frente aviso os novos das três fontes."
            )
        if fonte_nova_shotgun:
            vistos.add("sg-carga-inicial")  # marca que a Shotgun já foi carregada uma vez
            so_sg = sum(1 for r in roles if all(str(i).startswith("sg-") for i in r["ids"]))
            detalhe = (
                f"Entraram {so_sg} rolês exclusivos da Shotgun."
                if so_sg else "Integração ativa (nenhum rolê exclusivo no momento)."
            )
            enviar_telegram(
                f"🎫 <b>Shotgun adicionada ao radar!</b>\n"
                f"{detalhe} Daqui pra frente aviso os novos das quatro fontes."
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
        f"Concluído: {len(roles)} rolês ("
        f"{len(wgo)} WeGoOut [{'ok' if wegoout_ok else 'falhou'}], "
        f"{len(ing)} Ingresse [{'ok' if ingresse_ok else 'falhou'}], "
        f"{len(zig)} Zig [{'ok' if zig_ok else 'falhou'}], "
        f"{len(sg)} Shotgun [{'ok' if shotgun_ok else 'falhou'}] antes de juntar), "
        f"{len(novos)} novos."
    )


if __name__ == "__main__":
    main()
