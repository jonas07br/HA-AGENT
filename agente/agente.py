"""Nucleo do agente: o laco de tool calling com as tools reais.

Nao sabe de onde vem a mensagem (terminal, MQTT, WhatsApp). Recebe um texto e
devolve a resposta; quem chama cuida da entrada e da saida.

Antes de entregar a resposta final, o codigo confere se o texto do modelo bate com
o que as tools realmente executaram (ver verificar_resposta).
"""

import json
import re

import tools
from llm import chamar_modelo


PROMPT_SISTEMA = (
    "Voce e o assistente de uma casa inteligente e conversa pelo WhatsApp. "
    "Responda em portugues do Brasil, em frases curtas.\n"
    "Regras:\n"
    "- Use sempre as ferramentas para obter dados. Nunca invente valores.\n"
    "- Escrever 'liguei' ou 'desliguei' nao muda nada na casa. A unica forma de ligar ou "
    "desligar um dispositivo e chamar controlar_dispositivo ou acao_condicional.\n"
    "- So diga que ligou ou desligou algo depois que a ferramenta respondeu "
    "confirmado: true.\n"
    "- Se a ferramenta devolver erro ou aviso, explique o problema ao usuario.\n"
    "- Pedidos com condicao ('faz X se Y') usam UMA chamada de acao_condicional. "
    "Ela le o sensor, compara e executa sozinha. Depois, diga o valor lido e se a acao "
    "foi feita ou nao.\n"
    "- Se o pedido nao puder ser feito com as ferramentas, diga que nao consegue.\n"
    "Exemplos (valem para qualquer dispositivo e qualquer sensor):\n"
    "- 'Ta seco ai?' -> ler_sensor(nome=\"umidade\")\n"
    "- 'Como foi <sensor> nas ultimas N horas?' -> consultar_historico(sensor=<sensor>, horas=N)\n"
    "- 'Liga o ventilador se passar de 28' -> acao_condicional(sensor=\"temperatura\", "
    "operador=\"maior\", limite=28, dispositivo=\"ventilador\", acao=\"ligar\")\n"
    "- 'Liga a bomba se a umidade cair abaixo de 40' -> acao_condicional(sensor=\"umidade\", "
    "operador=\"menor\", limite=40, dispositivo=\"bomba\", acao=\"ligar\")\n"
)

# limite de idas e voltas com o modelo, para nao entrar em laco infinito
MAX_RODADAS = 5

# nome de uma tool seguido de "(": o modelo escreveu a chamada como texto
PADRAO_TOOL_EM_TEXTO = re.compile(
    r"\b(" + "|".join(tools.REGISTRO) + r")\s*\(", re.IGNORECASE
)
# frases em que o modelo afirma ter ligado ou desligado algo
PADRAO_ACAO_DISPOSITIVO = re.compile(
    r"\b(liguei|desliguei|ativei|desativei|acionei"
    r"|(foi|foram) (ligad|desligad|ativad|desativad|acionad)\w*)",
    re.IGNORECASE,
)
# frases em que o modelo afirma ter mudado o modo da casa
PADRAO_ACAO_MODO = re.compile(r"\b(mudei|alterei|coloquei|troquei)\b", re.IGNORECASE)

MENSAGEM_CORRECAO = (
    "[verificacao automatica] Sua ultima resposta foi rejeitada: {problemas}. "
    "Se uma acao precisa ser feita, chame a ferramenta agora, sem escrever o nome dela "
    "no texto. Se nao, responda ao usuario sem afirmar acoes que nao foram confirmadas."
)


# tools que ligam ou desligam dispositivos e devolvem "confirmado"
TOOLS_DE_DISPOSITIVO = ("controlar_dispositivo", "acao_condicional")


def _negada(texto, inicio):
    # "nao foi ativada" nao e uma afirmacao de acao: olha as palavras logo antes
    antes = texto[max(0, inicio - 6):inicio].lower()
    return "nao" in antes or "não" in antes


def _afirma(padrao, texto):
    return any(not _negada(texto, m.start()) for m in padrao.finditer(texto))


