"""Portao de seguranca: tudo o que acontece ANTES do LLM.
Recebe (numero, texto) de qualquer transporte (MQTT ou terminal) e decide:
    1. numero nao autorizado -> ignora, sem resposta
    2. passou do limite por minuto -> avisa uma vez e ignora o resto
    3. ha uma acao aguardando "SIM" -> executa, cancela ou deixa expirar
    4. comeca com "/" -> comando direto, sem LLM (fallback)
    5. qualquer outro texto -> agente LLM
"""

import json
import random
import re
import time
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path

import tools
from agente import responder
from config import env
from llm import ErroLLM


# LIDs do WhatsApp que podem usar o sistema, so digitos, separados por virgula
NUMEROS_AUTORIZADOS = {
    re.sub(r"\D", "", n) for n in env("NUMEROS_AUTORIZADOS").split(",") if n.strip()
}
LIMITE_POR_MINUTO = 6
PRAZO_CONFIRMACAO_SEGUNDOS = 60

LIMITES_MINUTOS = {"bomba": 10, "ventilador": 60}

ESPERA_COMANDO_MIN = 1.0
ESPERA_COMANDO_MAX = 3.0

ARQUIVO_AUDITORIA = Path(__file__).parent / "logs" / "auditoria.jsonl"

TAMANHO_MAX_TEXTO = 500

MENSAGEM_LLM_FORA = (
    "O assistente inteligente esta indisponivel agora. Os alertas automaticos continuam "
    "funcionando. Use os comandos diretos: /ajuda"
)
AJUDA = (
    "Comandos diretos (funcionam mesmo sem o assistente):\n"
    "/status - sensores, dispositivos e modo\n"
    "/ligar <ventilador|lampada|bomba>\n"
    "/desligar <ventilador|lampada|bomba>\n"
    "/modo <normal|dormir|ausente|estufa>\n"
    "Ou escreva normalmente, ex.: 'ta quente ai?'"
)

# numero -> horarios das mensagens recentes (para o limite por minuto)
_historico_msgs = {}
# numeros que ja receberam o aviso de limite nesta janela
_avisados = set()
# numero -> acao aguardando confirmacao
_pendentes = {}


def _normalizar(texto):
    # "Sim!", "SIM", " sím " -> "sim"
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", sem_acento.lower())


def _excedeu_limite(numero):
    agora = time.time()
    janela = _historico_msgs.setdefault(numero, deque())
    # descarta o que saiu da janela de 60 s
    while janela and agora - janela[0] > 60:
        janela.popleft()
    if not janela:
        _avisados.discard(numero)
    janela.append(agora)
    return len(janela) > LIMITE_POR_MINUTO


def descrever(nome, argumentos):
    """Descricao da acao em portugues, montada pelo codigo, para a pergunta de SIM."""
    if nome == "controlar_dispositivo":
        return f"{argumentos.get('acao')} a {argumentos.get('dispositivo')}"
    if nome == "acao_condicional":
        sinal = "acima" if argumentos.get("operador") == "maior" else "abaixo"
        return (
            f"{argumentos.get('acao')} a {argumentos.get('dispositivo')} se a "
            f"{argumentos.get('sensor')} estiver {sinal} de {argumentos.get('limite')}"
        )
    if nome == "definir_modo":
        return f"mudar o modo da casa para '{argumentos.get('modo')}'"
    return f"executar {nome}"


def _aviso_limite(argumentos):
    """Ex.: " Desligamento automatico em 10 min." quando o pedido liga algo com limite."""
    dispositivo = argumentos.get("dispositivo")
    if argumentos.get("acao") != "ligar" or dispositivo not in LIMITES_MINUTOS:
        return ""
    return f" Desligamento automatico em {LIMITES_MINUTOS[dispositivo]} min."


def _auditar(registro, log):
    """Acrescenta o registro ao log de auditoria. Uma falha aqui nao derruba a resposta."""
    try:
        ARQUIVO_AUDITORIA.parent.mkdir(exist_ok=True)
        with open(ARQUIVO_AUDITORIA, "a", encoding="utf-8") as arquivo:
            arquivo.write(json.dumps(registro, ensure_ascii=False, default=str) + "\n")
    except OSError as erro:
        log(f"[auditoria] falha ao gravar: {erro}")


