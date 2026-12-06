"""Servico do agente: escuta bot/entrada, responde em bot/saida.

O processamento (que chama o modelo e pode levar varios segundos) roda na thread
principal, uma mensagem por vez, para nao travar a thread de rede do paho.

Uso: python servico_mqtt.py
"""

import json
import queue
import threading
import time
from collections import deque
from datetime import datetime

import paho.mqtt.client as mqtt

import alertas
import atuadores
import portao
import tools
from atuadores import ErroMQTT
from config import env


MQTT_HOST = env("MQTT_HOST")
MQTT_PORT = int(env("MQTT_PORT"))
MQTT_USER = env("MQTT_USER")
MQTT_PASSWORD = env("MQTT_PASSWORD")

TOPICO_ENTRADA = "bot/entrada"
TOPICO_SAIDA = "bot/saida"
CAMPOS_OBRIGATORIOS = ("id", "numero", "texto", "timestamp")

#evita executar pedidos velhos fora de contexto
IDADE_MAXIMA_SEGUNDOS = 120

# quantos ids recentes guardar para descartar duplicatas (o QoS 1 pode repetir)
IDS_LEMBRADOS = 200

_fila = queue.Queue()
_ids_vistos = deque(maxlen=IDS_LEMBRADOS)
_conectado = threading.Event()


def log(texto):
    print(f"{datetime.now():%H:%M:%S} {texto}", flush=True)


def ao_conectar(cliente, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        log(f"[mqtt] falha ao conectar: {reason_code}")
        return
    # assina de novo a cada (re)conexao
    cliente.subscribe(TOPICO_ENTRADA, qos=1)
    _conectado.set()
    log(f"[mqtt] conectado; escutando {TOPICO_ENTRADA}")


def ao_desconectar(cliente, userdata, flags, reason_code, properties):
    _conectado.clear()
    log(f"[mqtt] desconectado: {reason_code}")


def ao_receber(cliente, userdata, msg):
    # roda na thread de rede: so valida e enfileira, nunca chama o modelo aqui
    try:
        dados = json.loads(msg.payload.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        log(f"[entrada] ignorada, JSON invalido: {msg.payload[:100]!r}")
        return
    if not isinstance(dados, dict) or any(c not in dados for c in CAMPOS_OBRIGATORIOS):
        log(f"[entrada] ignorada, faltam campos {CAMPOS_OBRIGATORIOS}: {dados!r}")
        return
    _fila.put(dados)


def publicar_resposta(cliente, numero, texto, id_entrada):
    payload = {
        "numero": numero,
        "texto": texto,
        "origem": "agente",
        "em_resposta_a": id_entrada,
    }
    cliente.publish(TOPICO_SAIDA, json.dumps(payload, ensure_ascii=False), qos=1)


def verificar_alertas(cliente):
    """Confere os alertas criados pelos usuarios e avisa os que dispararam."""
    try:
        disparados = alertas.verificar(
            lambda sensor: tools.executar("ler_sensor", {"sensor": sensor}),
            log=lambda linha: log(linha),
        )
    except Exception as erro:
        # uma falha aqui nao pode parar o atendimento das mensagens
        log(f"[alerta] [erro] {type(erro).__name__}: {erro}")
        return
    for numero, texto in disparados:
        # aviso espontaneo: nao responde a nenhuma mensagem
        payload = {"numero": numero, "texto": texto, "origem": "alerta_usuario"}
        cliente.publish(TOPICO_SAIDA, json.dumps(payload, ensure_ascii=False), qos=1)


def processar(cliente, dados):
    id_msg = str(dados["id"])
    numero = str(dados["numero"])
    texto = str(dados["texto"]).strip()

    if id_msg in _ids_vistos:
        log(f"[{numero}] duplicada, ignorada (id {id_msg})")
        return
    _ids_vistos.append(id_msg)

    try:
        idade = time.time() - float(dados["timestamp"])
    except (TypeError, ValueError):
        log(f"[{numero}] timestamp invalido, ignorada: {dados['timestamp']!r}")
        return
    if idade > IDADE_MAXIMA_SEGUNDOS:
        log(f"[{numero}] antiga ({idade:.0f}s), ignorada: {texto!r}")
        return

    if not texto:
        return

    log(f"[{numero}] recebeu: {texto!r}")
    inicio = time.perf_counter()
    # o portao decide: ignorar, comando direto, confirmacao ou agente LLM
    try:
        resposta = portao.processar(numero, texto, log=lambda linha: log(f"[{numero}]   {linha}"))
    except Exception as erro:
        # um erro inesperado numa mensagem nao pode derrubar o servico inteiro
        log(f"[{numero}] [erro] {type(erro).__name__}: {erro}")
        resposta = "Ocorreu um erro interno ao processar sua mensagem. Tente de novo."
    if resposta is None:
        # numero nao autorizado ou acima do limite: nao responde nada
        return

    publicar_resposta(cliente, numero, resposta, id_msg)
    log(f"[{numero}] respondeu em {time.perf_counter() - inicio:.1f}s: {resposta!r}")


def main():
    # conexao usada pelas tools para comandar os dispositivos
    try:
        atuadores.conectar()
    except ErroMQTT as erro:
        raise SystemExit(f"[erro] {erro}")

    # conexao do servico: recebe em bot/entrada e responde em bot/saida
    cliente = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="agente-servico")
    cliente.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    cliente.on_connect = ao_conectar
    cliente.on_disconnect = ao_desconectar
    cliente.on_message = ao_receber
    try:
        cliente.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
    except OSError as erro:
        raise SystemExit(f"[erro] broker inacessivel: {erro}")
    cliente.loop_start()

    log("[servico] agente rodando. Ctrl+C para sair.")
    proxima_verificacao = time.monotonic()
    try:
        while True:
            # os alertas sao conferidos nesta mesma thread, entre uma mensagem e outra,
            # para o arquivo de alertas nunca ser mexido por duas threads ao mesmo tempo
            if time.monotonic() >= proxima_verificacao:
                verificar_alertas(cliente)
                proxima_verificacao = time.monotonic() + alertas.VERIFICAR_A_CADA_SEGUNDOS
            # timeout para o Ctrl+C ser atendido mesmo com a fila vazia
            try:
                dados = _fila.get(timeout=1)
            except queue.Empty:
                continue
            processar(cliente, dados)
    except KeyboardInterrupt:
        log("[servico] encerrando")
    finally:
        cliente.loop_stop()
        cliente.disconnect()
        atuadores.desconectar()


if __name__ == "__main__":
    main()
