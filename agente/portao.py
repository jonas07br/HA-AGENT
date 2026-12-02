"""Portao de seguranca: tudo o que acontece ANTES do LLM.

Recebe (numero, texto) de qualquer transporte (MQTT ou terminal) e decide:
    1. numero nao autorizado         -> ignora, sem resposta
    2. passou do limite por minuto   -> avisa uma vez e ignora o resto
    3. ha uma acao aguardando "SIM"  -> executa, cancela ou deixa expirar
    4. comeca com "/"                -> comando direto, sem LLM (fallback)
    5. qualquer outro texto          -> agente LLM

Acoes que exigem confirmacao (regras em tools.precisa_confirmacao) nunca rodam
direto, venham do LLM ou de um comando "/": viram uma pendencia, e so o "SIM" do
mesmo numero, dentro do prazo, executa. O "SIM" nunca passa pelo modelo.
"""

import re
import time
import unicodedata
from collections import deque

import tools
from agente import responder
from config import env
from llm import ErroLLM


# numeros que podem usar o sistema, so digitos com DDI e DDD, separados por virgula
NUMEROS_AUTORIZADOS = {
    re.sub(r"\D", "", n) for n in env("NUMEROS_AUTORIZADOS").split(",") if n.strip()
}
LIMITE_POR_MINUTO = 6
PRAZO_CONFIRMACAO_SEGUNDOS = 60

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
        return f"{argumentos.get('acao')} a {argumentos.get('nome')}"
    if nome == "acao_condicional":
        sinal = "acima" if argumentos.get("operador") == "maior" else "abaixo"
        return (
            f"{argumentos.get('acao')} a {argumentos.get('dispositivo')} se a "
            f"{argumentos.get('sensor')} estiver {sinal} de {argumentos.get('limite')}"
        )
    if nome == "definir_modo":
        return f"mudar o modo da casa para '{argumentos.get('modo')}'"
    return f"executar {nome}"


def _executor(numero, log):
    """Executor de tools para este numero: segura o que precisa de confirmacao."""

    def executar(nome, argumentos):
        if tools.precisa_confirmacao(nome, argumentos):
            descricao = descrever(nome, argumentos)
            _pendentes[numero] = {
                "tool": nome,
                "argumentos": argumentos,
                "descricao": descricao,
                "expira": time.time() + PRAZO_CONFIRMACAO_SEGUNDOS,
            }
            log(f"[confirmacao] aguardando SIM para: {descricao}")
            return {
                "aguardando_confirmacao": True,
                "pergunta": (
                    f"Confirma {descricao}? Responda SIM em ate "
                    f"{PRAZO_CONFIRMACAO_SEGUNDOS} s."
                ),
            }
        return tools.executar(nome, argumentos)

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
        leitura = tools.executar("ler_sensor", {"nome": sensor})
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
    return "\n".join(partes)


def _comando(numero, texto, log):
    """Comandos com "/": caminho deterministico, sem LLM."""
    partes = texto[1:].strip().lower().split()
    if not partes or partes[0] in ("ajuda", "help"):
        return AJUDA
    comando, argumentos = partes[0], partes[1:]

    if comando == "status":
        return _status()

    if comando in ("ligar", "desligar") and len(argumentos) == 1:
        nome, args = "controlar_dispositivo", {"nome": argumentos[0], "acao": comando}
    elif comando == "modo" and len(argumentos) == 1:
        nome, args = "definir_modo", {"modo": argumentos[0]}
    else:
        return "Comando invalido. Use /ajuda."

    log(f"[comando] {nome}({args})")
    # mesmo executor do LLM: a bomba pede SIM aqui tambem
    resultado = _executor(numero, log)(nome, args)
    if resultado.get("aguardando_confirmacao"):
        return resultado["pergunta"]
    log(f"[comando] resultado: {resultado}")
    return formatar(nome, resultado)


def _tratar_pendente(numero, texto, log):
    """Devolve a resposta se a mensagem resolveu uma pendencia, ou None para seguir."""
    pendente = _pendentes.pop(numero, None)
    if pendente is None:
        return None

    resposta = _normalizar(texto)
    if time.time() > pendente["expira"]:
        log(f"[confirmacao] expirou: {pendente['descricao']}")
        if resposta == "sim":
            return f"O pedido para {pendente['descricao']} expirou. Nada foi feito; peca de novo."
        # pendencia vencida nao bloqueia uma mensagem nova; ela segue normalmente
        return None

    if resposta == "sim":
        log(f"[confirmacao] SIM recebido, executando: {pendente['descricao']}")
        resultado = tools.executar(pendente["tool"], pendente["argumentos"])
        log(f"[confirmacao] resultado: {resultado}")
        return formatar(pendente["tool"], resultado)

    log(f"[confirmacao] cancelada (resposta: {texto!r}): {pendente['descricao']}")
    if resposta in ("nao", "cancela", "cancelar"):
        return "Ok, cancelado."
    # qualquer outra mensagem cancela a pendencia e e tratada normalmente
    return None


def processar(numero, texto, log=print):
    """Ponto de entrada. Devolve o texto de resposta, ou None para nao responder."""
    numero = re.sub(r"\D", "", str(numero))
    texto = texto.strip()

    if numero not in NUMEROS_AUTORIZADOS:
        log(f"[bloqueado] numero nao autorizado: {numero}")
        return None

    if _excedeu_limite(numero):
        if numero in _avisados:
            log("[limite] mensagem ignorada")
            return None
        _avisados.add(numero)
        log("[limite] limite por minuto atingido; avisando")
        return f"Muitas mensagens. Limite de {LIMITE_POR_MINUTO} por minuto; aguarde um pouco."

    resposta = _tratar_pendente(numero, texto, log)
    if resposta is not None:
        return resposta

    if texto.startswith("/"):
        return _comando(numero, texto, log)

    try:
        return responder(texto, log=log, executar=_executor(numero, log))
    except ErroLLM as erro:
        # fallback: o modelo caiu, mas os comandos diretos continuam funcionando
        log(f"[fallback] modelo indisponivel: {erro}")
        return MENSAGEM_LLM_FORA
