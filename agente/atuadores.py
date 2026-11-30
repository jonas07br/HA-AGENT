"""Envio de comandos aos atuadores pelo MQTT.

O topico e montado aqui, a partir de uma lista fixa de dispositivos. Nenhum texto
vindo do modelo vira topico diretamente. Alem disso, a ACL do broker so deixa o
usuario "agente" publicar em casa/dispositivo/+/set.
"""

import threading

import paho.mqtt.client as mqtt

from config import env


MQTT_HOST = env("MQTT_HOST")
MQTT_PORT = int(env("MQTT_PORT"))
MQTT_USER = env("MQTT_USER")
MQTT_PASSWORD = env("MQTT_PASSWORD")

# allowlist de dispositivos que o agente pode comandar
DISPOSITIVOS = ("ventilador", "lampada", "bomba")
# traducao da acao em portugues para o payload que o simulador espera
PAYLOADS = {"ligar": "ON", "desligar": "OFF"}

TIMEOUT_CONEXAO = 5
TIMEOUT_PUBLICACAO = 3


class ErroMQTT(Exception):
    """Falha ao conectar ou publicar no broker."""


_cliente = None
_conectado = threading.Event()


def _ao_conectar(cliente, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        print(f"[mqtt] falha ao conectar: {reason_code}")
        return
    _conectado.set()


def _ao_desconectar(cliente, userdata, flags, reason_code, properties):
    _conectado.clear()


def conectar():
    """Conecta ao broker e deixa a thread de rede do paho rodando."""
    global _cliente
    _cliente = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="agente")
    _cliente.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    _cliente.on_connect = _ao_conectar
    _cliente.on_disconnect = _ao_desconectar
    try:
        _cliente.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
    except OSError as erro:
        raise ErroMQTT(f"broker inacessivel em {MQTT_HOST}:{MQTT_PORT}: {erro}") from erro
    _cliente.loop_start()
    if not _conectado.wait(TIMEOUT_CONEXAO):
        raise ErroMQTT("broker nao aceitou a conexao (usuario ou senha?)")


def desconectar():
    if _cliente is not None:
        _cliente.loop_stop()
        _cliente.disconnect()


def publicar_comando(nome, acao):
    """Publica ON/OFF para um dispositivo da allowlist. Levanta ErroMQTT se falhar."""
    # validacao repetida aqui de proposito: este modulo nao confia em quem chama
    if nome not in DISPOSITIVOS:
        raise ValueError(f"dispositivo nao permitido: {nome}")
    if acao not in PAYLOADS:
        raise ValueError(f"acao invalida: {acao}")
    if _cliente is None or not _conectado.is_set():
        raise ErroMQTT("sem conexao com o broker")

    topico = f"casa/dispositivo/{nome}/set"
    info = _cliente.publish(topico, PAYLOADS[acao], qos=1)
    try:
        info.wait_for_publish(TIMEOUT_PUBLICACAO)
    except (RuntimeError, ValueError) as erro:
        raise ErroMQTT(f"falha ao publicar em {topico}: {erro}") from erro
    if not info.is_published():
        raise ErroMQTT(f"broker nao confirmou a publicacao em {topico}")
