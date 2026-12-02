"""Registro das ferramentas do agente.

Cada tool fica num lugar so: a descricao que o modelo ve (JSON Schema), a funcao
Python que executa e quando a acao exige confirmacao do usuario. Todas as funcoes
validam os argumentos de novo, porque o schema so orienta o modelo, nao garante nada.

As funcoes devolvem dicts curtos, com unidade, para o modelo nao se perder.
"""

import time

import atuadores
import ha
from atuadores import ErroMQTT
from ha import ErroHA


SENSORES = {
    "temperatura": "sensor.temperatura",
    "umidade": "sensor.umidade",
}
DISPOSITIVOS = {
    "ventilador": "switch.ventilador",
    "lampada": "switch.lampada",
    "bomba": "switch.bomba",
}
MODOS = ("normal", "dormir", "ausente", "estufa")
ENTIDADE_MODO = "input_select.modo_casa"

# estados que o HA usa quando nao ha leitura valida
ESTADOS_INVALIDOS = ("unavailable", "unknown")
# variacao minima entre o inicio e o fim do periodo para dizer que "subiu" ou "caiu"
LIMIAR_TENDENCIA = {"temperatura": 0.3, "umidade": 1.0}
HORAS_MAXIMAS = 24
# quanto esperar o simulador confirmar o novo estado depois do comando
ESPERA_CONFIRMACAO = 3.0


def _numero(texto):
    # converte o estado do HA (sempre texto) em numero; None se nao for numerico
    try:
        return float(texto)
    except (TypeError, ValueError):
        return None


def ler_sensor(nome):
    if nome not in SENSORES:
        return {"erro": f"sensor desconhecido: {nome}. Opcoes: {list(SENSORES)}"}

    estado = ha.estado(SENSORES[nome])
    valor = _numero(estado["state"])
    if estado["state"] in ESTADOS_INVALIDOS or valor is None:
        return {"erro": f"sensor de {nome} indisponivel (offline ou sem leitura recente)"}

    return {
        "sensor": nome,
        "valor": round(valor, 1),
        "unidade": estado["attributes"].get("unit_of_measurement", ""),
        "atualizado_ha_segundos": ha.idade_segundos(estado),
    }


def consultar_historico(sensor, horas):
    if sensor not in SENSORES:
        return {"erro": f"sensor desconhecido: {sensor}. Opcoes: {list(SENSORES)}"}
    # o modelo as vezes manda "3" como texto; int(float()) aceita os dois
    horas = int(float(horas))
    if not 1 <= horas <= HORAS_MAXIMAS:
        return {"erro": f"horas deve ficar entre 1 e {HORAS_MAXIMAS}"}

    estados = ha.historico(SENSORES[sensor], horas)
    # descarta os periodos em que o sensor esteve offline
    valores = [v for v in (_numero(e) for e in estados) if v is not None]
    if len(valores) < 3:
        return {"erro": f"poucos dados de {sensor} nas ultimas {horas} h"}

    # tendencia: compara a media do primeiro terco com a do ultimo terco,
    # o que e mais robusto ao ruido do que comparar so dois pontos
    terco = len(valores) // 3
    inicio = sum(valores[:terco]) / terco
    fim = sum(valores[-terco:]) / terco
    variacao = fim - inicio
    if variacao > LIMIAR_TENDENCIA[sensor]:
        tendencia = "subindo"
    elif variacao < -LIMIAR_TENDENCIA[sensor]:
        tendencia = "caindo"
    else:
        tendencia = "estavel"

    return {
        "sensor": sensor,
        "horas": horas,
        "media": round(sum(valores) / len(valores), 1),
        "minimo": round(min(valores), 1),
        "maximo": round(max(valores), 1),
        "tendencia": tendencia,
        "variacao": round(variacao, 1),
        "amostras": len(valores),
    }


def listar_dispositivos():
    dispositivos = {}
    for nome, entidade in DISPOSITIVOS.items():
        estado = ha.estado(entidade)["state"]
        traducao = {"on": "ligado", "off": "desligado"}
        dispositivos[nome] = traducao.get(estado, "indisponivel")
    modo = ha.estado(ENTIDADE_MODO)["state"]
    return {"dispositivos": dispositivos, "modo_da_casa": modo}


