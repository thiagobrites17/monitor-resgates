"""
Monitor de resgates do Sócio 5 Estrelas (app Nação Azul).

Consulta as coleções do Firestore usadas pelo app e avisa no Telegram:
  - quando aparece um item novo (com o horário de abertura);
  - alguns minutos antes de um item abrir;
  - quando um item esgotado volta a ter estoque.

Configuração por variáveis de ambiente (no GitHub ficam em Secrets):
  FIREBASE_API_KEY        chave AIzaSy... usada pelo app (obrigatória)
  FIREBASE_REFRESH_TOKEN  refresh token do seu login no app (obrigatória)
  TELEGRAM_BOT_TOKEN      token do bot criado no @BotFather (obrigatória)
  TELEGRAM_CHAT_ID        seu chat id no Telegram (obrigatória)
  ANDROID_PACKAGE         opcional: valor do cabeçalho X-Android-Package
  ANDROID_CERT            opcional: valor do cabeçalho X-Android-Cert
  COLECOES                opcional: padrão "Reward" (ex.: "Reward,Sweepstake")
  PLANO                   opcional: ex. "CABULOSO MAX" para ignorar itens
                          que não estão disponíveis no seu plano
  MINUTOS_LEMBRETE        opcional: padrão 10
  ARQUIVO_ESTADO          opcional: padrão "state/estado.json"

Uso:
  python monitor.py           roda uma checagem
  python monitor.py --teste   só manda uma mensagem de teste no Telegram
"""

import json
import os
import sys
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


# ----------------------------------------------------------------- utilidades
def env(nome, padrao=None, obrigatorio=False):
    valor = os.environ.get(nome, "").strip()
    if not valor:
        if obrigatorio:
            sys.exit(f"ERRO: variável {nome} não configurada.")
        return padrao
    return valor


