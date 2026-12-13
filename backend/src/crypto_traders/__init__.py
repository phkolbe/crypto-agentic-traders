"""Agentes autonomos de negociacao de criptomoedas.

A versao tem UMA fonte: o `version` do `pyproject.toml`. Antes ela estava
repetida aqui e fixa em `api/app.py`, e cada release exigia lembrar dos dois.
Instalado (uv, imagem Docker), vem dos metadados do pacote; rodando de um
checkout sem instalar, e lida do proprio `pyproject.toml`.

Isto e a versao do CODIGO. A versao que esta no ar, com commit e datas, e a da
imagem (`APP_VERSAO`, ver `versao.py` e `GET /api/versao`).
"""

from __future__ import annotations

import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _versao_do_codigo() -> str:
    try:
        return version("crypto-agentic-traders")
    except PackageNotFoundError:
        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        try:
            return str(tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"])
        except (OSError, KeyError, tomllib.TOMLDecodeError):
            return "0.0.0+desconhecida"


__version__ = _versao_do_codigo()
