"""Conversa com o agente pelo terminal, usando o HA e o MQTT de verdade.

As mensagens passam pelo mesmo portao de seguranca do servico MQTT (numeros
autorizados, limite por minuto, confirmacao SIM e comandos "/"), entao da para
testar tudo isso sem WhatsApp. Precisa do HA, do broker, do simulador e do Ollama.

Uso:
    python chat_terminal.py                      (como o 1o numero autorizado)
    python chat_terminal.py --numero 5511999990000  (simula outro numero)
"""

import argparse
import time

import atuadores
import portao
from atuadores import ErroMQTT


def main():
    parser = argparse.ArgumentParser(description="Chat de terminal com o agente")
    parser.add_argument(
        "--numero",
        # sem --numero, usa um dos autorizados para o teste passar pelo portao
        default=sorted(portao.NUMEROS_AUTORIZADOS)[0],
        help="numero que o terminal finge ser (para testar bloqueio e confirmacao)",
    )
    args = parser.parse_args()

    try:
        atuadores.conectar()
    except ErroMQTT as erro:
        raise SystemExit(f"[erro] {erro}")
    print(f"Conectado ao broker, falando como {args.numero}.")
    print("Pergunte algo (ex.: 'ta quente ai?'). /ajuda para os comandos, /sair para sair.")

    try:
        while True:
            try:
                texto = input("\nvoce> ").strip()
            except (KeyboardInterrupt, EOFError):
                print()
                break
            if not texto:
                continue
            # unico comando so do terminal; o resto vai para o portao, como no WhatsApp
            if texto.lower() in ("/sair", "/exit"):
                break

            # timer so para testes: mede do envio da mensagem ate a resposta final
            inicio = time.perf_counter()

            def log(linha):
                # cada passo mostra o tempo decorrido, para ver onde o tempo vai
                print(f"  [{time.perf_counter() - inicio:5.1f}s] {linha}")

            resposta = portao.processar(args.numero, texto, log=log)
            if resposta is None:
                print("agente> (sem resposta: mensagem ignorada pelo portao)")
            else:
                print(f"agente> {resposta}")
            print(f"  [tempo total: {time.perf_counter() - inicio:.1f}s]")
    finally:
        atuadores.desconectar()


if __name__ == "__main__":
    main()
