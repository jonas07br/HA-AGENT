"""Comunicacao com o modelo local pelo Ollama (endpoint /api/chat).

Usa so a biblioteca padrao (urllib), para ficar visivel o que vai e volta na rede.
"""

import json
import urllib.error
import urllib.request

from config import env


OLLAMA_URL = env("OLLAMA_URL")
OLLAMA_MODEL = env("OLLAMA_MODEL")
# o primeiro pedido carrega o modelo na memoria e pode demorar
TIMEOUT_SEGUNDOS = 120


class ErroLLM(Exception):
    """O modelo nao respondeu (Ollama fora do ar, timeout, resposta invalida)."""


def chamar_modelo(mensagens, tools=None):
    """Manda o historico da conversa ao modelo e devolve a mensagem de resposta.

    mensagens: lista de dicts {"role": ..., "content": ...}
    tools: lista de ferramentas no formato JSON Schema que o modelo pode chamar
    Retorna o dict "message" do Ollama, que pode ter "content" e/ou "tool_calls".
    """
    corpo = {
        "model": OLLAMA_MODEL,
        "messages": mensagens,
        # resposta inteira de uma vez, sem streaming
        "stream": False,
        # o qwen3 "pensa em voz alta" antes de responder; desligado fica mais rapido
        "think": False,
        # temperatura baixa: escolhas de tool mais estaveis. No padrao do modelo (~0.8)
        # o qwen2.5 as vezes sorteia outro token no lugar do marcador <tool_call> (a
        # chamada vira texto) ou comeca a resposta em chines.
        # num_ctx: o padrao do Ollama e pequeno e pode cortar o prompt com as tools.
        # Penalidades ficam no padrao (presence_penalty alta atrapalha o JSON das tool
        # calls, que repete nomes e chaves)
        "options": {"temperature": 0.2, "num_ctx": 16384},
    }
    if tools:
        corpo["tools"] = tools

    try:
        pedido = urllib.request.Request(
            f"{OLLAMA_URL}/api/chat",
            data=json.dumps(corpo).encode(),
            headers={"Content-Type": "application/json"},
        )
    except ValueError as erro:
        # OLLAMA_URL mal escrita (ex.: sem http://)
        raise ErroLLM(f"OLLAMA_URL invalida: {OLLAMA_URL!r}") from erro
    try:
        with urllib.request.urlopen(pedido, timeout=TIMEOUT_SEGUNDOS) as resposta:
            dados = json.load(resposta)
    except urllib.error.HTTPError as erro:
        # o Ollama explica o problema no corpo (ex.: modelo nao encontrado)
        raise ErroLLM(f"Ollama respondeu {erro.code}: {erro.read().decode()}") from erro
    except (urllib.error.URLError, TimeoutError) as erro:
        raise ErroLLM(f"Sem resposta do Ollama em {OLLAMA_URL}: {erro}") from erro

    if "message" not in dados:
        raise ErroLLM(f"Resposta inesperada do Ollama: {dados}")
    return dados["message"]
