# 05 — Framework de acesso e estudo de interação

O acesso tem três modos por conta. Arquivos antigos continuam em `protocol`.

| `access.mode` | O que mede |
| --- | --- |
| `protocol` | Baseline atual: mensagens pelo hook, tarefas e limitador existentes |
| `timed_protocol` | O mesmo transporte, com tempo por ação e rechecagem depois da espera |
| `browser` | Controle visível → reação → rechecagem → mouse/teclado do Playwright → confirmação + atualização visual |

O modo `browser` mantém uma ação em andamento por conta. A referência do elemento é preservada durante a reação. Controles de preparação podem ser reencontrados após uma atualização da página; a compra do mesmo item também pode, desde que quantidade, estoque e orçamento sejam conferidos novamente antes de enviar. Alvos dinâmicos substituídos cancelam a decisão antiga. Na captura também se verifica a geração do slot; um novo pokemon no mesmo slot não recebe a decisão anterior. O evento interno de morte não basta: o botão de corpo precisa estar visível e acionável.

As entradas usam as APIs de mouse/teclado do Playwright. O adapter não chama funções do jogo, `dispatchEvent`, `.click()` via JavaScript ou o envio direto do hook. O WebSocket continua sendo observado para confirmar qual pacote saiu e qual resposta chegou.

## Configuração

Com o app fechado, edite a conta em `data/config.json`. Exemplo para o estudo:

```json
{
  "access": {
    "mode": "browser",
    "hidden_tab": "pause",
    "record_behavior": true,
    "ready_timeout_ms": 4000,
    "outcome_timeout_ms": 8000,
    "max_ready_attempts": 2,
    "timing": { "model": "empirical", "seed": 42 }
  }
}
```

Os modelos são `none` (sem reação acrescentada), `uniform` (baseline uniforme de 100–500 ms) e `empirical` (amostra dos intervalos por tipo). Os valores iniciais são **valores de configuração, sem calibração humana**: novo alvo 350 ms, repetição 150 ms, resultado 500 ms, menu 250 ms e recuperação 1.000 ms. A recuperação cresce com as tentativas e tem teto de 30 segundos. Nenhuma distribuição garante semelhança com pessoas.

Para aplicar alterações em `access`, feche e reabra a conta. A chave geral **Bot pausado** cancela ações ainda não enviadas. `hidden_tab: "pause"` impede novas entradas enquanto `document.visibilityState` não for `visible`; `continue` permite explicitamente o experimento em segundo plano. Isso pode pausar uma conta minimizada mesmo que o app mantenha o jogo atualizando.

## Gravar sessões manuais e calibrar

1. Ative `access.record_behavior`, mantenha a conta com `actions_enabled: false` e reabra-a.
2. Jogue manualmente pelos controles que o bot usa. A gravação fica em `data/recordings/<conta>/behavior/`.
3. Rode, usando os nomes reais dos arquivos:

```powershell
.venv\Scripts\python -m core.behavior calibrate manual.behavior.jsonl timing.json
```

Copie o objeto de `timing.json` para `access.timing`. O comando informa os tipos ainda sem amostras; nesses tipos ficam os valores iniciais. Os rótulos de recuperação podem ser anotados no JSONL depois de revisar a sessão. Recolha sessões de validação separadas das usadas para calibrar.

O arquivo `.behavior.jsonl` guarda apenas métricas e eventos permitidos: tipo de ação, intervalo, tempo desde a disponibilidade visual, duração do movimento/pressão e posição relativa do clique. As posições ficam dentro do alvo. As amostras de movimento, pressão e posição permanecem juntas, selecionadas por distância semelhante; sem amostras, o clique usa o centro e não inventa uma trajetória irregular. `burst_size` e `pause_samples` permitem inserir pausas observadas entre grupos de ações; vêm desativados.

O observador visual amostra a disponibilidade a cada 50 ms durante frames visíveis. Essa medida tem resolução limitada e **não mede atenção, percepção ou decisão humana diretamente**. Mede o tempo desde que um controle pareceu disponível no DOM. Entradas em campos de login, valores digitados, nomes de teclas, texto de página, chat, URLs e dados de conta não são registrados. O rótulo `manual` depende de o bot estar pausado; não execute outro automatizador durante essa sessão.

O arquivo separado `.behavior.metadata.jsonl` registra `navigator.webdriver`, visibilidade, tamanho da janela e `isTrusted`. Esses sinais são observados como estão. Um evento confiável não identifica uma pessoa, e uma sessão manual em um navegador aberto pelo Playwright pode continuar com `webdriver: true`.

## Comparar os experimentos

