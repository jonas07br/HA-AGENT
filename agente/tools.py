"""Registro das ferramentas do agente.

As funcoes devolvem dicts curtos, com unidade, para o modelo nao se perder.
"""

import time
import unicodedata
from datetime import datetime, timezone

import alertas
import atuadores
import ha
from atuadores import ErroMQTT
from ha import ErroHA


SENSORES = {
    "temperatura": "sensor.temperatura",
    "umidade": "sensor.umidade",
    "pressao": "sensor.iphone_de_jonas_pressure",
}
# sensores que vem do celular: so atualizam quando o app envia, entao a leitura pode
# ter minutos ou horas. O resultado de ler_sensor avisa isso ao modelo
SENSORES_DO_CELULAR = ("pressao",)
# 1 hPa = 0,750062 mmHg
HPA_PARA_MMHG = 0.750062
# pessoas rastreadas pela presenca do celular (entidades person do HA)
PESSOAS = {
    "jonas": "person.jonas",
}
DISPOSITIVOS = {
    "ventilador": "switch.ventilador",
    "lampada": "switch.lampada",
    "bomba": "switch.bomba",
}
MODOS = ("normal", "dormir", "ausente", "estufa")
ENTIDADE_MODO = "input_select.modo_casa"

# como as pessoas chamam cada sensor e dispositivo. Vai para o prompt (o modelo sabe
# que "luz" e a lampada) e para a validacao (se o modelo mandar "luz", o codigo
# traduz para "lampada" em vez de dar erro). Escreva sem acento: a comparacao ignora acentos
APELIDOS = {
    "temperatura": ["temperatura"],
    "umidade": ["umidade"],
    "pressao": ["pressao", "pressao atmosferica", "barometro"],
    "ventilador": ["ventilador"],
    "lampada": ["lampada", "luz"],
    "bomba": ["bomba", "bomba d'agua", "irrigacao"],
}

# o que cada modo faz (regras em homeassistant/packages/modos.yaml). Vai no resultado
# de definir_modo, e nao na descricao da tool, para o modelo nao confundir
# "o modo dormir apaga a lampada" com uma forma de controlar a lampada
REGRAS_MODOS = {
    "normal": "nada automatico",
    "dormir": "apaga a lampada; ventilador liga acima de 26 C e desliga abaixo de 24 C",
    "ausente": "desliga todos os dispositivos",
    "estufa": "bomba mantem a umidade entre 50 e 65 %; ventilador liga acima de 28 C",
}

# argumentos que levam nome de sensor ou dispositivo e passam pela traducao de apelidos
CAMPOS_COM_APELIDO = ("sensor", "dispositivo")

# estados que o HA usa quando nao ha leitura valida
ESTADOS_INVALIDOS = ("unavailable", "unknown")
# variacao minima entre o inicio e o fim do periodo para dizer que "subiu" ou "caiu"
LIMIAR_TENDENCIA = {"temperatura": 0.3, "umidade": 1.0, "pressao": 1.0}
HORAS_MAXIMAS = 24
# quanto esperar o simulador confirmar o novo estado depois do comando
ESPERA_CONFIRMACAO = 3.0


def _sem_acento(texto):
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower().strip()


# apelido (sem acento) -> nome oficial, montado uma vez a partir de APELIDOS
_TRADUCAO = {
    _sem_acento(apelido): oficial
    for oficial, apelidos in APELIDOS.items()
    for apelido in apelidos
}


def normalizar_argumentos(argumentos):
    #Troca apelidos pelo nome oficial: {"dispositivo": "Luz"} -> {"dispositivo": "lampada"}.
    normalizados = dict(argumentos)
    for campo in CAMPOS_COM_APELIDO:
        valor = normalizados.get(campo)
        if isinstance(valor, str):
            normalizados[campo] = _TRADUCAO.get(_sem_acento(valor), valor)
    return normalizados


def descrever_para_prompt():
    """Lista de sensores e dispositivos para o prompt de sistema, gerada dos dicionarios."""

    def item(nome):
        outros = [a for a in APELIDOS.get(nome, []) if a != nome]
        return f"{nome} (o usuario pode dizer: {', '.join(outros)})" if outros else nome

    return (
        "Sensores que existem: " + "; ".join(item(n) for n in SENSORES) + ".\n"
        "Dispositivos que existem: " + "; ".join(item(n) for n in DISPOSITIVOS) + ".\n"
        "Nos parametros sensor e dispositivo, use exatamente o nome antes dos parenteses.\n"
    )


