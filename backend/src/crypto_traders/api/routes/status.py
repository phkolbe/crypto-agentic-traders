"""Status page (CRYP-119): versao no ar, saude, dependencias, incidentes e manutencao.

Aberta a quem entra no app: o Crypto nao tem papeis, e em producao a porta do
Tailscale so deixa passar o dono (`PortaoTailscale`). Nada aqui pede credencial
nem devolve segredo.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ... import status as st
from ...config import Settings
from ...db.repositories import (
    AuditLogRepository,
    EventosDeStatusRepository,
    ManutencaoRepository,
)
from ...db.session import session_scope
from ...logging_setup import get_logger
from ...versao import notas_da_versao, versao_do_codigo, versao_no_ar
from ..deps import db_session, settings_dep
from ..schemas import (
    DisponibilidadeOut,
    HealthOut,
    ManutencaoIn,
    ManutencaoOut,
    NotaDaVersaoOut,
    StatusOut,
    VersaoOut,
)

log = get_logger(__name__)

router = APIRouter()


@router.get("/versao", response_model=VersaoOut)
async def versao(settings: Settings = Depends(settings_dep)) -> VersaoOut:
    """Contrato comum: servico, versao, commit, data do build, no ar desde e ambiente."""
    return VersaoOut(**versao_no_ar(settings))


def _guardado(request: Request, nome: str, validade: float) -> st.Guardado:
    guardado = getattr(request.app.state, nome, None)
    if guardado is None:
        guardado = st.Guardado(validade)
        setattr(request.app.state, nome, guardado)
    return guardado


def _manutencao(linha: Any, agora: datetime) -> ManutencaoOut:
    inicio = st._instante(linha.inicio) or linha.inicio
    fim = st._instante(linha.fim) or linha.fim
    return ManutencaoOut(
        id=linha.id,
        inicio=inicio,
        fim=fim,
        descricao=linha.descricao,
        em_andamento=inicio <= agora < fim,
    )


@router.get("/status", response_model=StatusOut)
async def status(request: Request, settings: Settings = Depends(settings_dep)) -> StatusOut:
    """Tudo o que a tela Status mostra, numa leitura so.

    As dependencias externas sao checadas no maximo a cada `status.VALIDADE_S`
    segundos (a tela atualiza sozinha; varias abas nao viram rajada na Binance).
    """
    agora = datetime.now(UTC)
    orchestrator = getattr(request.app.state, "orchestrator", None)

    checagens: list[st.Checagem] = await _guardado(
        request, "status_dependencias", st.VALIDADE_S
    ).obter(lambda: st.checar_dependencias(settings, orchestrator))

    saude: dict[str, Any] | None = None
    problemas: list[str] = []
    if orchestrator is not None:
        saude = await orchestrator.health()
        problemas = list(orchestrator.vitalidade())

    banco_fora = any(c.nome == "banco" and c.estado == st.FORA for c in checagens)
    linhas: list[Any] = []
    manutencoes: list[Any] = []
    ultimo_silencio = ultimo_breaker = None
    if not banco_fora:
        try:
            async with session_scope(settings) as session:
                eventos = EventosDeStatusRepository(session)
                linhas = await eventos.desde(st.ACOES_DO_HISTORICO, agora - st.JANELA_HISTORICO)
                ultimo_silencio = await eventos.ultima(st.ACOES_DE_SILENCIO)
                ultimo_breaker = await eventos.ultima(st.ACOES_DE_BREAKER)
                manutencoes = await ManutencaoRepository(session).vigentes(agora)
        except Exception as exc:
            # A tela de status nao pode cair junto com o que ela mostra.
            log.warning("status.leitura_do_banco_falhou", error=str(exc))

    incidentes = st.incidentes_abertos(
        saude,
        problemas,
        checagens,
        ultimo_silencio=ultimo_silencio,
        ultimo_breaker=ultimo_breaker,
        agora=agora,
    )
    estado, resumo = st.estado_geral(saude, problemas, checagens, incidentes)

    return StatusOut(
        gerado_em=agora,
        estado=estado,
        resumo=resumo,
        modo=saude["mode"] if saude else None,
        exchange=settings.exchange,
        versao=VersaoOut(**versao_no_ar(settings)),
        versao_codigo=versao_do_codigo(),
        processo_no_ar_desde=st._instante(saude.get("started_at")) if saude else None,
        servicos=st.servicos(saude, problemas) if saude else [],
        dependencias=[st.como_dict(c) for c in checagens],
        incidentes=[st.como_dict(i) for i in incidentes],
        historico=[st.como_dict(e) for e in st.historico(linhas)],
        manutencoes=[_manutencao(m, agora) for m in manutencoes],
        notas=[NotaDaVersaoOut(**st.como_dict(n)) for n in notas_da_versao()],
        disponibilidade_configurada=bool(settings.prometheus_url.strip()),
        saude=HealthOut.model_validate(saude) if saude else None,
    )


@router.get("/status/disponibilidade", response_model=DisponibilidadeOut)
async def disponibilidade(
    request: Request, settings: Settings = Depends(settings_dep)
) -> DisponibilidadeOut:
    """Os ultimos 90 dias, dia a dia, do Prometheus (`PROMETHEUS_URL`).

    Sem o endereco, `configurada=false` e a tela tira a secao.
    """
    resultado: st.Disponibilidade = await _guardado(
        request, "status_disponibilidade", st.VALIDADE_DISPONIBILIDADE_S
    ).obter(lambda: st.disponibilidade(settings))
    return DisponibilidadeOut(**st.como_dict(resultado))


@router.post("/status/manutencoes", response_model=ManutencaoOut, status_code=201)
async def agendar_manutencao(
    payload: ManutencaoIn, session: AsyncSession = Depends(db_session)
) -> ManutencaoOut:
    """Anuncia uma manutencao na tela Status. Fica no `audit_log` quem agendou."""
    if not payload.confirm:
        raise HTTPException(
            status_code=400,
            detail="a manutencao aparece para quem abre a tela Status; envie confirm=true",
        )
    agora = datetime.now(UTC)
    if payload.fim <= payload.inicio:
        raise HTTPException(status_code=422, detail="o fim tem de ser depois do inicio")
    if payload.fim <= agora:
        raise HTTPException(status_code=422, detail="essa janela ja terminou")
    linha = await ManutencaoRepository(session).agendar(
        inicio=payload.inicio, fim=payload.fim, descricao=payload.descricao
    )
    janela = {"inicio": payload.inicio.isoformat(), "fim": payload.fim.isoformat()}
    await AuditLogRepository(session).append(
        action="manutencao_agendada",
        actor="user",
        target=f"manutencao:{linha.id}",
        after={**janela, "descricao": payload.descricao},
        detail=payload.descricao,
    )
    return _manutencao(linha, agora)


@router.delete("/status/manutencoes/{manutencao_id}", status_code=204)
async def cancelar_manutencao(
    manutencao_id: int,
    confirm: bool = Query(default=False),
    session: AsyncSession = Depends(db_session),
) -> Response:
    """Cancela (nao apaga): a linha fica, com `cancelada_em`, e o rastro no `audit_log`."""
    if not confirm:
        raise HTTPException(
            status_code=400, detail="cancelar tira o aviso da tela Status; envie confirm=true"
        )
    linha = await ManutencaoRepository(session).cancelar(manutencao_id, datetime.now(UTC))
    if linha is None:
        raise HTTPException(
            status_code=404, detail="manutencao inexistente, ja encerrada ou ja cancelada"
        )
    await AuditLogRepository(session).append(
        action="manutencao_cancelada",
        actor="user",
        target=f"manutencao:{manutencao_id}",
        before={"descricao": linha.descricao},
        detail=linha.descricao,
    )
    return Response(status_code=204)