Grave os modos acima com as mesmas tarefas e condições, além de sessões manuais. Use `seed` para repetir o sorteio do modelo de tempo; os tempos reais do navegador continuam variando.

```powershell
.venv\Scripts\python -m core.behavior compare manual.behavior.jsonl bot.behavior.jsonl
.venv\Scripts\python -m core.behavior compare manual.behavior.jsonl bot.behavior.jsonl --metadata
```

O relatório separa os cinco tipos de ação, mostra quantidade de amostras, medianas e distância entre distribuições (KS, de 0 a 1). Ausência de dados aparece como `null`. No transporte direto, só há intervalos entre mensagens: não se inventam movimentos ou tempos de reação visual para esse baseline. O arquivo não mistura metadados do navegador nas métricas comportamentais; `--metadata` os acrescenta em uma seção independente.

Para avaliar um detector da competição, forneça as previsões em JSONL, uma linha por sessão de validação:

```json
{"features":"behavior","label":"manual","flagged":false}
{"features":"behavior+metadata","label":"manual","flagged":true}
```

```powershell
.venv\Scripts\python -m core.behavior scores predictions.jsonl
```

Isso calcula falsos positivos nas sessões manuais e detecção nas sessões de bot separadamente para cada conjunto de atributos. O framework não inclui um detector e não apresenta a distância KS como probabilidade de detecção.

## Controles mapeados e limites

Os seletores vieram do cliente público citado em [04-protocolo-websocket.md](04-protocolo-websocket.md), conferido em 02/12/2026. Os testes de navegador usam fixtures locais desses contratos, sem conta ou tráfego real.

| Ação | Controle / confirmação |
| --- | --- |
| Captura | `#caidos-bolas`, `.caido[data-slot]`; evento `bola` do mesmo slot e ballId, um único envio observado e desaparecimento/substituição do corpo |
| Ativo | Nome em `#time .poke-linha[data-id]`; `activeId` e classe `.ativo` |
| Hunt | Menu Mapa, região e marcador por `data-slug`; hunt no estado e menu fechado; timeout pode ser reconciliado pelo estado recente e HUD |
| Centro | `#ir-centro`, `#centro-curar`; estado/evento e painel visível |
| Passe | Menu Passe, `#ps-resgatar`; resposta de resgate e botão atualizado |
| Prey | Mochila → Prey, primeira cartela grátis; roleta/escolha e cartela atualizada |
| Chocadeira | Mochila → Chocadeira, slot e tipo de ovo; evento e slot ocupado |
| Market NPC | Menu Market → compra → categoria → quantidade → comprar; evento e quantidade visual maior |
| Automações | Poção, revive, retorno, listas de poções/revives e limiar de HP; cada alteração confirma antes da próxima |

A interface de HP aceita 10%, 20%, … 100%; valores intermediários são recusados no modo browser. IDs desconhecidos, controles ausentes, filtros do Mapa que escondam o alvo ou layouts diferentes falham sem substituir o transporte por envio direto. O adapter atual usa a interface desktop. Captura e compras no Market foram exercitadas em uma conta autenticada no cliente v1.510.10 em 02/12/2026; as outras rotas têm validação local. Responsividade móvel continua sem validação.

Há no máximo três tentativas de prontidão, configuráveis, antes de qualquer entrada. Abrir menus e preencher quantidades não conta como enviar uma compra. Depois de uma entrada que submete uma ação, um timeout é ambíguo: a sequência **para**. Não repete compras/arremessos sem saber o resultado; se a confirmação original não chegar, continua exigindo inspeção e reabertura da conta. Recusas confirmadas continuam usando o recuo das tarefas. As respostas que chegam durante a entrada ficam guardadas até a tarefa registrar sua ação pendente, evitando perder confirmações rápidas. Corpos conservam o horário de observação mesmo quando a entrega ao motor foi adiada.

**Recuperação de troca de hunt:** o cliente pode recusar o clique localmente quando a trava de combate volta, sem enviar pedido nem erro. `hunt.select`, uma navegação sem consumo, permite replanejar a partir de uma atualização do servidor posterior ao clique, recebida nos últimos 5 segundos, e localização compatível no HUD (ou controles do Centro). Se a hunt pedida já está ativa, confirma; se outra localização conhecida permanece ativa, libera as outras tarefas e o modo tenta novamente com seu recuo normal. Sem essas evidências, mantém a pausa e verifica respostas tardias sem reenviar cliques. A observação original não é apagada por tarefas bloqueadas. O Deck/cartão exibe **AÇÕES BLOQUEADAS**, a ação responsável e a recuperação esperada; o motor suspende tentativas enquanto o bloqueio existir, evitando uma linha de erro a cada tique.

