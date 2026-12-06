"""Nucleo do agente: o laco de tool calling com as tools reais.

Nao sabe de onde vem a mensagem (terminal, MQTT, WhatsApp). Recebe um texto e
devolve a resposta; quem chama cuida da entrada e da saida.
"""

import json

import tools
from llm import chamar_modelo


PROMPT_SISTEMA = (
    "Você é o assistente de uma casa inteligente no WhatsApp. "
    "Responda em português do Brasil, curto e gentil, sem markdown.\n\n"

    "REGRA PRINCIPAL: só a ferramenta muda a casa. Só diga que fez algo se a "
    "ferramenta respondeu confirmado: true ou criado: true. Se vier ja_estava: true, "
    "diga que já estava assim.\n\n"

    + tools.descrever_para_prompt().strip() + "\n\n"

    "Regras:\n"
    "- Valores da casa: sempre consulte a ferramenta. Nunca invente.\n"
    "- Saudação ou agradecimento: responda sem ferramenta.\n"
    "- Faltou informação (qual dispositivo, qual valor): pergunte.\n"
    "- 'Faz X se Y': uma chamada de acao_condicional; depois diga o valor lido e se fez.\n"
    "- 'Me avisa quando Y': criar_alerta (só avisa, não liga nada).\n"
    "- 'Faz X quando Y' no futuro: diga que não consegue; ofereça checar agora ou criar alerta.\n"
    "- Erro da ferramenta: explique o problema.\n\n"

    "Exemplos:\n"
    "- 'Liga a luz' -> controlar_dispositivo, dispositivo = lampada, acao = ligar\n"
    "- 'Tá seco aí?' -> ler_sensor, sensor = umidade\n"
    "- 'Vai chover?' -> ler_sensor, sensor = pressao\n"
    "- 'Liga o ventilador se passar de 28' -> acao_condicional, sensor = temperatura, "
    "operador = maior, limite = 28, dispositivo = ventilador, acao = ligar\n"
    "- 'Me avisa quando a umidade cair abaixo de 40' -> criar_alerta, sensor = umidade, "
    "operador = menor, limite = 40\n"
    "- 'Liga a geladeira' -> sem ferramenta; diga que não existe e mostre os disponíveis\n"
    "- 'Valeu!' -> sem ferramenta\n"
    "- 'vou dormir' -> definir_modo, modo = dormir\n\n"

    "Responda sempre em português do Brasil."
)

# limite de idas e voltas com o modelo, para nao entrar em laco infinito
MAX_RODADAS = 5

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

    for rodada in range(1, MAX_RODADAS + 1):
        resposta = chamar_modelo(mensagens, lista_tools)
        # a resposta do modelo entra no historico, inclusive os pedidos de tool
        mensagens.append(resposta)

        chamadas = resposta.get("tool_calls")
        if not chamadas:
            return resposta.get("content", "").strip()

        for chamada in chamadas:
            nome = chamada["function"]["name"]
            argumentos = chamada["function"].get("arguments") or {}
            log(f"[rodada {rodada}] modelo pediu: {nome}({argumentos})")

            resultado = executar(nome, argumentos)
            log(f"[rodada {rodada}] tool devolveu: {resultado}")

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
