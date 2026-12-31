"""
Monitor de resgates do Sócio 5 Estrelas (app Nação Azul).

Cada execução fica ligada por alguns minutos (padrão 28) e:
  - checa novidades no início (item novo, estoque que voltou, horário alterado);
  - manda um lembrete alguns minutos antes de cada abertura (padrão 5);
  - responde comandos no Telegram enquanto está ligada.

Comandos do Telegram:
  /novidades  checa agora e diz se há algo novo
  /ultimos    os 5 itens cadastrados mais recentemente
  /ativos     lista os itens programados e os abertos com estoque
  /status     mostra a situação do monitor
  /ajuda      lista os comandos

Configuração por variáveis de ambiente (no GitHub ficam em Secrets):
  FIREBASE_API_KEY, FIREBASE_REFRESH_TOKEN      opcionais: só usados se a consulta
                                                sem login for recusada
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID          bot e chat (obrigatórias)
  ANDROID_PACKAGE, ANDROID_CERT                 opcionais (cabeçalhos do app)
  COLECOES          padrão "Reward" (ex.: "Reward,Sweepstake")
  PLANO             ex. "CABULOSO MAX": ignora itens fora do seu plano
  MINUTOS_LEMBRETE  padrão 5
  DURACAO_MINUTOS   quanto tempo cada execução fica ligada (padrão 28)
  INTERVALO_MINUTOS de quanto em quanto tempo uma execução começa (padrão 30)
  INTERVALO_CONSULTA_SEGUNDOS  de quanto em quanto tempo checa os produtos (padrão 60)
  PAUSA_INICIO      hora (Brasília) em que começa o modo noturno (padrão 22)
  PAUSA_FIM         hora (Brasília) em que o modo noturno termina (padrão 9)
                    No modo noturno a corrente continua viva, sem checagens
                    automáticas, e os comandos do Telegram seguem funcionando.
  ARQUIVO_ESTADO    padrão "state/estado.json"

Uso:
  python monitor.py           execução normal
  python monitor.py --teste   só manda uma mensagem de teste no Telegram
  python monitor.py --uma-vez checa uma vez e sai, sem ouvir comandos
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PROJETO = "cruzeiro-e553e"
FUSO = ZoneInfo("America/Sao_Paulo")
URL_TOKEN = "https://securetoken.googleapis.com/v1/token?key={key}"
URL_QUERY = (
    f"https://firestore.googleapis.com/v1/projects/{PROJETO}"
    "/databases/(default)/documents:runQuery"
)
LIMITE_TELEGRAM = 3900
LIMITE_LEGENDA = 1024  # tamanho máximo da legenda de uma foto no Telegram
LIMITE_FOTO = 10 * 1024 * 1024  # tamanho máximo de foto enviada como arquivo
MAX_ITENS_ATIVOS = 40

COMANDOS = [
    ("novidades", "Checa agora se há algo novo"),
    ("ultimos", "Os 5 itens cadastrados mais recentemente"),
    ("ativos", "Itens programados e abertos com estoque"),
    ("status", "Situação do monitor"),
    ("ajuda", "Lista os comandos"),
]


# ----------------------------------------------------------------- utilidades
def env(nome, padrao=None, obrigatorio=False):
    valor = os.environ.get(nome, "").strip()
    if not valor:
        if obrigatorio:
            sys.exit(f"ERRO: variável {nome} não configurada.")
        return padrao
    return valor


def agora_utc():
    return datetime.now(timezone.utc)


def mascarar(valor):
    """Esconde um segredo nos logs do GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") and valor:
        print(f"::add-mask::{valor}")