**Confirmação tardia de captura:** `ball.throw` também pode liberar o bloqueio quando chega o evento `bola` original, com o mesmo `slot` e `ballId`, após um único envio observado para esse slot. Exige ainda estado posterior ao clique recebido nos últimos 5 segundos e o corpo original ausente ou uma nova geração no slot. Uma bola confirmada que falhou em capturar também conclui o arremesso. Um evento `capturado` sozinho (sem slot), gasto de inventário, evento Safari, outra bola/alvo ou múltiplos envios para o mesmo slot não autorizam recuperação. O adapter guarda só o recibo correspondente enquanto aguarda; a recuperação não envia entrada, não repete gastos nem contabiliza os eventos novamente. Compras continuam sem reconciliação automática.

## Captura, reposição e economia

O Deck e o cartão da conta compartilham o mesmo mostrador de economia (`ui/economy.py`). Passe o mouse sobre ele para ver custos separados, orçamento e regras de reposição. `core/economy.py` conta os eventos confirmados do servidor, incluindo bolas que falharam; uma tentativa de clique ou envio não vira gasto.

| Medida | Cálculo |
| --- | --- |
| Loot | Ouro dos abates observados |
| Compras | Ouro efetivamente debitado nas compras confirmadas |
| Consumo estimado | Bolas + poções + revives usados, ao preço de reposição do NPC |
| Lucro estimado | Loot − consumo estimado |
| Δ saldo | Saldo atual − saldo na abertura da conta |

Comprar repõe estoque; descontar também a compra do lucro estimado contaria o mesmo consumível duas vezes. Pokémon capturados não recebem valor de revenda no cálculo. Preços/IDs desconhecidos e períodos desconectados aparecem explicitamente; não se presume custo zero. O saldo pode receber outros movimentos, mostrados em `other_cash_change` no relatório.

As opções de proteção ficam em **Configurar → Captura / Estoque**:

- `capture.protect_profit`: espera o loot observado financiar a próxima bola, mantendo uma reserva estimada de duas doses da poção automática mais cara em uso. Sem preço conhecido ou após uma lacuna de observação, aguarda inspeção/reabertura.
- `stock.protect_starting_gold`: a reserva efetiva é o maior valor entre a reserva configurada e o saldo na abertura. As compras usam só o excedente, respeitando também o teto de gasto por hora. Quantidade, necessidade e orçamento são conferidos novamente imediatamente antes do input.
- As regras existentes de estoque continuam sendo “abaixo de X, completar até Y”. O Market do NPC abre sobre a hunt; não é necessário viajar ao Centro para comprar.

Essas proteções limitam os comandos do bot; não garantem saldo ou lucro futuro contra mudanças de preço, gastos manuais, falta de loot ou consumo contínuo da automação de cura do jogo. Pausar o bot deixa essas automações do próprio jogo como estavam. Para encerrar a observação, pare a conta.

O relatório resumido é salvo a cada cinco segundos e ao encerrar em `data/measure/<conta>.session.json`: economia, estoque, orçamento, tarefas e estado do controlador de acesso. Não contém chat, credenciais ou tráfego bruto. Reabrir a conta começa uma nova sessão e uma nova referência de saldo. Os ensaios locais de 02/12/2026 foram preservados em `data/measure/trials/` (dados locais ignorados pelo Git).

O fechamento da janela deixa o loop gráfico atender mensagens enquanto encerra o navegador embutido; só então termina o motor. Isso evita o timeout observado quando a GUI esperava o Chrome de forma bloqueante.

### Reposição adaptativa por hunt

Em **Configurar → Estoque**, ative “Planejar a reposição pela duração dos suprimentos nesta hunt”. Os itens continuam limitados às regras marcadas como ativas. Os padrões são: cobrir **60 min**, disparar a reposição com **15 min** de cobertura, lote mínimo de **15 min**, emergência em **3 min**, intervalo mínimo de **5 min** entre compras do mesmo item e margem de consumo de **25%**. Todos são configuráveis.

As quantidades vêm dos usos confirmados de cada item por hora na mesma hunt, com o mesmo Pokémon e política de captura/cura. Exemplo: 120 Ultra Ball/h → alvo 150 bolas para 60 min com 25% de margem; repõe abaixo de 38, em lotes de pelo menos 38 quando houver orçamento. Uma hunt que consome o dobro recebe o dobro da cobertura em unidades. O campo “Dura aprox.” usa o consumo observado sem a margem adicional.