def controlar_dispositivo(nome, acao):
    if nome not in DISPOSITIVOS:
        return {"erro": f"dispositivo desconhecido: {nome}. Opcoes: {list(DISPOSITIVOS)}"}
    if acao not in ("ligar", "desligar"):
        return {"erro": "acao deve ser 'ligar' ou 'desligar'"}

    atuadores.publicar_comando(nome, acao)

    # o broker aceitar a mensagem nao prova que o dispositivo obedeceu;
    # quem confirma e o simulador, publicando o novo estado que chega ao HA
    esperado = "on" if acao == "ligar" else "off"
    limite = time.time() + ESPERA_CONFIRMACAO
    while time.time() < limite:
        if ha.estado(DISPOSITIVOS[nome])["state"] == esperado:
            return {"dispositivo": nome, "estado": "ligado" if esperado == "on" else "desligado", "confirmado": True}
        time.sleep(0.5)

    return {
        "dispositivo": nome,
        "confirmado": False,
        "aviso": "comando enviado, mas o dispositivo nao confirmou (pode estar offline)",
    }


def definir_modo(modo):
    if modo not in MODOS:
        return {"erro": f"modo desconhecido: {modo}. Opcoes: {list(MODOS)}"}
    ha.chamar_servico(
        "input_select",
        "select_option",
        {"entity_id": ENTIDADE_MODO, "option": modo},
    )
    return {"modo_da_casa": modo}


# operadores aceitos em acao_condicional: nome -> (simbolo para o texto, comparacao)
OPERADORES = {
    "maior": (">", lambda valor, limite: valor > limite),
    "menor": ("<", lambda valor, limite: valor < limite),
}


def acao_condicional(sensor, operador, limite, dispositivo, acao):
    # o modelo so extrai os parametros da frase; quem le, compara e decide e o codigo.
    # assim o modelo nao precisa lembrar de fazer uma segunda chamada
    if operador not in OPERADORES:
        return {"erro": f"operador deve ser um de {list(OPERADORES)}"}
    # valida tudo antes de ler o sensor, mesmo o que so seria usado se a condicao valer
    if dispositivo not in DISPOSITIVOS:
        return {"erro": f"dispositivo desconhecido: {dispositivo}. Opcoes: {list(DISPOSITIVOS)}"}
    if acao not in ("ligar", "desligar"):
        return {"erro": "acao deve ser 'ligar' ou 'desligar'"}
    limite = float(limite)

    leitura = ler_sensor(sensor)
    if "erro" in leitura:
        return {"erro": leitura["erro"], "executado": False}

    valor = leitura["valor"]
    simbolo, comparar = OPERADORES[operador]
    verdadeira = comparar(valor, limite)
    resultado = {
        "sensor": sensor,
        "valor_lido": valor,
        "unidade": leitura["unidade"],
        "condicao": f"{valor} {simbolo} {limite:g}",
        "condicao_verdadeira": verdadeira,
    }
    if not verdadeira:
        resultado["executado"] = False
        return resultado

    # condicao verdadeira: mesma acao (e mesma validacao) de controlar_dispositivo
    resultado.update(controlar_dispositivo(dispositivo, acao))
    resultado["executado"] = "erro" not in resultado
    return resultado


# regras de confirmacao: recebem os argumentos e dizem se a acao precisa de "SIM".
# Quem aplica a regra e o portao (portao.py), antes de executar.
# dispositivos cujo acionamento exige confirmacao (ex.: a bomba gasta agua)
DISPOSITIVOS_SENSIVEIS = ("bomba",)
# modos que mudam muito as regras da casa
MODOS_SENSIVEIS = ("ausente",)


def _nunca(argumentos):
    return False


def _confirmar_dispositivo(argumentos):
    return argumentos.get("nome") in DISPOSITIVOS_SENSIVEIS and argumentos.get("acao") == "ligar"


def _confirmar_condicional(argumentos):
    return argumentos.get("dispositivo") in DISPOSITIVOS_SENSIVEIS and argumentos.get("acao") == "ligar"


def _confirmar_modo(argumentos):
    return argumentos.get("modo") in MODOS_SENSIVEIS


def precisa_confirmacao(nome, argumentos):
    """True se a tool, com esses argumentos, so pode rodar depois de um SIM."""
    if nome not in REGISTRO:
        return False
    return REGISTRO[nome]["confirmacao"](argumentos)