def mascarar(valor):
    """Esconde um segredo nos logs do GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") and valor:
        print(f"::add-mask::{valor}")


def http_json(url, dados=None, cabecalhos=None, form=False, tentativas=3):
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
    for _ in range(tentativas):
        req = urllib.request.Request(url, data=corpo, headers=cabecalhos)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detalhe = e.read().decode(errors="replace")[:500]
            # erros 4xx não melhoram tentando de novo
            if 400 <= e.code < 500:
                raise RuntimeError(f"HTTP {e.code}: {detalhe}") from None
            ultimo_erro = RuntimeError(f"HTTP {e.code}: {detalhe}")
        except urllib.error.URLError as e:
            ultimo_erro = RuntimeError(f"Falha de rede: {e.reason}")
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


def fmt_duracao(delta):
    minutos = int(delta.total_seconds() // 60)
    if minutos < 60:
        return f"{minutos} min"
    horas, minutos = divmod(minutos, 60)
    if horas < 48:
        return f"{horas}h{minutos:02d}"
    return f"{horas // 24} dias"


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
    pacote = env("ANDROID_PACKAGE")
    cert = env("ANDROID_CERT")
    if pacote:
        cab["X-Android-Package"] = pacote
    if cert:
        cab["X-Android-Cert"] = cert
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
    resp = http_json(
        URL_QUERY, consulta, cabecalhos={"Authorization": f"Bearer {id_token}"}
    )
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

    # pega o lote ativo mais relevante (o que abre primeiro e ainda vale)
    lote = {}
    validos = [r for r in registros if isinstance(r, dict) and r.get("Active__c", True)]
    if validos:
        validos.sort(key=lambda r: para_data(r.get("StartDate__c")) or datetime.max.replace(tzinfo=timezone.utc))
        lote = validos[0]

    inicio = para_data(lote.get("StartDate__c") or c.get("StartDate__c"))
    fim = para_data(lote.get("CloseDate__c") or c.get("EndDate__c"))
    restante = lote.get("Remaining__c")
    if restante is None:
        restante = sum(int(r.get("Remaining__c") or 0) for r in validos) if validos else None

    return {
        "id": c.get("Id") or doc["path"].rsplit("/", 1)[-1],
        "colecao": doc["colecao"],
        "nome": c.get("FullName__c") or c.get("Name") or "(sem nome)",
        "estrelas": c.get("Points__c"),
        "secao": c.get("DisplaySection__c"),
        "inicio": inicio.isoformat() if inicio else None,
        "fim": fim.isoformat() if fim else None,
        "quantidade": lote.get("Quantity__c"),
        "restante": restante,
        "limite": lote.get("LimitUser__c") or c.get("LimitUser__c"),
        "planos": c.get("LoyaltyAvailable__c") or "",
        "criado": doc.get("criado"),
        "imagem": c.get("ImageUrl__c"),
    }


def disponivel_no_plano(item, plano):
    if not plano or not item["planos"]:
        return True
    planos = [p.strip().upper() for p in item["planos"].split(";")]
    return plano.strip().upper() in planos


def descrever(item):
    if item["colecao"] == "Sweepstake":
        tipo = "Sorteio"
    else:
        tipo = f"Resgate ({item['secao']})" if item.get("secao") else "Resgate"
    linhas = [f"<b>{tipo}: {escapar(item['nome'])}</b>"]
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
    return "\n".join(linhas)


def escapar(texto):
    return (
        str(texto).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


# ---------------------------------------------------------------- Telegram
def enviar_telegram(texto):
    token = env("TELEGRAM_BOT_TOKEN", obrigatorio=True)
    chat = env("TELEGRAM_CHAT_ID", obrigatorio=True)
    mascarar(token)
    http_json(
        f"https://api.telegram.org/bot{token}/sendMessage",
        {
            "chat_id": chat,
            "text": texto,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


# ------------------------------------------------------------------ estado
def carregar_estado(caminho):
    try:
        with open(caminho, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def salvar_estado(caminho, estado):
    os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)
    os.replace(tmp, caminho)


# ---------------------------------------------------------------- principal
def checar(itens, estado, agora, minutos_lembrete, plano):
    """Compara os itens atuais com o estado salvo. Devolve (mensagens, novo_estado)."""
    primeira_vez = not estado or "itens" not in estado
    anteriores = (estado or {}).get("itens", {})
    novo = {"itens": {}, "atualizado": agora.isoformat()}
    mensagens = []

    for item in itens:
        if not disponivel_no_plano(item, plano):
            continue
        chave = f"{item['colecao']}/{item['id']}"
        antes = anteriores.get(chave)
        inicio = para_data(item["inicio"])
        registro = dict(item)
        registro["lembrado"] = bool(antes and antes.get("lembrado"))

        if antes is None and not primeira_vez:
            texto = "🆕 " + descrever(item)
            criado = para_data(item["criado"])
            if inicio and inicio > agora:
                texto += f"\n⏳ Abre em {fmt_duracao(inicio - agora)}"
                if criado:
                    texto += f" (publicado {fmt_duracao(inicio - criado)} antes de abrir)"
            elif inicio:
                texto += "\n✅ Já está aberto!"
            mensagens.append(texto)
        elif antes is not None:
            antes_rest = antes.get("restante")
            agora_rest = item.get("restante")
            if (
                antes_rest is not None
                and agora_rest is not None
                and antes_rest <= 0 < agora_rest
            ):
                mensagens.append("🔁 Voltou estoque!\n" + descrever(item))
            elif antes.get("inicio") != item["inicio"] and inicio and inicio > agora:
                mensagens.append("📅 Horário alterado\n" + descrever(item))
                registro["lembrado"] = False

        # lembrete antes de abrir
        if (
            inicio
            and not registro["lembrado"]
            and agora < inicio <= agora + timedelta(minutes=minutos_lembrete)
        ):
            falta = max(1, int((inicio - agora).total_seconds() // 60))
            mensagens.append(f"⏰ Abre em ~{falta} min!\n" + descrever(item))
            registro["lembrado"] = True
        elif inicio and inicio <= agora:
            registro["lembrado"] = True

        novo["itens"][chave] = registro

    if primeira_vez:
        futuros = [
            i for i in novo["itens"].values()
            if para_data(i["inicio"]) and para_data(i["inicio"]) > agora
        ]
        por_secao = {}
        for i in novo["itens"].values():
            nome_secao = "Sorteios" if i["colecao"] == "Sweepstake" else (i.get("secao") or "Sem seção")
            por_secao[nome_secao] = por_secao.get(nome_secao, 0) + 1
        resumo = (
            f"✅ Monitor de resgates ativo.\n"
            f"{len(novo['itens'])} itens ativos agora:\n"
            + "\n".join(f"• {escapar(s)}: {n}" for s, n in sorted(por_secao.items()))
        )
        if futuros:
            resumo += "\n\nAinda vão abrir:\n" + "\n".join(
                f"• {escapar(i['nome'])} — {fmt_data(para_data(i['inicio']))}"
                for i in sorted(futuros, key=lambda i: i["inicio"])
            )
        mensagens.insert(0, resumo)

    return mensagens, novo


def main():
    if "--teste" in sys.argv:
        enviar_telegram("✅ Teste do monitor de resgates: o Telegram está funcionando!")
        print("Mensagem de teste enviada.")
        return

    api_key = env("FIREBASE_API_KEY", obrigatorio=True)
    refresh = env("FIREBASE_REFRESH_TOKEN", obrigatorio=True)
    mascarar(api_key)
    mascarar(refresh)
    colecoes = [c.strip() for c in env("COLECOES", "Reward").split(",") if c.strip()]
    plano = env("PLANO")
    minutos = int(env("MINUTOS_LEMBRETE", "10"))
    caminho = env("ARQUIVO_ESTADO", "state/estado.json")

    try:
        id_token = obter_id_token(api_key, refresh)
        docs = []
        for col in colecoes:
            docs.extend(consultar_colecao(id_token, col))
    except Exception as e:  # avisa uma vez se o login parar de funcionar
        estado = carregar_estado(caminho) or {}
        print(f"Falha ao consultar: {e}")
        if not estado.get("erro_avisado"):
            try:
                enviar_telegram(
                    "⚠️ O monitor de resgates não conseguiu consultar o app.\n"
                    "Pode ser que o login tenha expirado. Veja os logs no GitHub."
                )
            except Exception as e2:
                print(f"Também falhou ao avisar no Telegram: {e2}")
            estado["erro_avisado"] = True
            salvar_estado(caminho, estado)
        sys.exit(1)

    itens = [resumir(d) for d in docs]
    agora = datetime.now(timezone.utc)
    mensagens, novo_estado = checar(
        itens, carregar_estado(caminho), agora, minutos, plano
    )

    for m in mensagens:
        enviar_telegram(m)
    salvar_estado(caminho, novo_estado)
    print(f"{len(itens)} itens consultados, {len(mensagens)} avisos enviados.")


if __name__ == "__main__":
    main()