Só se usa a taxa de um item após **2 min observados e 3 usos**. Até lá, os limites manuais são o fallback, com lote mínimo igual à diferença entre mínimo e alvo; sem estoque suficiente, a emergência permite compras menores. Estoque já suficiente não é comprado só para consumir o orçamento. Uma compra parcial útil encerra a visita: não continua completando o alvo depois de cada consumo. O preço, necessidade e orçamento são conferidos novamente antes do envio; a demanda é estabilizada por um minuto para não oscilar enquanto o menu abre.

Quando os suprimentos estão próximos de acabar, cura/revive têm prioridade sobre bolas. A emergência pode furar o lote mínimo e o intervalo, **nunca** a reserva de ouro ou o teto horário. Fora da emergência, se faltar ouro para um lote útil, o bot espera juntar o excedente. O horário da última compra é persistido com o gasto horário, para que reiniciar não libere uma sequência de pequenas compras.

### Interface “Analisar hunt”

O botão está no **Deck** e no **cartão da conta**. Abre um painel atualizado ao vivo com loot/h, custo de consumíveis/h, lucro estimado/h, projeção para a duração configurada, capturas/arremessos, custo em bolas por captura, estoque, consumo por item, tempo restante, gatilho/alvo e custo do próximo lote. A tabela inferior compara as hunts observadas, separando Pokémon e configuração de captura.

Os veredictos são:

- **Ainda medindo / Lucro parcial:** amostra insuficiente; uma avaliação positiva exige 10 min e 20 abates.
- **Vale a pena:** lucro observado maior que 5% do loot, com amostra suficiente e custos completos.
- **Margem apertada:** sobra entre 0% e 5% do loot.
- **Não compensa:** consumo maior que loot, após pelo menos 2 min e 5 abates.
- **Risco de desmaio:** houve desmaio na amostra.
- **Custo incompleto / Medição antiga:** falta preço/valor ou a medição tem mais de 24 horas; o painel não apresenta um parecer positivo.

As medições ficam em `data/measure/<conta>.hunts.json`. Tempo desconectado, Centro, Safari, Boss, Místico e Casa não entra como tempo de lucro da hunt. Uma visita ao Centro conserva a previsão de suprimentos da mesma hunt/Pokémon. Mudança de política de captura/cura cria outra amostra; avanço de cinco níveis no Pokémon ou dados com mais de 24 horas reiniciam a amostra relevante. Os dados antigos do simulador não são convertidos em lucro completo, pois não incluíam todos os consumíveis. O ranking anterior do modo Farm Ouro continua modelando combate e poções; a nova interface deixa essa diferença explícita.

Conta 1 foi configurada com a reposição adaptativa de 60 min, mantendo a chave geral do bot pausada e as proteções de saldo existentes. A nova lógica foi validada em testes locais, incluindo um ciclo simulado de uma hora; o ensaio ao vivo abaixo antecede esta adaptação.

### Ensaio observado em 02/12/2026

Relatório local: `data/measure/trials/20261202-215411-capture-restock.json`. Conta parada após 258 s online; bot deixado pausado. Mesmo motor `Instance` e adapter `browser`, com navegador oculto para liberar o desktop.

| Resultado confirmado | Valor |
| --- | --- |
| Arremessos / capturas | 20 / 0 |
| Reposição | 49 Ultra Ball + 48 Small Potion, em 12 compras |
| Loot / compras | 8.785 / 8.770 ouro |
| Bolas / poções consumidas | 20 (2.600 ouro) / 23 (1.150 ouro) |
| Lucro estimado | 5.035 ouro |
| Saldo inicial → final | 1.059.939 → 1.059.954 (+15) |
| Estoque líquido | +29 Ultra Ball, +25 Small Potion |

O saldo conciliou com loot menos compras, sem lacunas de observação ou custos desconhecidos. A reposição das poções permaneceu parcial (4.700 para uma meta de 4.730), respeitando o orçamento restante de 15 ouro. O fim veio do limite de duração do ensaio. Foram observadas recusas de planos cujos controles/corpos mudaram antes do envio; o motor se recuperou e continuou. A proteção adicional para atualização do botão Comprar foi validada depois em fixture local. O ensaio comprova arremessos e reposição com saldo protegido nesse período; avaliar operação prolongada e uma captura bem-sucedida ainda exige mais observação.

## Verificação local

### Captura em hunts rápidas

No acesso `browser`, mortes de selvagens e respostas de bola acordam somente a
tarefa de captura. Uma resposta confirmada pode levar ao próximo corpo sem o
antigo sono adicional de 3 segundos. As demais tarefas continuam na cadência
normal, inclusive reposição; uma fila longa de corpos não as impede de rodar.
O modo `protocol` conserva sua cadência de referência.

