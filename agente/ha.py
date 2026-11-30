"""Comunicacao com o Home Assistant pela API REST.

So este modulo conhece o token. As tools usam as funcoes daqui e nunca repassam
o token ou a resposta crua do HA para o modelo.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from config import env


HA_URL = env("HA_URL")
HA_TOKEN = env("HA_TOKEN")
TIMEOUT_SEGUNDOS = 10


class ErroHA(Exception):
    """Falha ao falar com o Home Assistant (fora do ar, token invalido, entidade inexistente)."""


def _requisitar(metodo, caminho, corpo=None):
    # monta a requisicao com o token no cabecalho, como a API do HA exige
    dados = json.dumps(corpo).encode() if corpo is not None else None
    pedido = urllib.request.Request(
        f"{HA_URL}{caminho}",
        data=dados,
        method=metodo,
        headers={
            "Authorization": f"Bearer {HA_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(pedido, timeout=TIMEOUT_SEGUNDOS) as resposta:
            return json.load(resposta)
    except urllib.error.HTTPError as erro:
        if erro.code == 401:
            raise ErroHA("token do Home Assistant invalido (HA_TOKEN)") from erro
        if erro.code == 404:
            raise ErroHA(f"nao encontrado no Home Assistant: {caminho}") from erro
        raise ErroHA(f"Home Assistant respondeu {erro.code}") from erro
    except (urllib.error.URLError, TimeoutError) as erro:
        raise ErroHA(f"sem resposta do Home Assistant em {HA_URL}") from erro


def estado(entity_id):
    """Estado atual de uma entidade: dict com state, attributes, last_updated..."""
    return _requisitar("GET", f"/api/states/{entity_id}")


def historico(entity_id, horas):
    """Lista dos estados da entidade nas ultimas `horas`, do mais antigo ao mais novo.

    Cada item e o texto do estado (ex.: "27.4" ou "unavailable"); quem chama
    decide o que fazer com valores nao numericos.
    """
    inicio = datetime.now(timezone.utc) - timedelta(hours=horas)
    # a data vai no caminho da URL; o "+" do fuso precisa ser codificado
    inicio_url = urllib.parse.quote(inicio.isoformat())
    parametros = urllib.parse.urlencode({"filter_entity_id": entity_id})
    # minimal_response e no_attributes deixam a resposta bem menor
    caminho = (
        f"/api/history/period/{inicio_url}"
        f"?{parametros}&minimal_response&no_attributes"
    )
    resposta = _requisitar("GET", caminho)
    # o HA devolve uma lista por entidade; pedimos so uma
    if not resposta:
        return []
    return [item["state"] for item in resposta[0]]


def chamar_servico(dominio, servico, dados):
    """Chama um servico do HA, ex.: input_select.select_option."""
    return _requisitar("POST", f"/api/services/{dominio}/{servico}", dados)


def idade_segundos(estado_ha):
    """Ha quantos segundos a entidade foi atualizada pela ultima vez."""
    atualizado = datetime.fromisoformat(estado_ha["last_updated"])
    return int((datetime.now(timezone.utc) - atualizado).total_seconds())