def _executor(numero, log, acoes):
    """Executor de tools para este numero: segura o que precisa de confirmacao.

    Cada chamada (o que o agente entendeu) e o resultado (o que foi executado)
    entram na lista `acoes`, que vai para o log de auditoria.
    """

    def executar(nome, argumentos):
        # "luz" -> "lampada" antes de tudo: a pendencia, a pergunta e o log usam o nome oficial
        argumentos = tools.normalizar_argumentos(argumentos)
        if tools.precisa_confirmacao(nome, argumentos):
            descricao = descrever(nome, argumentos)
            _pendentes[numero] = {
                "tool": nome,
                "argumentos": argumentos,
                "descricao": descricao,
                "expira": time.time() + PRAZO_CONFIRMACAO_SEGUNDOS,
            }
            log(f"[confirmacao] aguardando SIM para: {descricao}")
            acoes.append({"tool": nome, "argumentos": argumentos, "aguardando_confirmacao": True})
            return {
                "aguardando_confirmacao": True,
                "pergunta": (
                    f"Confirma {descricao}?{_aviso_limite(argumentos)} Responda SIM em ate "
                    f"{PRAZO_CONFIRMACAO_SEGUNDOS} s."
                ),
            }
        resultado = tools.executar(nome, argumentos, numero=numero)
        acoes.append({"tool": nome, "argumentos": argumentos, "resultado": resultado})
        return resultado

    return executar


def formatar(nome, resultado):
    """Texto para o usuario a partir do resultado de uma tool, sem LLM."""
    if "erro" in resultado:
        return f"Nao foi possivel: {resultado['erro']}"
    if nome in ("controlar_dispositivo", "acao_condicional"):
        if resultado.get("condicao_verdadeira") is False:
            return f"Condicao nao atendida ({resultado['condicao']}). Nada foi feito."
        if resultado.get("confirmado"):
            return f"Feito. {resultado['dispositivo'].capitalize()}: {resultado['estado']}."
        return f"Comando enviado, mas o {resultado.get('dispositivo')} nao confirmou."
    if nome == "definir_modo":
        return f"Feito: modo da casa agora e '{resultado['modo_da_casa']}'."
    return str(resultado)


def _status():
    partes = []
    for sensor in tools.SENSORES:
        leitura = tools.executar("ler_sensor", {"sensor": sensor})
        if "erro" in leitura:
            partes.append(f"{sensor}: indisponivel")
        else:
            partes.append(f"{sensor}: {leitura['valor']} {leitura['unidade']}")
    estado = tools.executar("listar_dispositivos", {})
    if "erro" in estado:
        partes.append(f"dispositivos: {estado['erro']}")
    else:
        for nome, situacao in estado["dispositivos"].items():
            partes.append(f"{nome}: {situacao}")
        partes.append(f"modo: {estado['modo_da_casa']}")
    presenca = tools.executar("ver_presenca", {})
    if "erro" in presenca:
        partes.append("presenca: indisponivel")
    else:
        for nome, situacao in presenca["pessoas"].items():
            partes.append(f"{nome}: {situacao['local']}")
    return "\n".join(partes)


def _comando(numero, texto, log, acoes):
    """Comandos com "/": caminho deterministico, sem LLM."""
    partes = texto[1:].strip().lower().split()
    if not partes or partes[0] in ("ajuda", "help"):
        return AJUDA
    comando, argumentos = partes[0], partes[1:]

    if comando == "status":
        return _status()

    if comando in ("ligar", "desligar") and len(argumentos) == 1:
        nome, args = "controlar_dispositivo", {"dispositivo": argumentos[0], "acao": comando}
    elif comando == "modo" and len(argumentos) == 1:
        nome, args = "definir_modo", {"modo": argumentos[0]}
    else:
        return "Comando invalido. Use /ajuda."

    log(f"[comando] {nome}({args})")
    # mesmo executor do LLM: a bomba pede SIM aqui tambem
    resultado = _executor(numero, log, acoes)(nome, args)
    if resultado.get("aguardando_confirmacao"):
        return resultado["pergunta"]
    log(f"[comando] resultado: {resultado}")
    return formatar(nome, resultado)


