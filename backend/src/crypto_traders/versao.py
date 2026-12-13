"""Versao no ar e notas da versao (status page, contrato comum dos produtos).

O contrato e o mesmo da Pampufa, do Nagare e do ArchSmith: `GET /versao` devolve
`{"servico", "versao", "commit", "data_build", "no_ar_desde", "ambiente"}`. Aqui a
rota fica em `/api/versao`, pela convencao de prefixo do app.

De onde vem cada campo, sem nada escrito a mao:

- `versao`, `commit`, `data_build`: build-args da imagem (`APP_VERSAO`,
  `APP_COMMIT`, `APP_DATA_BUILD`), preenchidos pelo workflow `imagem.yml` a
  partir da tag e do `docker/metadata-action`;
- `no_ar_desde`: `APP_NO_AR_DESDE`, gravado pelo `implantar.sh` quando a versao
  muda (e mantido quando nao muda);
- `ambiente`: `APP_AMBIENTE`, ou o `ENVIRONMENT` da telemetria.

Sem as variaveis (desenvolvimento, `uv run`), `versao` e `"local"` e o resto e
`null`. A versao do CODIGO (`__version__`, do `pyproject.toml`) e outra coisa: e
o que a tela mostra ao lado de "local" e o que escolhe a nota da versao.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .config import PROJECT_ROOT, Settings

#: O nome do servico, o mesmo da telemetria (`service.name`) e da imagem.
SERVICO = "crypto"

#: Onde ficam as notas da versao: na raiz do repositorio e em `/app` na imagem.
CHANGELOG = PROJECT_ROOT / "CHANGELOG.md"

#: A secao do que ja esta na `main` e ainda nao virou tag.
NAO_PUBLICADO = "Não publicado"


def versao_no_ar(settings: Settings) -> dict[str, Any]:
    """O corpo de `GET /api/versao`, no contrato comum."""
    versao = settings.app_versao.strip()
    # A tag e `vX.Y.Z`; o contrato traz o numero (o workflow ja tira o `v`, e isto
    # cobre uma imagem montada a mao com a tag inteira).
    if re.fullmatch(r"v\d+(\.\d+)*.*", versao):
        versao = versao[1:]
    return {
        "servico": SERVICO,
        "versao": versao or "local",
        "commit": settings.app_commit.strip() or None,
        "data_build": settings.app_data_build.strip() or None,
        "no_ar_desde": settings.app_no_ar_desde.strip() or None,
        "ambiente": settings.app_ambiente.strip() or settings.environment,
    }


def versao_do_codigo() -> str:
    return __version__


@dataclass
class NotaDaVersao:
    versao: str
    data: str | None
    itens: list[str] = field(default_factory=list)


#: `## [0.5.1] — 2026-12-07` ou `## [Não publicado]` (formato Keep a Changelog).
_CABECALHO = re.compile(
    r"^##\s+\[(?P<versao>[^\]]+)\](?:\s*[—–-]\s*(?P<data>\d{4}-\d{2}-\d{2}))?\s*$"
)


def ler_notas(texto: str, limite: int = 6) -> list[NotaDaVersao]:
    """As secoes `## [versao] — AAAA-MM-DD` do CHANGELOG, da mais nova para a mais velha.

    Cada item e um `- ` do topo da secao; linhas recuadas logo abaixo continuam o
    item. Subtitulos (`###`) e texto solto ficam de fora: a tela mostra a lista.
    """
    notas: list[NotaDaVersao] = []
    atual: NotaDaVersao | None = None
    for linha in texto.splitlines():
        cabecalho = _CABECALHO.match(linha)
        if cabecalho:
            if len(notas) >= limite:
                break
            atual = NotaDaVersao(cabecalho["versao"], cabecalho["data"])
            notas.append(atual)
            continue
        if atual is None:
            continue
        if linha.startswith("- "):
            atual.itens.append(linha[2:].strip())
        elif linha.startswith("  ") and linha.strip() and atual.itens:
            atual.itens[-1] = f"{atual.itens[-1]} {linha.strip()}"
    return notas


def notas_da_versao(caminho: Path = CHANGELOG, limite: int = 6) -> list[NotaDaVersao]:
    """As ultimas secoes do CHANGELOG; vazio se o arquivo nao esta na instalacao."""
    try:
        texto = caminho.read_text(encoding="utf-8")
    except OSError:
        return []
    return ler_notas(texto, limite)