def http_json(url, dados=None, cabecalhos=None, form=False, tentativas=3, timeout=30):
    cabecalhos = dict(cabecalhos or {})
    corpo = None
    if dados is not None:
        if form:
            corpo = urllib.parse.urlencode(dados).encode()
            cabecalhos["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            corpo = json.dumps(dados).encode()
            cabecalhos["Content-Type"] = "application/json"
    ultimo_erro = None
    for tentativa in range(tentativas):
        req = urllib.request.Request(url, data=corpo, headers=cabecalhos)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detalhe = e.read().decode(errors="replace")[:500]
            if 400 <= e.code < 500 and e.code != 429:
                raise RuntimeError(f"HTTP {e.code}: {detalhe}") from None
            ultimo_erro = RuntimeError(f"HTTP {e.code}: {detalhe}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            ultimo_erro = RuntimeError(f"Falha de rede: {getattr(e, 'reason', e)}")
        time.sleep(2 * (tentativa + 1))
    raise ultimo_erro


def para_data(texto):
    """Converte '2026-12-21T20:15:00.000+0000' ou RFC3339 em datetime UTC."""
    if not texto:
        return None
    t = texto.replace("Z", "+00:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(t, fmt).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(t).astimezone(timezone.utc)
    except ValueError:
        return None


def fmt_data(dt):
    if not dt:
        return "?"
    return dt.astimezone(FUSO).strftime("%d/%m às %Hh%M")


def fmt_hora(dt):
    return dt.astimezone(FUSO).strftime("%d/%m %Hh%M") if dt else "?"


def fmt_duracao(delta):
    minutos = int(delta.total_seconds() // 60)
    if minutos < 60:
        return f"{minutos} min"
    horas, minutos = divmod(minutos, 60)
    if horas < 48:
        return f"{horas}h{minutos:02d}"
    return f"{horas // 24} dias"


def escapar(texto):
    return str(texto).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ------------------------------------------------------------ Firestore/Auth
def valor_firestore(v):
    """Converte um valor tipado da API REST do Firestore em Python."""
    if "stringValue" in v:
        return v["stringValue"]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "booleanValue" in v:
        return v["booleanValue"]
    if "timestampValue" in v:
        return v["timestampValue"]
    if "nullValue" in v:
        return None
    if "mapValue" in v:
        campos = v["mapValue"].get("fields", {})
        return {k: valor_firestore(x) for k, x in campos.items()}
    if "arrayValue" in v:
        return [valor_firestore(x) for x in v["arrayValue"].get("values", [])]
    return None


def obter_id_token(api_key, refresh_token):
    cab = {}
    if env("ANDROID_PACKAGE"):
        cab["X-Android-Package"] = env("ANDROID_PACKAGE")
    if env("ANDROID_CERT"):
        cab["X-Android-Cert"] = env("ANDROID_CERT")
    resp = http_json(
        URL_TOKEN.format(key=api_key),
        {"grant_type": "refresh_token", "refresh_token": refresh_token},
        cabecalhos=cab,
        form=True,
    )
    token = resp["id_token"]
    mascarar(token)
    return token


def consultar_colecao(id_token, colecao):
    """Consulta os itens ativos. Sem id_token, consulta sem login."""
    consulta = {
        "structuredQuery": {
            "from": [{"collectionId": colecao}],
            "where": {
                "fieldFilter": {
                    "field": {"fieldPath": "IsActive"},
                    "op": "EQUAL",
                    "value": {"booleanValue": True},
                }
            },
        }
    }
    cab = {"Authorization": f"Bearer {id_token}"} if id_token else {}
    resp = http_json(URL_QUERY, consulta, cabecalhos=cab, timeout=60)
    docs = []
    for linha in resp:
        doc = linha.get("document")
        if not doc:
            continue
        campos = {k: valor_firestore(v) for k, v in doc.get("fields", {}).items()}
        docs.append(
            {
                "path": doc["name"],
                "criado": doc.get("createTime"),
                "colecao": colecao,
                "campos": campos,
            }
        )
    return docs


# ------------------------------------------------------------------- itens
def resumir(doc):
    """Extrai o que importa de um documento de resgate/sorteio."""
    c = doc["campos"]
    registros = []
    sub = c.get("ProductItems__r")
    if isinstance(sub, dict):
        registros = sub.get("records") or []
        if isinstance(registros, dict):
            registros = [registros]

    lote = {}
    validos = [r for r in registros if isinstance(r, dict) and r.get("Active__c", True)]
    if validos:
        fim_dos_tempos = datetime.max.replace(tzinfo=timezone.utc)
        validos.sort(key=lambda r: para_data(r.get("StartDate__c")) or fim_dos_tempos)
        lote = validos[0]

    inicio = para_data(lote.get("StartDate__c") or c.get("StartDate__c"))
    fim = para_data(lote.get("CloseDate__c") or c.get("EndDate__c"))
    restante = lote.get("Remaining__c")
    quantidade = lote.get("Quantity__c")
    if restante is None and validos:
        restante = sum(numero(r.get("Remaining__c")) for r in validos)

    # Vários lotes abrindo juntos = um por tamanho (ex.: "TAM M", "TAM G").
    tamanhos = []
    juntos = [r for r in validos if r.get("StartDate__c") == lote.get("StartDate__c")]
    if len(juntos) > 1:
        tamanhos = [
            [nome_tamanho(r.get("Name")), r.get("Remaining__c"), r.get("Quantity__c")] for r in juntos
        ]
        restante = sum(numero(r.get("Remaining__c")) for r in juntos)
        quantidade = sum(numero(r.get("Quantity__c")) for r in juntos)

    return {
        "id": c.get("Id") or doc["path"].rsplit("/", 1)[-1],
        "colecao": doc["colecao"],
        "nome": c.get("FullName__c") or c.get("Name") or "(sem nome)",
        "estrelas": c.get("Points__c"),
        "secao": c.get("DisplaySection__c"),
        "inicio": inicio.isoformat() if inicio else None,
        "fim": fim.isoformat() if fim else None,
        "quantidade": quantidade,
        "restante": restante,
        "tamanhos": tamanhos,
        "limite": lote.get("LimitUser__c") or c.get("LimitUser__c"),
        "planos": c.get("LoyaltyAvailable__c") or "",
        "criado": doc.get("criado"),
        "imagem": c.get("ImageUrl__c") or c.get("ModalImageUrl__c"),
    }


def numero(valor):
    try:
        return int(float(valor))
    except (TypeError, ValueError):
        return 0


def nome_tamanho(nome):
    nome = str(nome or "?").strip()
    for prefixo in ("TAMANHO ", "TAM. ", "TAM "):
        if nome.upper().startswith(prefixo):
            return nome[len(prefixo):].strip()
    return nome


def disponivel_no_plano(item, plano):
    if not plano or not item["planos"]:
        return True
    planos = [p.strip().upper() for p in item["planos"].split(";")]
    return plano.strip().upper() in planos


def tipo_item(item):
    if item["colecao"] == "Sweepstake":
        return "Sorteio"
    return f"Resgate ({item['secao']})" if item.get("secao") else "Resgate"


def descrever(item):
    linhas = [f"<b>{tipo_item(item)}: {escapar(item['nome'])}</b>"]
    if item["estrelas"] is not None:
        linhas.append(f"⭐ {item['estrelas']} estrelas")
    inicio = para_data(item["inicio"])
    if inicio:
        linhas.append(f"🕒 Abre: {fmt_data(inicio)}")
    if item["quantidade"] is not None:
        estoque = f"📦 Estoque: {item['restante']} de {item['quantidade']}"
        if item["limite"]:
            estoque += f" (limite {item['limite']} por sócio)"
        linhas.append(estoque)
    if item.get("tamanhos"):
        partes = []
        for nome, restante, quantidade in item["tamanhos"]:
            if restante is not None and numero(restante) <= 0:
                partes.append(f"{escapar(nome)} (esgotado)")
            elif restante is not None:
                partes.append(f"{escapar(nome)} ({numero(restante)})")
            else:
                partes.append(escapar(nome))
        linhas.append("📏 Tamanhos: " + " · ".join(partes))
    return "\n".join(linhas)


def tem_estoque(item):
    return item.get("restante") is None or item["restante"] > 0


# ------------------------------------------------------------------- estado
def carregar_estado(caminho):
    try:
        with open(caminho, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def salvar_estado(caminho, estado):
    os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)
    os.replace(tmp, caminho)


def comparar(itens, estado, agora, plano):
    """Compara os itens atuais com o estado salvo e atualiza o estado.
    Devolve (mensagens, quantidade de novidades)."""
    primeira_vez = "itens" not in estado
    anteriores = estado.get("itens", {})
    atuais = {}
    mensagens = []

    for item in itens:
        if not disponivel_no_plano(item, plano):
            continue
        chave = f"{item['colecao']}/{item['id']}"
        antes = anteriores.get(chave)
        inicio = para_data(item["inicio"])
        registro = dict(item)
        registro["lembrado"] = bool(antes and antes.get("lembrado"))
        if inicio and inicio <= agora:
            registro["lembrado"] = True

        if antes is None and not primeira_vez:
            texto = "🆕 " + descrever(item)
            criado = para_data(item["criado"])
            if inicio and inicio > agora:
                texto += f"\n⏳ Abre em {fmt_duracao(inicio - agora)}"
                if criado:
                    texto += f" (publicado {fmt_duracao(inicio - criado)} antes de abrir)"
            elif inicio:
                texto += "\n✅ Já está aberto!"
            mensagens.append((texto, item.get("imagem")))
        elif antes is not None:
            antes_rest, agora_rest = antes.get("restante"), item.get("restante")
            antes_tam = {t[0]: t[1] for t in antes.get("tamanhos") or []}
            voltaram = [
                t[0]
                for t in item.get("tamanhos") or []
                if antes_tam.get(t[0]) is not None and numero(antes_tam[t[0]]) <= 0 < numero(t[1])
            ]
            # Estado salvo antes de existir a lista de tamanhos guarda só o 1º lote;
            # não compara o total nesse caso para não dar falso "voltou estoque".
            mesma_base = "tamanhos" in antes or not item.get("tamanhos")
            if (
                mesma_base
                and antes_rest is not None
                and agora_rest is not None
                and antes_rest <= 0 < agora_rest
            ):
                mensagens.append(("🔁 Voltou estoque!\n" + descrever(item), item.get("imagem")))
            elif voltaram:
                titulo = "🔁 Voltou estoque no tamanho " + ", ".join(escapar(t) for t in voltaram) + "!"
                mensagens.append((titulo + "\n" + descrever(item), item.get("imagem")))

            mudancas = alteracoes(antes, item, inicio, agora, mesma_base)
            if antes.get("inicio") != item["inicio"] and inicio and inicio > agora:
                registro["lembrado"] = False
            if mudancas:
                texto = "✏️ <b>Alteração no resgate</b>\n" + "\n".join(mudancas) + "\n\n" + descrever(item)
                mensagens.append(texto)

        atuais[chave] = registro

    estado["itens"] = atuais
    if primeira_vez:
        mensagens.insert(0, resumo_inicial(atuais, agora))
        return mensagens, 0
    return mensagens, len(mensagens)


def alteracoes(antes, item, inicio, agora, mesma_base):
    """Lista as correções feitas no cadastro de um item já conhecido."""
    linhas = []
    if antes.get("nome") and antes.get("nome") != item["nome"]:
        linhas.append(f"• Nome: {escapar(antes['nome'])} → {escapar(item['nome'])}")
    if "estrelas" in antes and antes.get("estrelas") != item.get("estrelas"):
        linhas.append(f"• Estrelas: {antes.get('estrelas')} → <b>{item.get('estrelas')}</b>")
    if antes.get("inicio") != item["inicio"] and inicio and inicio > agora:
        de = para_data(antes.get("inicio"))
        linhas.append(f"• Abertura: {fmt_data(de) if de else 'sem data'} → <b>{fmt_data(inicio)}</b>")
    if antes.get("fim") != item.get("fim") and item.get("fim"):
        de, ate = para_data(antes.get("fim")), para_data(item["fim"])
        linhas.append(f"• Disponível até: {fmt_data(de) if de else 'sem data'} → {fmt_data(ate)}")
    if mesma_base:
        if antes.get("quantidade") is None and item.get("quantidade") is not None:
            linhas.append("• Estoque cadastrado")
        elif (
            antes.get("quantidade") is not None
            and item.get("quantidade") is not None
            and numero(antes["quantidade"]) != numero(item["quantidade"])
        ):
            linhas.append(f"• Quantidade total: {antes['quantidade']} → {item['quantidade']}")
    if "tamanhos" in antes:
        de = [t[0] for t in antes.get("tamanhos") or []]
        ate = [t[0] for t in item.get("tamanhos") or []]
        if de != ate and ate:
            linhas.append(f"• Tamanhos: {escapar(', '.join(de)) or 'nenhum'} → {escapar(', '.join(ate))}")
    if antes.get("limite") is not None and numero(antes.get("limite")) != numero(item.get("limite")):
        linhas.append(f"• Limite por sócio: {antes.get('limite')} → {item.get('limite')}")
    return linhas


def resumo_inicial(itens, agora):
    por_secao = {}
    for i in itens.values():
        nome = "Sorteios" if i["colecao"] == "Sweepstake" else (i.get("secao") or "Sem seção")
        por_secao[nome] = por_secao.get(nome, 0) + 1
    texto = (
        "✅ Monitor de resgates ativo.\n"
        f"{len(itens)} itens ativos agora:\n"
        + "\n".join(f"• {escapar(s)}: {n}" for s, n in sorted(por_secao.items()))
    )
    futuros = programados(itens, agora)
    if futuros:
        texto += "\n\nAinda vão abrir:\n" + "\n".join(
            f"• {escapar(i['nome'])} — {fmt_data(para_data(i['inicio']))}" for i in futuros
        )
    return texto + "\n\nMande /ajuda para ver os comandos."


def programados(itens, agora):
    futuros = [i for i in itens.values() if para_data(i["inicio"]) and para_data(i["inicio"]) > agora]
    return sorted(futuros, key=lambda i: i["inicio"])


def lembretes_devidos(estado, agora, minutos):
    """Itens que abrem em até `minutos` e ainda não foram lembrados."""
    devidos = []
    for item in estado.get("itens", {}).values():
        inicio = para_data(item["inicio"])
        if inicio and not item.get("lembrado") and agora < inicio <= agora + timedelta(minutes=minutos):
            falta = max(1, round((inicio - agora).total_seconds() / 60))
            devidos.append(f"⏰ Abre em ~{falta} min!\n" + descrever(item))
            item["lembrado"] = True
    return devidos


def proximo_lembrete(estado, agora, minutos):
    """Quando o próximo lembrete deve ser enviado (ou None)."""
    horarios = []
    for item in estado.get("itens", {}).values():
        inicio = para_data(item["inicio"])
        if inicio and not item.get("lembrado") and inicio > agora:
            horarios.append(inicio - timedelta(minutes=minutos))
    return min(horarios) if horarios else None


# ------------------------------------------------------------------- pausa
def em_pausa(dt, inicio, fim):
    """True se dt (qualquer fuso) cai no horário de pausa [inicio, fim) de Brasília."""
    if inicio == fim:
        return False
    h = dt.astimezone(FUSO).hour
    return (h >= inicio or h < fim) if inicio > fim else (inicio <= h < fim)


def proximo_horario(dt, hora):
    """Próxima ocorrência (após dt) da hora cheia `hora` de Brasília, em UTC."""
    local = dt.astimezone(FUSO).replace(minute=0, second=0, microsecond=0, hour=hora)
    if local <= dt.astimezone(FUSO):
        local += timedelta(days=1)
    return local.astimezone(timezone.utc)


# ---------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)
        mascarar(token)

    def enviar(self, texto, imagem=None):
        """Manda o texto. Com imagem, manda a foto com o texto de legenda;
        se a foto falhar, manda só o texto."""
        if isinstance(texto, tuple):
            texto, imagem = texto
        if imagem and len(texto) <= LIMITE_LEGENDA:
            # 1º: baixa a foto aqui e manda o arquivo (mais confiável);
            # 2º: deixa o Telegram buscar pelo link; 3º: só o texto.
            try:
                self.enviar_foto_arquivo(imagem, texto)
                return
            except Exception as e:
                print(f"Foto por arquivo falhou ({e}); tentando pelo link.")
            try:
                http_json(
                    f"{self.base}/sendPhoto",
                    {
                        "chat_id": self.chat_id,
                        "photo": imagem,
                        "caption": texto,
                        "parse_mode": "HTML",
                    },
                    tentativas=1,
                )
                return
            except Exception as e:
                print(f"Não consegui mandar a imagem ({e}); mandando só o texto.")
        for parte in dividir(texto):
            http_json(
                f"{self.base}/sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": parte,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )

    def enviar_foto_arquivo(self, imagem, legenda):
        req = urllib.request.Request(imagem, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            dados = resp.read(LIMITE_FOTO + 1)
            tipo = resp.headers.get_content_type() or "image/png"
        if len(dados) > LIMITE_FOTO:
            raise RuntimeError("imagem grande demais")
        nome = urllib.parse.unquote(imagem.rsplit("/", 1)[-1]) or "foto.png"
        limite = "----monitor" + str(int(time.time() * 1000))
        partes = []
        for campo, valor in (("chat_id", self.chat_id), ("caption", legenda), ("parse_mode", "HTML")):
            partes.append(
                f'--{limite}\r\nContent-Disposition: form-data; name="{campo}"\r\n\r\n{valor}\r\n'.encode()
            )
        partes.append(
            f'--{limite}\r\nContent-Disposition: form-data; name="photo"; filename="{nome}"\r\n'
            f"Content-Type: {tipo}\r\n\r\n".encode()
            + dados
            + f"\r\n--{limite}--\r\n".encode()
        )
        corpo = b"".join(partes)
        req = urllib.request.Request(
            f"{self.base}/sendPhoto",
            data=corpo,
            headers={"Content-Type": f"multipart/form-data; boundary={limite}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None

    def atualizacoes(self, offset, espera):
        params = {"timeout": int(espera), "allowed_updates": json.dumps(["message"])}
        if offset:
            params["offset"] = offset
        url = f"{self.base}/getUpdates?" + urllib.parse.urlencode(params)
        resp = http_json(url, timeout=espera + 15)
        return resp.get("result", [])

    def registrar_comandos(self):
        try:
            http_json(
                f"{self.base}/setMyCommands",
                {"commands": [{"command": c, "description": d} for c, d in COMANDOS]},
            )
        except Exception as e:
            print(f"Não consegui registrar os comandos: {e}")


def dividir(texto, limite=LIMITE_TELEGRAM):
    """Quebra mensagens longas em partes, sem cortar linhas."""
    partes, atual = [], ""
    for linha in texto.split("\n"):
        if len(atual) + len(linha) + 1 > limite and atual:
            partes.append(atual)
            atual = ""
        atual += ("\n" if atual else "") + linha
    if atual:
        partes.append(atual)
    return partes


# ---------------------------------------------------------------- monitor
class Monitor:
    def __init__(self):
        self.api_key = env("FIREBASE_API_KEY")
        self.refresh = env("FIREBASE_REFRESH_TOKEN")
        mascarar(self.api_key)
        mascarar(self.refresh)
        self.colecoes = [c.strip() for c in env("COLECOES", "Reward").split(",") if c.strip()]
        self.plano = env("PLANO")
        self.minutos = int(env("MINUTOS_LEMBRETE", "5"))
        self.duracao = float(env("DURACAO_MINUTOS", "28"))
        self.intervalo = int(env("INTERVALO_MINUTOS", "30"))
        self.consulta_seg = max(30, int(env("INTERVALO_CONSULTA_SEGUNDOS", "60")))
        self.pausa_ini = int(env("PAUSA_INICIO", "22"))
        self.pausa_fim = int(env("PAUSA_FIM", "9"))
        self.caminho = env("ARQUIVO_ESTADO", "state/estado.json")
        self.tg = Telegram(
            env("TELEGRAM_BOT_TOKEN", obrigatorio=True), env("TELEGRAM_CHAT_ID", obrigatorio=True)
        )
        self.estado = carregar_estado(self.caminho)

    def salvar(self):
        salvar_estado(self.caminho, self.estado)

    def consultar(self):
        """Tenta sem login; se o acesso for recusado, usa o login (se configurado)."""
        try:
            docs = []
            for col in self.colecoes:
                docs.extend(consultar_colecao(None, col))
            self.estado["modo"] = "sem login"
            return docs
        except RuntimeError as e:
            recusado = str(e).startswith(("HTTP 401", "HTTP 403"))
            if not (recusado and self.api_key and self.refresh):
                raise
            print(f"Consulta sem login recusada ({str(e)[:60]}); usando o login.")
        id_token = obter_id_token(self.api_key, self.refresh)
        docs = []
        for col in self.colecoes:
            docs.extend(consultar_colecao(id_token, col))
        self.estado["modo"] = "com login"
        return docs

    def checar(self):
        """Consulta o app e manda os avisos. Devolve quantas novidades houve."""
        agora = agora_utc()
        try:
            docs = self.consultar()
        except Exception as e:
            print(f"Falha ao consultar: {e}")
            if not self.estado.get("erro_avisado"):
                self.tg.enviar(
                    "⚠️ O monitor de resgates não conseguiu consultar o app.\n"
                    "Pode ser que o login tenha expirado. Veja os logs no GitHub."
                )
                self.estado["erro_avisado"] = True
                self.salvar()
            raise
        self.estado.pop("erro_avisado", None)
        mensagens, novidades = comparar([resumir(d) for d in docs], self.estado, agora, self.plano)
        mensagens += lembretes_devidos(self.estado, agora, self.minutos)
        self.estado["ultima_checagem"] = agora.isoformat()
        self.salvar()
        for m in mensagens:
            self.tg.enviar(m)
        print(f"{len(docs)} itens consultados, {len(mensagens)} avisos enviados.")
        return novidades

    # ------------------------------------------------------------ comandos
    def responder(self, texto):
        cmd = texto.strip().split()[0].split("@")[0].lower() if texto.strip() else ""
        if cmd in ("/novidades", "/call"):
            self.tg.enviar("🔎 Checando agora...")
            try:
                novidades = self.checar()
            except Exception:
                self.tg.enviar("⚠️ Não consegui consultar o app agora. Tente de novo em instantes.")
                return
            if novidades == 0:
                self.tg.enviar(f"Nada de novo desde a última checagem. ({self.texto_programados(3)})")
        elif cmd == "/ultimos":
            self.tg.enviar(self.texto_ultimos())
        elif cmd == "/ativos":
            self.tg.enviar(self.texto_ativos())
        elif cmd == "/status":
            self.tg.enviar(self.texto_status())
        elif cmd in ("/ajuda", "/start", "/help"):
            self.tg.enviar(
                "🤖 <b>Comandos</b>\n"
                + "\n".join(f"/{c} — {d}" for c, d in COMANDOS)
                + f"\n\nAviso automático: itens novos, estoque que volta e lembrete "
                f"{self.minutos} min antes de cada abertura. Checagem automática a cada "
                f"{self.consulta_seg // 60 or 1} min."
            )
        else:
            self.tg.enviar("Não conheço esse comando. Mande /ajuda.")

    def texto_programados(self, limite):
        futuros = programados(self.estado.get("itens", {}), agora_utc())
        if not futuros:
            return "nenhum item programado"
        prox = futuros[0]
        return f"próximo: {escapar(prox['nome'])} — {fmt_data(para_data(prox['inicio']))}"

    def texto_ativos(self):
        agora = agora_utc()
        itens = self.estado.get("itens", {}).values()
        futuros = programados(self.estado.get("itens", {}), agora)
        abertos = [
            i for i in itens
            if tem_estoque(i)
            and (not para_data(i["inicio"]) or para_data(i["inicio"]) <= agora)
            and (not para_data(i["fim"]) or para_data(i["fim"]) > agora)
        ]
        abertos.sort(key=lambda i: i.get("criado") or "", reverse=True)

        linhas = [f"📅 <b>Programados ({len(futuros)})</b>"]
        linhas += [
            f"• {escapar(i['nome'])} — {fmt_hora(para_data(i['inicio']))} — ⭐{i['estrelas']}"
            for i in futuros
        ] or ["• nenhum"]
        linhas.append(f"\n🟢 <b>Abertos com estoque ({len(abertos)})</b>")
        for i in abertos[:MAX_ITENS_ATIVOS]:
            estoque = f" — 📦{i['restante']}" if i.get("restante") is not None else ""
            linhas.append(f"• {escapar(i['nome'])} — ⭐{i['estrelas']}{estoque}")
        if len(abertos) > MAX_ITENS_ATIVOS:
            linhas.append(f"… e mais {len(abertos) - MAX_ITENS_ATIVOS} (mostrando os mais recentes)")
        if not abertos:
            linhas.append("• nenhum")
        ult = para_data(self.estado.get("ultima_checagem"))
        linhas.append(f"\nDados da checagem de {fmt_hora(ult)}. Use /novidades para atualizar.")
        return "\n".join(linhas)

    def texto_ultimos(self, n=5):
        itens = sorted(
            self.estado.get("itens", {}).values(),
            key=lambda i: i.get("criado") or "",
            reverse=True,
        )[:n]
        if not itens:
            return "Nenhum item encontrado ainda."
        linhas = [f"🆕 <b>Últimos {len(itens)} cadastrados</b>"]
        for i in itens:
            linhas.append(
                f"\n<b>{escapar(i['nome'])}</b>\n"
                f"{tipo_item(i)} — ⭐ {i['estrelas']}\n"
                f"🕒 Abre: {fmt_data(para_data(i['inicio']))} "
                f"(cadastrado {fmt_hora(para_data(i.get('criado')))})"
            )
        return "\n".join(linhas)

    def texto_status(self):
        ult = para_data(self.estado.get("ultima_checagem"))
        itens = self.estado.get("itens", {})
        return (
            "📊 <b>Status do monitor</b>\n"
            f"Última checagem: {fmt_hora(ult)}\n"
            f"Itens acompanhados: {len(itens)}\n"
            f"Consulta: {self.estado.get('modo', '?')}\n"
            f"Programados: {len(programados(itens, agora_utc()))} "
            f"({self.texto_programados(1)})\n"
            f"Esta execução fica ligada até {fmt_hora(self.fim)}; "
            f"checagem de produtos a cada {self.consulta_seg} s.\n"
            f"Modo noturno: {self.pausa_ini}h às {self.pausa_fim}h (sem checagens automáticas; comandos funcionam)."
        )

    # -------------------------------------------------------------- laço
    def aviso_pausa(self):
        """Antes de pausar, lista o que abre durante a pausa."""
        agora = agora_utc()
        volta = proximo_horario(agora, self.pausa_fim)
        noite = [
            i for i in programados(self.estado.get("itens", {}), agora)
            if para_data(i["inicio"]) < volta + timedelta(minutes=self.minutos)
        ]
        texto = (f"🌙 Modo noturno até {self.pausa_fim}h: sem checagens automáticas, mas os comandos "
                 "continuam funcionando (/novidades checa na hora). Cadastros feitos à noite serão avisados às "
                 f"{self.pausa_fim}h.")
        if noite:
            texto += "\n\n⚠️ <b>Abrem durante a pausa (sem lembrete):</b>\n" + "\n".join(
                f"• {escapar(i['nome'])} — {fmt_hora(para_data(i['inicio']))} — ⭐{i['estrelas']}"
                for i in noite
            )
        self.tg.enviar(texto)

    def rodar(self, uma_vez=False):
        agora = agora_utc()
        noturno = em_pausa(agora, self.pausa_ini, self.pausa_fim)
        if noturno:
            # Modo noturno: a execução fica viva (para a corrente nunca parar),
            # responde comandos, mas não faz checagens automáticas.
            # Termina às PAUSA_FIM para a próxima já começar no modo normal.
            self.fim = min(agora + timedelta(minutes=self.duracao), proximo_horario(agora, self.pausa_fim))
            pedido_a_mao = (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                            and os.environ.get("GITHUB_ACTOR", "") != "github-actions[bot]")
            if pedido_a_mao or uma_vez:
                try:
                    self.checar()
                except Exception:
                    if uma_vez:
                        sys.exit(1)
            if uma_vez:
                return
        else:
            self.fim = min(
                agora + timedelta(minutes=self.duracao),
                proximo_horario(agora, self.pausa_ini),
            )
            try:
                self.checar()
            except Exception:
                if uma_vez:
                    sys.exit(1)
        if uma_vez:
            return
        self.tg.registrar_comandos()
        proxima_checagem = agora_utc() + timedelta(seconds=self.consulta_seg)
        if noturno:
            proxima_checagem = self.fim + timedelta(days=1)  # sem checagens automáticas

        while True:
            agora = agora_utc()
            restante = (self.fim - agora).total_seconds()
            if restante <= 5:
                break
            if agora >= proxima_checagem:
                try:
                    self.checar()
                except Exception:
                    pass  # o aviso de falha já foi mandado uma vez em checar()
                proxima_checagem = agora_utc() + timedelta(seconds=self.consulta_seg)
                continue
            for m in lembretes_devidos(self.estado, agora, self.minutos):
                self.tg.enviar(m)
                self.salvar()
            espera = min(50, restante - 2, max(1, (proxima_checagem - agora).total_seconds()))
            prox = proximo_lembrete(self.estado, agora, self.minutos)
            if prox:
                espera = min(espera, max(1, (prox - agora).total_seconds()))
            try:
                updates = self.tg.atualizacoes(self.estado.get("offset"), espera)
            except Exception as e:
                print(f"Falha ao ler o Telegram: {e}")
                time.sleep(min(10, max(1, restante - 2)))
                continue
            for u in updates:
                self.estado["offset"] = u["update_id"] + 1
                msg = u.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != self.tg.chat_id:
                    continue  # ignora mensagens de outros chats
                texto = msg.get("text") or ""
                if texto.startswith("/"):
                    try:
                        self.responder(texto)
                    except Exception as e:
                        print(f"Falha ao responder {texto!r}: {e}")
            if updates:
                self.salvar()
        if not noturno and em_pausa(self.fim + timedelta(minutes=1), self.pausa_ini, self.pausa_fim):
            try:
                self.aviso_pausa()
            except Exception as e:
                print(f"Falha ao avisar a pausa: {e}")
        self.salvar()


def exemplo_ultimo():
    """Reenvia o resgate publicado mais recentemente, como ficaria o aviso.
    Não mexe no estado salvo."""
    mon = Monitor()
    itens = [resumir(d) for d in mon.consultar()]
    itens = [i for i in itens if disponivel_no_plano(i, mon.plano)]
    if not itens:
        return
    item = max(itens, key=lambda i: i.get("criado") or "")
    mon.tg.enviar(("🧪 <i>Exemplo: último resgate publicado</i>\n🆕 " + descrever(item), item.get("imagem")))
    print(f"Exemplo enviado: {item['nome']}")


def main():
    sys.stdout.reconfigure(line_buffering=True)  # logs aparecem na hora no GitHub
    if "--teste" in sys.argv:
        Telegram(
            env("TELEGRAM_BOT_TOKEN", obrigatorio=True), env("TELEGRAM_CHAT_ID", obrigatorio=True)
        ).enviar("✅ Teste do monitor de resgates: o Telegram está funcionando!")
        print("Mensagem de teste enviada.")
        try:
            exemplo_ultimo()
        except Exception as e:
            print(f"Não consegui mandar o exemplo: {e}")
        return
    Monitor().rodar(uma_vez="--uma-vez" in sys.argv)


if __name__ == "__main__":
    main()
