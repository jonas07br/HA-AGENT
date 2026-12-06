"""Alertas personalizados ("me avisa quando a umidade cair abaixo de 40%").

O agente cria o alerta pela tool criar_alerta (tools.py); o servico_mqtt confere
os alertas a cada VERIFICAR_A_CADA_SEGUNDOS e avisa o numero que pediu.

Cada alerta dispara uma vez e e apagado. Os alertas ficam num arquivo JSON, para
nao se perderem se o agente reiniciar e para que um alerta criado pelo
chat_terminal tambem seja conferido pelo servico. Este modulo nao conhece o HA:
quem le os sensores e a funcao `ler` passada para verificar().
"""

import json
import time
import uuid
from pathlib import Path


# fora do git: tem numeros de telefone
ARQUIVO = Path(__file__).parent / "dados" / "alertas.json"
VERIFICAR_A_CADA_SEGUNDOS = 30
# limites para um numero nao encher o sistema de alertas
MAX_POR_NUMERO = 5
VALIDADE_HORAS = 24

# nome -> (texto para a mensagem, comparacao)
OPERADORES = {
    "maior": ("acima de", lambda valor, limite: valor > limite),
    "menor": ("abaixo de", lambda valor, limite: valor < limite),
}


def _carregar():
    if not ARQUIVO.exists():
        return []
    try:
        return json.loads(ARQUIVO.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # arquivo corrompido nao pode derrubar o agente; comeca vazio
        return []


def _salvar(alertas):
    ARQUIVO.parent.mkdir(exist_ok=True)
    # grava num temporario e troca: um crash no meio nao deixa o arquivo pela metade
    temporario = ARQUIVO.with_suffix(".tmp")
    temporario.write_text(json.dumps(alertas, ensure_ascii=False, indent=2), encoding="utf-8")
    temporario.replace(ARQUIVO)


def descrever(alerta):
    """Ex.: "umidade abaixo de 40"."""
    return f"{alerta['sensor']} {OPERADORES[alerta['operador']][0]} {alerta['limite']:g}"


def criar(numero, sensor, operador, limite):
    """Grava um alerta novo. Os argumentos ja chegam validados por tools.criar_alerta."""
    alertas = _carregar()
    do_numero = [a for a in alertas if a["numero"] == numero]
    if len(do_numero) >= MAX_POR_NUMERO:
        return {"erro": f"limite de {MAX_POR_NUMERO} alertas ativos por numero atingido"}

    agora = time.time()
    alerta = {
        "id": uuid.uuid4().hex[:8],
        "numero": numero,
        "sensor": sensor,
        "operador": operador,
        "limite": limite,
        "criado_em": agora,
        "expira_em": agora + VALIDADE_HORAS * 3600,
    }
    alertas.append(alerta)
    _salvar(alertas)
    return alerta


def listar(numero):
    return [a for a in _carregar() if a["numero"] == numero]


def verificar(ler, log=print):
    """Confere todos os alertas. Devolve [(numero, texto)] dos que dispararam.

    `ler(sensor)` deve devolver o resultado da tool ler_sensor. Alertas
    disparados ou vencidos saem do arquivo; sensor indisponivel so adia a conferencia.
    """
    alertas = _carregar()
    if not alertas:
        return []

    agora = time.time()
    # le cada sensor uma vez so, mesmo que varios alertas usem o mesmo
    leituras = {}
    disparados = []
    restantes = []
    for alerta in alertas:
        if agora > alerta["expira_em"]:
            log(f"[alerta] expirou sem disparar: {descrever(alerta)} ({alerta['numero']})")
            continue

        sensor = alerta["sensor"]
        if sensor not in leituras:
            leituras[sensor] = ler(sensor)
        leitura = leituras[sensor]
        if "erro" in leitura:
            restantes.append(alerta)
            continue

        _, comparar = OPERADORES[alerta["operador"]]
        if comparar(leitura["valor"], alerta["limite"]):
            texto = (
                f"Alerta que voce pediu: {sensor} esta em {leitura['valor']} "
                f"{leitura['unidade']} ({descrever(alerta)})."
            )
            log(f"[alerta] disparou: {descrever(alerta)} -> {alerta['numero']}")
            disparados.append((alerta["numero"], texto))
        else:
            restantes.append(alerta)

    if len(restantes) != len(alertas):
        _salvar(restantes)
    return disparados