def _numero(texto):
    # converte o estado do HA (sempre texto) em numero; None se nao for numerico
    try:
        return float(texto)
    except (TypeError, ValueError):
        return None


def ler_sensor(sensor):
    if sensor not in SENSORES:
        return {"erro": f"sensor desconhecido: {sensor}. Opcoes: {list(SENSORES)}"}

    estado = ha.estado(SENSORES[sensor])
    valor = _numero(estado["state"])
    if estado["state"] in ESTADOS_INVALIDOS or valor is None:
        return {"erro": f"sensor de {sensor} indisponivel (offline ou sem leitura recente)"}

    resultado = {
        "sensor": sensor,
        "valor": round(valor, 1),
        "unidade": estado["attributes"].get("unit_of_measurement", ""),
        "atualizado_ha_segundos": ha.idade_segundos(estado),
    }
    if sensor in SENSORES_DO_CELULAR:
        resultado["origem"] = "celular do morador; se a leitura for antiga, avise o usuario"
    # valor ja convertido: pedido "em mmHg", o modelo repetiu o hPa em vez de fazer a conta
    if sensor == "pressao" and resultado["unidade"] == "hPa":
        resultado["em_mmhg"] = round(valor * HPA_PARA_MMHG, 1)
    return resultado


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


# estados do person no HA; outro texto e o nome de uma zona cadastrada (ex.: Trabalho)
LOCAIS_PESSOA = {"home": "em casa", "not_home": "fora de casa"}


def _duracao(minutos):
    """Minutos em texto legivel: 12 -> "12 min", 125 -> "2 h 5 min", 1700 -> "1 dia e 4 h"."""
    if minutos < 60:
        return f"{minutos} min"
    horas, resto = divmod(minutos, 60)
    if horas < 24:
        return f"{horas} h {resto} min" if resto else f"{horas} h"
    dias, horas = divmod(horas, 24)
    texto_dias = "1 dia" if dias == 1 else f"{dias} dias"
    return f"{texto_dias} e {horas} h" if horas else texto_dias


