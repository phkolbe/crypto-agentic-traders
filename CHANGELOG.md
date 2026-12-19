# Notas da versão

O que mudou em cada versão do Sistema Cripto, da mais nova para a mais velha. A tela **Status** mostra as últimas
seções daqui (`backend/src/crypto_traders/versao.py`), então cada item é uma frase para quem usa o sistema.

Formato: uma seção `## [X.Y.Z] — AAAA-MM-DD` por tag e, no topo, `## [Não publicado]` com o que já está na `main`
e ainda não virou tag. Ao publicar, a seção `Não publicado` ganha o número e a data da tag; o teste
`test_o_changelog_tem_a_versao_do_codigo` reprova uma versão do `pyproject.toml` sem seção aqui.

## [0.7.0] — 2026-12-19

- A Coinbase opera junto com a Binance (CRYP-118): cada compra vai para onde estiver mais barata com a taxa da
  conta, o aumento de posição fica na exchange onde ela já está, e venda, stop e alvo saem de onde o ativo está.
  Nesta versão a Coinbase opera só em simulação, com preço, pares e taxa reais dela.
- Capital autorizado e saldo de papel por exchange, nas telas Risco e Configurações; os limites de risco e o
  circuit breaker valem sobre a soma das contas.
- A tela Status mostra a Coinbase: a taxa e de onde veio, os pares que ela lista e se o preço está em dia. Sem a
  chave no `.env`, diz que o sistema segue só com a Binance.
- No Dashboard, cada posição mostra em que exchange está.

## [0.6.1] — 2026-12-13

- O MVRV volta a ficar em dia: a série vem da Coin Metrics, com o ponto de ontem. O bitcoin-data.com entregava o
  de 7 dias atrás desde setembro, e o filtro MVRV não agiria nem ligado (CRYP-120).
- Na tela Status, série MVRV parada vira aviso com a data do último ponto, também com o filtro desligado.

## [0.6.0] — 2026-12-13

- Tela **Status** no menu: estado geral, serviços, dependências externas com latência, modo em destaque, versão e
  datas, incidentes, manutenção programada, disponibilidade de 90 dias (com Prometheus) e estas notas (CRYP-119).
- `GET /api/versao` no contrato comum dos produtos; a imagem leva versão, commit e data do build, e o
  `implantar.sh` grava quando a versão entrou no ar.
- A versão do código tem uma fonte só, o `pyproject.toml`.

## [0.5.1] — 2026-12-07

- O card "pulso do motor" do Dashboard acusa no mesmo instante do alerta de silêncio, com a folga editada em
  Configurações (CRYP-104).

## [0.5.0] — 2026-12-07

- Alerta de silêncio do motor: avisa quando nenhum candle novo chega ou nenhuma estratégia avalia dentro do prazo, e
  avisa de novo quando o fluxo volta (CRYP-104).
- A folga do alerta é editada em Configurações e os alertas aparecem no Radar.

## [0.4.0] — 2026-12-06

- Radar: tela própria no menu lateral, com filtro por período (CRYP-103).
- Card "pulso do motor" no Dashboard (CRYP-102).

## [0.3.0] — 2026-12-06

- Radar: cada avaliação das estratégias fica registrada no banco, com a distância até o gatilho (CRYP-101).

## [0.2.0] — 2026-11-10

- Correções da rodada 3 da auditoria do código e o feed de atividade com histórico.

## [0.1.0] — 2026-11-10

- Primeira versão publicada do Sistema Cripto, em imagem Docker no GHCR.