# registro unico: nome -> descricao para o modelo, funcao e regra de confirmacao.
REGISTRO = {
    "ler_sensor": {
        "funcao": ler_sensor,
        "confirmacao": _nunca,
        "descricao": "Le o valor ATUAL de temperatura ou umidade da casa.",
        "parametros": {
            "nome": {"type": "string", "enum": list(SENSORES), "description": "Qual sensor ler."},
        },
    },
    "consultar_historico": {
        "funcao": consultar_historico,
        "confirmacao": _nunca,
        "descricao": (
            "Resume as ultimas horas de um sensor: media, minimo, maximo e tendencia. "
            "Use para perguntas sobre o passado, como 'como foi a temperatura nas ultimas 3 horas'."
        ),
        "parametros": {
            "sensor": {"type": "string", "enum": list(SENSORES), "description": "Qual sensor."},
            "horas": {"type": "integer", "description": f"Quantas horas para tras (1 a {HORAS_MAXIMAS})."},
        },
    },
    "listar_dispositivos": {
        "funcao": listar_dispositivos,
        "confirmacao": _nunca,
        "descricao": "Mostra os dispositivos da casa, se estao ligados ou desligados, e o modo atual da casa.",
        "parametros": {},
    },
    "controlar_dispositivo": {
        "funcao": controlar_dispositivo,
        "confirmacao": _confirmar_dispositivo,
        "descricao": "Liga ou desliga um dispositivo da casa.",
        "parametros": {
            "nome": {"type": "string", "enum": list(DISPOSITIVOS), "description": "Qual dispositivo."},
            "acao": {"type": "string", "enum": ["ligar", "desligar"], "description": "O que fazer."},
        },
    },
    "definir_modo": {
        "funcao": definir_modo,
        "confirmacao": _confirmar_modo,
        "descricao": (
            "Muda o modo da casa. normal: rotina comum; dormir: noite; "
            "ausente: ninguem em casa; estufa: cuidado com plantas."
        ),
        "parametros": {
            "modo": {"type": "string", "enum": list(MODOS), "description": "Novo modo."},
        },
    },
    "acao_condicional": {
        "funcao": acao_condicional,
        "confirmacao": _confirmar_condicional,
        "descricao": (
            "Liga ou desliga um dispositivo SOMENTE SE um sensor estiver acima ou abaixo de "
            "um limite. Use para pedidos com 'se', como 'liga o ventilador se passar de 28'. "
            "A ferramenta le o sensor, compara e executa sozinha; informe o resultado ao usuario."
        ),
        "parametros": {
            "sensor": {"type": "string", "enum": list(SENSORES), "description": "Sensor da condicao."},
            "operador": {
                "type": "string",
                "enum": list(OPERADORES),
                "description": "maior: 'passar de', 'acima de'; menor: 'abaixo de', 'cair de'.",
            },
            "limite": {"type": "number", "description": "Valor de comparacao (ex.: 28)."},
            "dispositivo": {"type": "string", "enum": list(DISPOSITIVOS), "description": "Qual dispositivo."},
            "acao": {"type": "string", "enum": ["ligar", "desligar"], "description": "O que fazer se a condicao for verdadeira."},
        },
    },
}


def schemas():
    """Lista de tools no formato que o Ollama espera, gerada a partir do registro."""
    lista = []
    for nome, tool in REGISTRO.items():
        lista.append(
            {
                "type": "function",
                "function": {
                    "name": nome,
                    "description": tool["descricao"],
                    "parameters": {
                        "type": "object",
                        "properties": tool["parametros"],
                        "required": list(tool["parametros"]),
                    },
                },
            }
        )
    return lista


def executar(nome, argumentos):
    """Executa uma tool do registro. Nunca levanta excecao: erros viram {"erro": ...}."""
    # allowlist: so roda o que esta no registro
    if nome not in REGISTRO:
        return {"erro": f"ferramenta nao permitida: {nome}"}
    try:
        return REGISTRO[nome]["funcao"](**argumentos)
    except (TypeError, ValueError) as erro:
        # argumentos com nome, quantidade ou tipo errado
        return {"erro": f"argumentos invalidos para {nome}: {erro}"}
    except ErroHA as erro:
        return {"erro": f"Home Assistant: {erro}"}
    except ErroMQTT as erro:
        return {"erro": f"MQTT: {erro}"}