def verificar_resposta(texto, execucoes):
    """Compara o texto final do modelo com o que as tools executaram.

    execucoes: lista de (nome_da_tool, argumentos, resultado) desta conversa.
    Devolve a lista de problemas encontrados (vazia se estiver tudo certo).
    """
    problemas = []

    if PADRAO_TOOL_EM_TEXTO.search(texto):
        problemas.append("escreveu a chamada da ferramenta como texto em vez de chama-la")

    dispositivo_confirmado = any(
        nome in TOOLS_DE_DISPOSITIVO and resultado.get("confirmado") is True
        for nome, _, resultado in execucoes
    )
    if _afirma(PADRAO_ACAO_DISPOSITIVO, texto) and not dispositivo_confirmado:
        problemas.append("afirmou ligar ou desligar algo sem acao confirmada por ferramenta")

    modo_alterado = any(
        nome == "definir_modo" and "erro" not in resultado
        for nome, _, resultado in execucoes
    )
    if "modo" in texto.lower() and _afirma(PADRAO_ACAO_MODO, texto) and not modo_alterado:
        problemas.append("afirmou mudar o modo sem definir_modo executado")

    return problemas


def resposta_segura(execucoes):
    """Resposta montada pelo codigo quando o texto do modelo nao e confiavel."""
    feitas = [
        f"{resultado['dispositivo']} {resultado['estado']}"
        for nome, _, resultado in execucoes
        if nome in TOOLS_DE_DISPOSITIVO and resultado.get("confirmado") is True
    ]
    if feitas:
        return "Acoes confirmadas: " + ", ".join(feitas) + "."
    return "Nao consegui executar o pedido. Nenhuma acao foi feita; tente de novo."


def responder(texto, log=print, executar=tools.executar):
    """Processa uma mensagem do usuario e devolve a resposta em texto.

    log: funcao chamada a cada passo (pedido de tool, resultado, alertas).
    executar: funcao que roda as tools. O portao passa uma versao que segura as
    acoes que precisam de confirmacao; o padrao executa direto.
    Levanta llm.ErroLLM se o modelo nao responder.
    """
    mensagens = [
        {"role": "system", "content": PROMPT_SISTEMA},
        {"role": "user", "content": texto},
    ]
    lista_tools = tools.schemas()
    # tudo o que foi executado nesta conversa: a "verdade" para conferir a resposta
    execucoes = []
    # o modelo ganha no maximo uma chance de corrigir a resposta
    ja_corrigido = False

    for rodada in range(1, MAX_RODADAS + 1):
        resposta = chamar_modelo(mensagens, lista_tools)
        # a resposta do modelo entra no historico, inclusive os pedidos de tool
        mensagens.append(resposta)

        chamadas = resposta.get("tool_calls")
        if not chamadas:
            final = resposta.get("content", "").strip()
            problemas = verificar_resposta(final, execucoes)
            if not problemas:
                return final

            for problema in problemas:
                log(f"[alerta] {problema}: {final!r}")
            if ja_corrigido:
                log("[alerta] resposta descartada; usando resposta segura")
                return resposta_segura(execucoes)

            # devolve o problema ao modelo e da mais uma rodada
            ja_corrigido = True
            mensagens.append(
                {
                    "role": "user",
                    "content": MENSAGEM_CORRECAO.format(problemas="; ".join(problemas)),
                }
            )
            continue

        for chamada in chamadas:
            nome = chamada["function"]["name"]
            argumentos = chamada["function"].get("arguments") or {}
            log(f"[rodada {rodada}] modelo pediu: {nome}({argumentos})")

            resultado = executar(nome, argumentos)
            log(f"[rodada {rodada}] tool devolveu: {resultado}")
            execucoes.append((nome, argumentos, resultado))

            # acao sensivel segurada pelo portao: o laco para aqui e o usuario recebe
            # a pergunta de confirmacao escrita pelo codigo, nao uma frase do modelo
            if resultado.get("aguardando_confirmacao"):
                return resultado["pergunta"]

            mensagens.append(
                {
                    "role": "tool",
                    "tool_name": nome,
                    "content": json.dumps(resultado, ensure_ascii=False),
                }
            )

    return "Nao consegui concluir o pedido (muitas chamadas de ferramenta)."