def _tratar_pendente(numero, texto, log, registro):
    """Devolve a resposta se a mensagem resolveu uma pendencia, ou None para seguir."""
    pendente = _pendentes.pop(numero, None)
    if pendente is None:
        return None

    resposta = _normalizar(texto)
    if time.time() > pendente["expira"]:
        log(f"[confirmacao] expirou: {pendente['descricao']}")
        registro["confirmacao"] = {"acao": pendente["descricao"], "desfecho": "expirou"}
        if resposta == "sim":
            return f"O pedido para {pendente['descricao']} expirou. Nada foi feito; peca de novo."
        # pendencia vencida nao bloqueia uma mensagem nova; ela segue normalmente
        return None

    if resposta == "sim":
        log(f"[confirmacao] SIM recebido, executando: {pendente['descricao']}")
        registro["confirmacao"] = {"acao": pendente["descricao"], "desfecho": "confirmada"}
        resultado = tools.executar(pendente["tool"], pendente["argumentos"], numero=numero)
        registro["acoes"].append(
            {"tool": pendente["tool"], "argumentos": pendente["argumentos"], "resultado": resultado}
        )
        log(f"[confirmacao] resultado: {resultado}")
        return formatar(pendente["tool"], resultado)

    log(f"[confirmacao] cancelada (resposta: {texto!r}): {pendente['descricao']}")
    registro["confirmacao"] = {"acao": pendente["descricao"], "desfecho": "cancelada"}
    if resposta in ("nao", "cancela", "cancelar"):
        return "Ok, cancelado."
    # qualquer outra mensagem cancela a pendencia e e tratada normalmente
    return None


def _decidir(numero, texto, log, registro):
    """Escolhe o caminho da mensagem e anota em registro["caminho"]."""
    if numero not in NUMEROS_AUTORIZADOS:
        registro["caminho"] = "bloqueado"
        log(f"[bloqueado] numero nao autorizado: {numero}")
        return None

    if _excedeu_limite(numero):
        registro["caminho"] = "limite"
        if numero in _avisados:
            log("[limite] mensagem ignorada")
            return None
        _avisados.add(numero)
        log("[limite] limite por minuto atingido; avisando")
        return f"Muitas mensagens. Limite de {LIMITE_POR_MINUTO} por minuto; aguarde um pouco."

    resposta = _tratar_pendente(numero, texto, log, registro)
    if resposta is not None:
        registro["caminho"] = "confirmacao"
        return resposta

    if texto.startswith("/"):
        registro["caminho"] = "comando"
        resposta = _comando(numero, texto, log, registro["acoes"])
        espera = random.uniform(ESPERA_COMANDO_MIN, ESPERA_COMANDO_MAX)
        log(f"[comando] aguardando {espera:.1f}s antes de responder")
        time.sleep(espera)
        return resposta

    registro["caminho"] = "llm"
    try:
        return responder(texto, log=log, executar=_executor(numero, log, registro["acoes"]))
    except ErroLLM as erro:
        # fallback: o modelo caiu, mas os comandos diretos continuam funcionando
        registro["caminho"] = "llm_indisponivel"
        log(f"[fallback] modelo indisponivel: {erro}")
        return MENSAGEM_LLM_FORA


def processar(numero, texto, log=print):
    """Ponto de entrada. Devolve o texto de resposta, ou None para nao responder."""
    numero = re.sub(r"\D", "", str(numero))
    texto = texto.strip()
    inicio = time.perf_counter()
    registro = {
        "quando": datetime.now().isoformat(timespec="seconds"),
        "numero": numero,
        "texto": texto[:TAMANHO_MAX_TEXTO],
        "caminho": None,
        "acoes": [],
        "resposta": None,
    }
    try:
        resposta = _decidir(numero, texto, log, registro)
        registro["resposta"] = resposta[:TAMANHO_MAX_TEXTO] if resposta else None
        return resposta
    except Exception as erro:
        # o erro sobe para quem chamou, mas fica registrado antes
        registro["erro"] = f"{type(erro).__name__}: {erro}"
        raise
    finally:
        # "finally" garante a linha de auditoria em todos os caminhos, ate no erro
        registro["duracao_s"] = round(time.perf_counter() - inicio, 2)
        _auditar(registro, log)
