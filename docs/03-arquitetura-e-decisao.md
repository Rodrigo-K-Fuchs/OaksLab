# 03 — IdleDeck × 4 Chromes × app próprio, e a arquitetura

Atualização de 02/12/2026: o transporte por WebSocket descrito aqui continua sendo o baseline padrão. O caminho opcional por controles do navegador e os experimentos de tempo/gravação estão em [05-access-study.md](05-access-study.md).

## O problema que a escolha resolve

O bot precisa, por conta: (1) sessão isolada (o jogo derruba a sessão se a mesma conta abrir em outro lugar), (2) aba que não congela em 2º plano, (3) acesso ao WebSocket do jogo para **ler o estado** e **enviar ações**, (4) ser controlado pela nossa interface.

## Comparação

| Critério | IdleDeck | 4 janelas do Chrome | **App próprio controlando Chromium (recomendado)** |
| --- | --- | --- | --- |
| Isolamento por conta | sim (perfil Chromium por conta) | só com 4 perfis do Chrome | sim (perfil persistente por instância) |
| Não congelar em 2º plano | sim | não garantido (economia de memória / aba em 2º plano) | sim (flags do Chromium que desligam o throttling) |
| Reconectar / recarregar sozinho | sim | não | sim (supervisor do bot) |
| Bot ler o estado e enviar ações | só via extensão instalada em cada conta | só via extensão | direto: script injetado antes do jogo carregar + ponte com o Python |
| Interface única controlando as 4 | **não** (sem API, sem SDK, sem depuração remota) | não | **sim** |
| Iniciar/parar/reiniciar instância pelo bot | não | não | sim |
| Dependência de terceiros | app de código fechado, conta no site deles, telemetria a cada 5 min, anúncios/afiliados | nenhuma | nenhuma |
| Esforço | baixo para abrir contas, alto para integrar o bot | médio | médio (a gente controla tudo) |

**Conclusão:** IdleDeck é ótimo para **deixar contas abertas**, mas ele mesmo diz que não automatiza nada e não expõe forma de ser controlado — o bot teria que virar uma extensão em cada perfil, sem uma interface central. Quatro Chromes comuns têm o mesmo problema e ainda congelam abas. O caminho que entrega tudo o que você pediu é **o app abrir o próprio Chromium**, um perfil por conta — é o que os projetos da comunidade que funcionam fazem (Electron com partições ou Edge/Chromium com perfis).

> Observação: já existem projetos abertos da comunidade que fazem parte disso (ex.: *PokeIdle Piloto*, *PokeIdle Helper*, *multi-pokeidle-io*). Servem de referência de que o caminho por WebSocket funciona; o nosso será próprio e organizado do jeito que você pediu.

## Stack proposta

| Camada | Escolha | Por quê |
| --- | --- | --- |
| Linguagem | **Python 3.12** | rápido de evoluir, ótimo para a lógica (simulador, regras) |
| Navegador | **Playwright** + Chromium, `launch_persistent_context` por instância | perfil isolado e persistente, script injetado no `document_start`, leitura de frames do WebSocket nativa, `expose_binding` para a página falar com o Python |
| Interface | **PySide6 (Qt)** + `qasync` | app de desktop de verdade, com imagens, abas e tabelas; integra com o asyncio do Playwright |
| Config | arquivos JSON por instância, validados com **pydantic** | fácil de copiar uma instância para outra |
| Histórico/métricas | **SQLite** | XP/h e ouro/h medidos por hunt, capturas, compras |

## Como o bot conversa com o jogo

```
Python (engine)  ⇄  ponte (expose_binding)  ⇄  hook.js injetado na página  ⇄  WebSocket do jogo
```

- `hook.js` roda **antes** do jogo, guarda a referência do WebSocket e expõe `enviar(msg)` (com lista de permitidos e limite de ritmo).
- O estado é lido dos frames recebidos (`welcome`, `estado`, `batalha`, `campo`) e mesclado com o módulo do próprio jogo (`/shared/estado-delta.mjs`).
- Nada de clicar na tela: o bot envia **as mesmas mensagens que os botões do jogo enviam**.

## Estrutura de pastas

```
OaksLab/
├─ app/                 # ponto de entrada (main.py), injeção de dependências
├─ ui/                  # TELAS (PySide6)
│  ├─ views/            # painel geral, instância, hunts, itens, sniper, config
│  ├─ widgets/          # cartão de instância, tabela de hunts, grade de itens
│  └─ resources/        # ícones do app, estilos (.qss)
├─ browser/             # NAVEGADOR: perfis, abertura, flags, hook.js, ponte
├─ core/                # NÚCLEO: instância, estado do jogo, eventos, fila de ações, agendador (relógio BRT)
├─ game/                # CONHECIMENTO DO JOGO: catálogo, tipos, fórmulas, simulador de combate
├─ bot/
│  ├─ modes/            # hunt, farm_xp, farm_gold, shiny, stats, pokedex, sniper
│  └─ tasks/            # estoque, passe, prey, sacrifício, chocadeira, raid
├─ data/                # config por instância, gravações, cache de imagens/catálogos, sqlite (perfis do navegador ficam em %LOCALAPPDATA%\OaksLab)
├─ docs/                # este material
└─ tests/               # fórmulas e simulador testados contra os números da wiki
```

## Fases

| Fase | Entrega | Pronto quando |
| --- | --- | --- |
| **F0 — Descoberta** | abre 1 perfil, você loga, o bot grava o tráfego real | temos exemplos reais de `welcome`, `estado`, `batalha`, `market` e confirmamos os campos marcados **(verificar)** |
| **F1 — Núcleo + tela** | instância, ponte, estado ao vivo, painel com nível/ouro/hunt/XP por hora | o painel espelha o jogo em tempo real |
| **F2 — Ações básicas** ✅ | trocar hunt, ativo, `auto.set`, estoque, bônus diários | regras de estoque e bônus rodando sozinhas |
| **F3 — Simulador + modos XP/Gold/Hunt** ✅ | avaliador de tipo/nível, ranking de hunts, medição real | o bot escolhe e troca de hunt sozinho |
| **F4 — Captura** (em andamento: arremesso pronto) | Pokedex, Shiny, Stats (`ball.throw`, Auto Coleção) | captura alvos e guarda/vende conforme regras |
| **F5 — Sniper** | monitor + compra na liberação, em Coins | compra dentro do teto, com travas |
| **F6 — 4 instâncias** | supervisor, reconexão, economia de RAM | 4 contas rodando estáveis por 24 h |

## Riscos e como o bot se protege

| Risco | Proteção |
| --- | --- |
| Atualização do jogo muda mensagens | versão do cliente monitorada → modo seguro (só observa) até revisar |
| Limite de mensagens do servidor | fila com ~1 ação/s, rajada 3, recua no aviso "Devagar aí" |
| Gastar ouro demais | reserva mínima, teto por hora/dia, disjuntor (pausa 10 min se algo não confirma) |
| Dinheiro real | diamante e Gemas fora por padrão; Gemas só no sniper, opt-in, com teto |
| Sessão aberta em outro lugar | detecta e pausa; não "puxa" a sessão de volta sozinho |
| 2 etapas pedindo código | pausa a ação e avisa |