def ver_presenca():
    """Quem esta em casa, pela localizacao do celular de cada pessoa."""
    pessoas = {}
    for nome, entidade in PESSOAS.items():
        estado = ha.estado(entidade)
        local = estado["state"]
        if local in ESTADOS_INVALIDOS:
            pessoas[nome] = {"local": "desconhecido (celular sem localizacao recente)"}
            continue
        # last_changed: desde quando esta nesse local (last_updated muda a cada GPS)
        desde = datetime.fromisoformat(estado["last_changed"])
        minutos = int((datetime.now(timezone.utc) - desde).total_seconds() // 60)
        pessoas[nome] = {
            "em_casa": local == "home",
            "local": LOCAIS_PESSOA.get(local, local),
            # texto pronto: com "ha_minutos: 1700" o modelo respondeu "ha 28 minutos"
            "nesse_local_ha": _duracao(minutos),
        }
    if any(p.get("em_casa") for p in pessoas.values()):
        alguem = True
    elif all("em_casa" in p for p in pessoas.values()):
        alguem = False
    else:
        # ninguem confirmado em casa, mas ha localizacao desconhecida: nao da para afirmar
        alguem = None
    return {"pessoas": pessoas, "alguem_em_casa": alguem}


# artigo e genero de cada dispositivo, para a frase pronta do resultado
ARTIGOS = {"ventilador": "o", "lampada": "a", "bomba": "a"}


def _frase_acao(dispositivo, estado, ja_estava):
    """Ex.: "A lampada foi ligada agora." ou "O ventilador ja estava desligado; ..."."""
    artigo = ARTIGOS.get(dispositivo, "o")
    # "ligado" -> "ligada" quando o dispositivo e feminino
    estado = estado[:-1] + artigo if artigo == "a" else estado
    sujeito = f"{artigo.upper()} {dispositivo}"
    if ja_estava:
        return f"{sujeito} ja estava {estado}; nenhum comando foi enviado."
    return f"{sujeito} foi {estado} agora."


def controlar_dispositivo(dispositivo, acao):
    if dispositivo not in DISPOSITIVOS:
        return {"erro": f"dispositivo desconhecido: {dispositivo}. Opcoes: {list(DISPOSITIVOS)}"}
    if acao not in ("ligar", "desligar"):
        return {"erro": "acao deve ser 'ligar' ou 'desligar'"}

    esperado = "on" if acao == "ligar" else "off"
    texto_estado = "ligado" if esperado == "on" else "desligado"

    # se ja esta no estado pedido, nao manda comando. Sem isso, a primeira leitura
    # abaixo ja daria o estado esperado e o resultado diria "confirmado" como se a
    # tool tivesse acabado de ligar, levando o modelo a responder "liguei"
    if ha.estado(DISPOSITIVOS[dispositivo])["state"] == esperado:
        return {
            "dispositivo": dispositivo,
            "estado": texto_estado,
            "ja_estava": True,
            # frase pronta: com so a flag no prompt, o modelo dizia "ja estava" tambem
            # quando tinha acabado de ligar (aconteceu com o qwen2.5 e o qwen3.5)
            "mensagem": _frase_acao(dispositivo, texto_estado, ja_estava=True),
        }

    atuadores.publicar_comando(dispositivo, acao)

    # o broker aceitar a mensagem nao prova que o dispositivo obedeceu;
    # quem confirma e o simulador, publicando o novo estado que chega ao HA
    limite = time.time() + ESPERA_CONFIRMACAO
    while time.time() < limite:
        if ha.estado(DISPOSITIVOS[dispositivo])["state"] == esperado:
            return {
                "dispositivo": dispositivo,
                "estado": texto_estado,
                "confirmado": True,
                "mensagem": _frase_acao(dispositivo, texto_estado, ja_estava=False),
            }
        time.sleep(0.5)

    return {
        "dispositivo": dispositivo,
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
    return {"modo_da_casa": modo, "regras_do_modo": REGRAS_MODOS[modo]}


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
    # se o dispositivo ja estava no estado pedido, nenhum comando foi enviado
    resultado["executado"] = "erro" not in resultado and not resultado.get("ja_estava")
    return resultado


# faixa aceita para o limite de um alerta, para barrar valores sem sentido
FAIXA_ALERTA = {"temperatura": (-20, 60), "umidade": (0, 100), "pressao": (870, 1085)}


def criar_alerta(sensor, operador, limite, numero):
    # "numero" nao vem do modelo: o portao injeta o numero de quem pediu
    if sensor not in SENSORES:
        return {"erro": f"sensor desconhecido: {sensor}. Opcoes: {list(SENSORES)}"}
    if operador not in OPERADORES:
        return {"erro": f"operador deve ser um de {list(OPERADORES)}"}
    limite = float(limite)
    minimo, maximo = FAIXA_ALERTA[sensor]
    if not minimo <= limite <= maximo:
        return {"erro": f"limite de {sensor} deve ficar entre {minimo} e {maximo}"}

    # evita criar alerta redundante
    leitura = ler_sensor(sensor)
    if "erro" not in leitura:
        simbolo, comparar = OPERADORES[operador]
        if comparar(leitura["valor"], limite):
            return {
                "criado": False,
                "motivo": "a condicao ja e verdadeira agora",
                "valor_atual": leitura["valor"],
                "unidade": leitura["unidade"],
                "condicao": f"{leitura['valor']} {simbolo} {limite:g}",
            }

    alerta = alertas.criar(numero, sensor, operador, limite)
    if "erro" in alerta:
        return alerta
    return {
        "criado": True,
        "alerta": alertas.descrever(alerta),
        "valido_por_horas": alertas.VALIDADE_HORAS,
        "aviso": "o usuario recebe uma mensagem uma unica vez, quando a condicao acontecer",
    }


# regras de confirmacao: recebem os argumentos e dizem se a acao precisa de "SIM".
# Quem aplica a regra e o portao (portao.py), antes de executar.
# dispositivos cujo acionamento exige confirmacao (ex.: a bomba gasta agua)
DISPOSITIVOS_SENSIVEIS = ("bomba",)
# modos que mudam muito as regras da casa
MODOS_SENSIVEIS = ("ausente",)


def _nunca(argumentos):
    return False


def _confirmar_dispositivo(argumentos):
    return argumentos.get("dispositivo") in DISPOSITIVOS_SENSIVEIS and argumentos.get("acao") == "ligar"


def _confirmar_condicional(argumentos):
    return argumentos.get("dispositivo") in DISPOSITIVOS_SENSIVEIS and argumentos.get("acao") == "ligar"


def _confirmar_modo(argumentos):
    return argumentos.get("modo") in MODOS_SENSIVEIS


def precisa_confirmacao(nome, argumentos):
    """True se a tool, com esses argumentos, so pode rodar depois de um SIM."""
    if nome not in REGISTRO:
        return False
    # com apelidos traduzidos: "bomba d'agua" tem de pedir SIM como "bomba"
    return REGISTRO[nome]["confirmacao"](normalizar_argumentos(argumentos))


# registro unico: nome -> descricao para o modelo, funcao e regra de confirmacao.
REGISTRO = {
    "ler_sensor": {
        "funcao": ler_sensor,
        "confirmacao": _nunca,
        "descricao": "Le o valor ATUAL de um sensor: temperatura, umidade ou pressao atmosferica.",
        "parametros": {
            "sensor": {"type": "string", "enum": list(SENSORES), "description": "Qual sensor ler."},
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
    "ver_presenca": {
        "funcao": ver_presenca,
        "confirmacao": _nunca,
        "descricao": (
            "Diz quem esta em casa e quem saiu, pela localizacao do celular. "
            "Use para 'tem alguem em casa?' ou 'o Jonas ja chegou?'."
        ),
        "parametros": {},
    },
    "controlar_dispositivo": {
        "funcao": controlar_dispositivo,
        "confirmacao": _confirmar_dispositivo,
        "descricao": "Liga ou desliga um dispositivo da casa.",
        "parametros": {
            "dispositivo": {"type": "string", "enum": list(DISPOSITIVOS), "description": "Qual dispositivo."},
            "acao": {"type": "string", "enum": ["ligar", "desligar"], "description": "O que fazer."},
        },
    },
    "definir_modo": {
        "funcao": definir_modo,
        "confirmacao": _confirmar_modo,
        "descricao": (
            "Muda o modo da casa: normal (rotina comum), dormir (noite), ausente "
            "(ninguem em casa) ou estufa (cuidado com plantas). Use quando o usuario "
            "pedir o modo OU contar o que vai fazer: 'vou dormir' -> dormir; 'acordei' ou "
            "'cheguei' -> normal; 'vou sair' -> ausente. O resultado traz as regras "
            "automaticas do modo; conte-as ao usuario. So para MUDAR o modo; para "
            "saber o modo atual, use listar_dispositivos."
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
    "criar_alerta": {
        "funcao": criar_alerta,
        "confirmacao": _nunca,
        "recebe_numero": True,
        "descricao": (
            "Registra um aviso para o FUTURO: o usuario recebe uma mensagem quando um sensor "
            "passar de um limite. Use para 'me avisa quando...'. Nao liga nem desliga nada."
        ),
        "parametros": {
            "sensor": {"type": "string", "enum": list(SENSORES), "description": "Sensor a vigiar."},
            "operador": {
                "type": "string",
                "enum": list(OPERADORES),
                "description": "maior: 'passar de', 'acima de'; menor: 'abaixo de', 'cair de'.",
            },
            "limite": {"type": "number", "description": "Valor de comparacao (ex.: 40)."},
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


def executar(nome, argumentos, numero=None):
    """Executa uma tool do registro. Nunca levanta excecao: erros viram {"erro": ...}.

    `numero` e o de quem pediu; so chega as tools marcadas com "recebe_numero".
    """
    # allowlist: so roda o que esta no registro
    if nome not in REGISTRO:
        return {"erro": f"ferramenta nao permitida: {nome}"}
    argumentos = normalizar_argumentos(argumentos)
    if REGISTRO[nome].get("recebe_numero"):
        if numero is None:
            return {"erro": f"{nome} precisa do numero de quem pediu"}
        # sobrescreve um "numero" que o modelo tenha inventado nos argumentos
        argumentos = {**argumentos, "numero": numero}
    try:
        return REGISTRO[nome]["funcao"](**argumentos)
    except (TypeError, ValueError) as erro:
        # argumentos com nome, quantidade ou tipo errado
        return {"erro": f"argumentos invalidos para {nome}: {erro}"}
    except ErroHA as erro:
        return {"erro": f"Home Assistant: {erro}"}
    except ErroMQTT as erro:
        return {"erro": f"MQTT: {erro}"}
