"""Leitura da configuracao do agente a partir do agente/.env."""

import os
from pathlib import Path

from dotenv import load_dotenv


# o .env fica na mesma pasta deste arquivo
load_dotenv(Path(__file__).parent / ".env")


def env(nome):
    # le uma variavel obrigatoria do ambiente, com erro claro se faltar
    try:
        return os.environ[nome]
    except KeyError:
        raise SystemExit(f"Variavel {nome} ausente. Defina no arquivo agente/.env")
