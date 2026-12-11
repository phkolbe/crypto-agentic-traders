# CLAUDE.md — crypto-agentic-traders

Robôs de trading de cripto (projeto à parte, sem relação com a Pampufa). Documentação no cofre Obsidian
`C:\MyWorkspace\obsidian\cryptocoins\` (comece por `00-inicio.md` e `andamento.md`).

## Arquitetura no cofre, em ArchZumen

O modelo da arquitetura mora em `C:\MyWorkspace\obsidian\cryptocoins\arquitetura\v1\crypto.zumen`, desenhado no próprio Archsmith e embutido view a view na nota
`C4.md`. **Mudou a solução, muda o modelo no mesmo passo:** container, módulo ou componente; integração ou
consumidor externo; hospedagem, rede, CI ou distribuição; sinal de observabilidade; e também o que sai. Use a view do
assunto, rode `pnpm archzumen fmt` e `pnpm archzumen lint` a partir de `C:\MyWorkspace\produtos\archsmith` e olhe o
desenho. Não gere SVG nem imagem no cofre: a nota embute `![[<arquivo>.zumen#<view>]]` e o plugin desenha. A regra
completa está no CLAUDE.md global.