Os inputs continuam serializados e passam pelos mesmos controles de orçamento,
pausa, visibilidade, identidade/validade do alvo e confirmação do resultado.
`CAPTURE_MIN_INTERVAL_S` mantém ao menos 1,3 s entre o término de um clique de
bola e o início do próximo input de bola, além do limitador geral. O alvo e a
pausa são conferidos novamente após essa espera. Resultado desconhecido mantém
o bloqueio de acesso; a mudança de agendamento não autoriza repetir a bola.

Se o nó do corpo desaparecer na checagem final do clique, o erro pode ocorrer
antes de qualquer input. Essa falha só é tratada como não enviada quando o
erro de nó desconectado inclui o trace do Playwright e ele ainda não chegou
à etapa de input. O alvo pode então ser reavaliado no próximo plano. Trace
ausente, fase desconhecida, input já iniciado ou uma etapa anterior enviada
continuam bloqueando ações incertas. Um timeout também pode ser anterior ao
input: se um menu cobrir o corpo na última checagem, o trace precisa conter
somente as etapas conhecidas de preparação. Repetições compactadas do trace
são verificadas; qualquer etapa de input ou requisição observada impede essa
classificação. O próximo plano revalida o alvo e fecha menus pelo fluxo normal,
sem repetir uma bola enviada. `access.last_failure.submitted` distingue esses
casos no diagnóstico, sem registrar texto da página. Essa condição foi
reproduzida com zero cliques e zero mensagens enviadas na fixture local.

`access.last_failure.click_phase` registra somente a classificação
`pre_input`, `input_started`, `submission_observed` ou `unknown`; nunca o
texto do trace, que pode conter texto da página. `access.capture_evidence`
mostra a quantidade de requisições do slot e se houve requisição/recibo
correspondente. Esses dados permitem diagnosticar o bloqueio pela API local.

A API inclui `capture.targets_seen` e `capture.expired_unattempted`, além da fila
e dos resultados pendentes. No modo de navegador, a seleção cruza cada decisão
com uma observação nova dos cartões visíveis, sem usar o cache de diagnóstico.
Um corpo ausente não ocupa a espera de um alvo mais novo; ele pode voltar a ser
considerado se reaparecer antes de expirar. A margem necessária antes da expiração
parte de 3,5 s e se ajusta pelo tempo dos arremessos concluídos, sem aprender com
esperas que falharam. Tentativas não concluídas cedem por 2 s para os outros alvos.

Alvos transitórios são procurados sem espera de locator; a checagem inicial de
prontidão dura no máximo 1 s e não é repetida no mesmo plano. Depois da reação,
o clique nativo faz a última checagem de actionability, evitando dois trials
redundantes enquanto o jogo recria o cartão. O clique real mantém
seu timeout normal, a identidade do nó, o intervalo mínimo e a confirmação do
servidor. Um envio observado durante a reação cancela o clique do bot, inclusive
quando a animação ainda mantém o cartão visível. Envios realmente ambíguos seguem
bloqueados, sem repetição automática.
`access.last_failure.input_phase` identifica localização, prontidão, reação,
movimento, validade ou entrada nativa sem expor texto da página.

`capture.visible_candidates`, `capture.eligible_candidates`,
`capture.estimated_input_seconds` e `capture.selection_replans` mostram a seleção
pela API. O contador `expired_unattempted` registra corpos acompanhados que
expiraram sem uma tentativa confirmada pela camada de acesso; não conta corpos
descartados pelo filtro de espécies. Compare bolas consumidas e abates da mesma
amostra de hunt para avaliar cobertura. Cobertura de arremessos é diferente da
chance de captura. Não há garantia de atingir todos os corpos: latência, ritmo
de combate e validade dos alvos ainda limitam a fila.

```powershell
.venv\Scripts\python -m pytest
$env:OAKSLAB_BROWSER_TESTS = '1'
.venv\Scripts\python -m pytest tests/test_access_browser.py
```

No Windows os probes usam Chrome instalado, headless; em outros sistemas usam Chromium do Playwright. `OAKSLAB_BROWSER_CHANNEL` permite selecionar `chrome`, `msedge` ou `chromium`. Todos os pedidos de rede das fixtures são abortados. Cobrem inputs reais, respostas anteriores à atualização visual, troca de alvo e geração, tempo limite, aba oculta, preenchimento e privacidade do gravador.

Referências das APIs: [actionability do Playwright](https://playwright.dev/python/docs/actionability), [mouse](https://playwright.dev/python/docs/api/class-mouse), [visibilidade da página](https://developer.mozilla.org/en-US/docs/Web/API/Page_Visibility_API) e [WebDriver](https://www.w3.org/TR/webdriver2/).
