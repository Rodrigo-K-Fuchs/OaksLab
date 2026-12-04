# Oak's Lab

## API local para suporte

A API de diagnóstico permite investigar contas, capturas, reposição e falhas sem
controlar o desktop. Inicia com o app; `python -m core.debug_api serve` também a
inicia separadamente. Use `python -m core.debug_api doctor conta1` para consultar
os bloqueios ou `python -m core.debug_api snapshot conta1` para o relatório.
É autenticada e restrita a localhost, com idade dos dados explícita. Também permite
`pause`, `resume`, `reopen` da conta e `restart` do app, com recibos consultáveis
e proteção contra repetição de comandos.
Rotas HTTP, token local, exemplos e limites: [guia da API](docs/06-debug-api.md).

## Reposição por objetivo e diagnóstico

Em **Configurar → Estoque**, habilite **Farm XP: permitir investimento em suprimentos**
para investir o ouro acima da reserva fixa durante Farm XP. Esse modo não exige lucro
para capturar nem eleva a reserva ao saldo de abertura. A reserva fixa, o teto por hora,
os lotes adaptativos e a confirmação de cada compra continuam valendo. Ao trocar para
outro modo, as proteções de saldo de abertura e lucro configuradas voltam a valer.
O padrão de instalações existentes é manter essa opção desligada até ser escolhida.

O Deck mostra quando o orçamento bloqueia a reposição. **Investindo em XP** identifica
uma hunt com custo líquido no modo XP; o custo continua visível e não vira lucro.

O app atualiza automaticamente **data/measure/<conta>.session.json** a cada 5 segundos
enquanto observa a conta. O diagnóstico contém a política efetiva, reserva, orçamento,
estoque, próximos lotes, tarefas e suas esperas, acesso interrompido e as últimas 40
tentativas do bot. Também identifica o processo e a versão do código em execução.
Confira `updated_at`; mais de 30 segundos sem atualização pode indicar conta parada
ou observação interrompida. `confirmed` é o resultado devolvido pela camada de acesso;
compare-o com os recibos/estoques para investigar uma compra.
`access.step` identifica o controle em uso; `access.last_failure` registra a última
falha com horário, ação, controle e etapa, sem copiar texto da página.

Uma troca de hunt interrompida fecha o mapa enquanto o bot está ativo. Fechar esse
menu não depende de um corpo ainda existir; o arremesso continua exigindo um alvo
válido. Pausar ou parar impede também os cliques de limpeza. Uma tentativa de bola
não concluída aparece no status da Captura, sem contar como bola enviada.

Esse arquivo é local e ignorado pelo Git. Um assistente com acesso à pasta pode lê-lo
sem controlar o computador. Para suporte remoto, compartilhe esse arquivo explicitamente;
o app não faz upload automático. Ele não exporta cookies, tokens, chat nem o perfil de login.

App de desktop que roda bots para o pokeidle.io — até 4 contas, cada uma com o seu modo. Documentação do jogo, da especificação e da arquitetura em [docs/](docs/README.md).

**Estado atual: fase 3 concluída** — o app abre a conta num Chrome próprio, mostra o jogo ao vivo no painel e cuida sozinho de **estoque**, **automações do jogo** e **bônus diários** (Passe, Prey grátis, Chocadeira). Desde a fase 3 ele também **escolhe e troca de hunt e de pokemon ativo sozinho** nos modos **Farm XP**, **Farm Ouro** e **Hunt**, com um simulador de combate conferido com batalhas reais. A fase 4 começou: o bot já **arremessa bolas** sozinho (só nas espécies que faltam, ou em todo pokemon derrotado).

## Como rodar

Precisa do Python 3.12 e do Google Chrome instalados.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m app.main
```

Depois da primeira vez, basta dar dois cliques em `run.bat`.

Instalações anteriores reutilizam automaticamente os perfis em `%LOCALAPPDATA%\PokeIdleBot\profiles` quando ainda não existe a nova pasta de perfis.

## Primeiro uso (uma conta)

1. No Deck, clique no botão de abrir (ícone de play) ao lado da *Conta 1*. Abre uma janela do Chrome só desta conta (perfil próprio, separado do seu Chrome).
2. Faça login nessa janela. O login fica salvo no perfil da conta (em `%LOCALAPPDATA%\OaksLab\profiles`, fora do OneDrive); nas próximas vezes ela já abre logada.
   - Se o Google disser que o navegador não é seguro, use **Login** no painel Deck. O app fecha a sessão automatizada e abre o Chrome/Edge normal com o perfil daquela conta. Entre no jogo nessa janela, feche-a e clique em **Abrir** no painel da mesma conta. O Google pode bloquear navegadores controlados por automação ou embutidos em outro app.
3. Quando o cartão ficar **online**, o painel passa a espelhar a conta.

> A conta só joga em um lugar por vez. Se ela estiver aberta no seu Chrome normal, abrir no bot pausa a outra (e vice-versa). O cartão mostra **aberta em outro lugar** quando isso acontece, e o bot não retoma sozinho.

## Quatro contas ao mesmo tempo

O app tem duas abas: **Deck**, com quatro telas em grade 2×2 e controles individuais de abrir/fechar na barra lateral, e **Bot**, com o painel de controle. Abra cada conta pelo botão ao lado do nome. No Deck, use **Maximizar** no painel de uma conta e **Grade 2x2** para voltar; a tela ampliada usa zoom de 175% e a grade usa 100%. Minimizar a janela não para as contas; só **Fechar** o app encerra o runtime. Configuração, estado, ações, captura e tarefas são independentes por conta; o runtime e a janela do app são compartilhados.

## Fase 4 (começo) — captura

Em **Configurar → Captura**, ligue a captura da conta e escolha em quais corpos o bot arremessa:

| Opção | O que o bot faz |
| --- | --- |
| **Só as espécies que faltam na Pokédex** (padrão) | Arremessa só em espécies com menos de N capturas (padrão 1). Assim que captura, para de gastar bola nela. No modo Hunt vale o maior entre N e as "capturas para concluir" da hunt. |
| **Todo pokemon que derrotar na hunt** | Arremessa em todo corpo, de qualquer espécie. É assim que se caça shiny: o jogo sorteia o shiny em cada arremesso (1 em 24.000), então não dá para ver um shiny antes. |
| **Só as espécies que eu escolher** | Arremessa só nas espécies marcadas na lista (com filtro por nome). Opcional: parar numa espécie quando ela tiver N capturas. |

- **Uma bola por corpo**, como o jogo permite (errou, o corpo some). Se o jogo não responder ao arremesso, tenta mais uma vez enquanto o corpo existir (30 s). Com 3 arremessos seguidos sem resposta, a captura pausa 1 min, depois 2, 4… até 30 min; a contagem e a espera zeram assim que o jogo responde a um arremesso. Pausa e retomada aparecem no log da conta.
- **Bolas:** marque as que o bot pode usar e escolha se usa primeiro a mais forte (mais chance por corpo) ou a mais barata. Só usa o que já está na mochila; para repor, crie uma regra na aba **Estoque**.
- Não arremessa no Safari, no Boss, no encontro místico nem na Casa, e fica parado se a automação VIP do jogo ("bola até capturar") estiver ligada, para não arremessar duas vezes.
- A linha de tarefas no cartão mostra quantas bolas e capturas foram feitas na sessão.
- A captura vem desligada por padrão.

> **Regras do jogo.** Os Termos (seção 5, "Automação") permitem automação no jogo, desde que siga as mesmas regras de quem joga na mão: não explorar falhas, não burlar limites (contas por pessoa e por rede, travas do Mercado) e não sobrecarregar o servidor. A captura fica dentro desses limites: uma bola por corpo, no máximo um arremesso por tique, nada se a automação VIP do jogo já estiver ligada, e espera quando o jogo recusa.

## Fase 3 — modos de objetivo

Em **Configurar → Modo** você escolhe o objetivo da conta:

| Modo | O que o bot faz |
| --- | --- |
| **Farm XP** | Vai para a hunt que dá mais XP por hora. "XP do treinador" escolhe o melhor par hunt × pokemon; "Upar um pokemon" deixa o pokemon escolhido de ativo e acha a melhor hunt para ele. |
| **Farm Ouro** | Vai para a hunt com mais **ouro líquido** por hora (ouro dos abates − custo estimado das poções). |
| **Hunt** | Fica numa hunt fixa, ou sorteia hunts cuja espécie ainda não foi capturada e passa para a próxima quando ela entra na Pokédex. |

- **Tipo × nível, sempre:** para cada hunt o bot escolhe o pokemon do time com a melhor vantagem de tipo. Um pokemon nunca vai para hunt acima do nível dele (Nv 18 não entra em Nv 19, a menos que você libere em *Regras*), e só usa pokemon até o nível do treinador + 5 (o inicial sempre pode).
- **Sobrevivência:** a hunt sai da lista se um golpe do selvagem, ou uma luta inteira, tirar mais que 1/margem do HP (margem padrão 3×). Se um pokemon desmaiar numa hunt, ela sai da lista para ele.
- **Estimado + medido:** o simulador usa as fórmulas do jogo (dano, efetividade ampliada da hunt, selvagem ×1,8, HP ×5, recarga dos golpes, Dia Sazonal). Depois de ~10 min numa hunt vale o número medido de verdade (salvo em `data/measure/`). De hora em hora ele mede a 2ª melhor por alguns minutos.
- **Trocas seguras:** só troca de hunt fora de luta, com 12 s entre trocas de área e 4 s entre trocas de ativo; fica no mínimo 10 min numa hunt que escolheu e só troca se a outra render 10% a mais (ajustável). No Centro espera a volta automática. Nunca usa "desistir do combate". Não mexe em nada durante Safari, Boss, Místico ou Casa.
- A tabela da aba **Modo** mostra, para o time atual, as hunts com melhor pokemon, abates/h, XP/h, ouro/h, poções/h, ouro líquido/h, se o número é estimado ou medido e se a hunt é segura.
- No modo Hunt, ligue a **Captura** para o bot arremessar nas espécies da hunt; a hunt conclui quando todas tiverem as capturas pedidas.

## Fase 2 — o que o bot faz sozinho

Clique em **Configurar** no cartão da conta:

| Aba | O que faz | Padrão |
| --- | --- | --- |
| **Estoque** | Regras por item do Market do NPC (4 bolas, 5 poções, 2 revives, com o ícone do jogo): "se tiver menos de X, completar até Y". Reserva de ouro que nunca é gasta e teto de gasto por hora. Cada compra tem no máximo 9.999 unidades. | nenhuma regra |
| **Automações do jogo** | Mantém as automações do servidor do jogo: poção abaixo de X% de HP (quais poções), revive (quais), voltar para a hunt depois do Centro. "Copiar o que está no jogo" puxa o que já está valendo. | o bot não mexe |
| **Bônus** | Passe de Batalha do dia (vira 00:00 de Brasília), roletada grátis do Prey + escolha da espécie (vira 18:00), ovos nas chocadeiras livres. | ligados |

- O botão **Bot agindo / Bot pausado** no cartão liga e desliga tudo de uma vez; pausado, o bot só observa.
- A linha de tarefas no cartão mostra o que cada uma está fazendo ("resgatado hoje", "ativo: +10% dano em…", "comprando 1.516 Ultra Ball").
- Depois de cada ação o bot espera o jogo confirmar; se o jogo recusar, a tarefa espera 1, 2, 4… até 30 minutos antes de tentar de novo.
- Nunca: diamante, Gemas, roletadas pagas do Prey, Twitch/Kick, Discord, votos, e "desistir do combate" (o jogo tira ~10% do XP do nível).

## Fase 0 — roteiro da descoberta (≈15 minutos)

A gravação vem **desligada**. Para gravar, ponha `"record_traffic": true` na conta em `data/config.json` (com o app fechado) e inicie a conta. Desligue de novo quando terminar.

Com a conta **online** no bot, faça à mão, na janela do jogo, o que o bot vai precisar automatizar. Cada clique seu vira um exemplo exato da mensagem que o bot vai enviar:

1. Escolha uma hunt no Mapa e deixe caçar uns 3 minutos.
2. Arremesse uma pokebola num corpo caído (se não for VIP).
3. Troque o pokemon ativo uma vez.
4. Ligue/desligue uma automação (poções ou revive) e mude o limiar de HP.
5. Market: compre 1 Poke Ball e 1 Small Potion.
6. Mercado da Comunidade: abra Pokemon, filtre por uma espécie com nota mínima, abra Itens e veja um item.
7. Prey: faça a roletada grátis e escolha uma espécie (se ainda não fez hoje).
8. Passe: resgate o dia (se ainda não resgatou).
9. Vá ao Centro Pokemon pelo botão **ir ao Centro** da hunt e volte (não use "desistir do combate": custa XP).
10. Clique em **Parar**.

A gravação fica em `data/recordings/conta1/` (arquivo `.jsonl` + `.summary.json`). Campos com cara de segredo ou dado pessoal (token, senha, e-mail, aparelho, código 2FA, sessão…, em qualquer grafia) são trocados por `***` antes de gravar, e texto que não é JSON nunca é gravado. Ela permite confirmar os campos marcados **(verificar)** nos documentos.

## Estudo de interação / framework de acesso

Cada conta agora aceita `access.mode`: `protocol` (baseline existente e padrão), `timed_protocol` (tempo por ação) ou `browser` (controles visíveis com mouse/teclado do Playwright, rechecagem e confirmação). A gravação comportamental é opcional e mantém os metadados do navegador separados. Configuração, calibração com sessões manuais, comparação e testes locais estão em [docs/05-access-study.md](docs/05-access-study.md). Os tempos iniciais ainda não são calibrados. Além das fixtures locais, captura e compras foram exercitadas na conta autenticada (cliente v1.510.10).

## Estrutura

```
app/       ponto de entrada
ui/        telas (PySide6): views/, widgets/, resources/
browser/   Chrome por conta, hook.js, leitura do WebSocket
core/      instância, estado do jogo, estatísticas, ações permitidas, gravador, motor
game/      conhecimento do jogo: catálogo da loja, ícones, viradas de dia (inclui simulador de combate)
bot/       ações do jogo, motor de tarefas, estoque/automações/bônus e modos de XP/ouro/hunt
data/      config, gravações, cache, logs (fica só na sua máquina)
docs/      mapeamento, especificação, arquitetura, protocolo
tests/     testes (`.venv\Scripts\python -m pytest`)
```

## Segurança embutida

- O bot só consegue enviar os tipos de mensagem da lista em `core/actions.py` (só o que ele usa hoje), e os campos de cada uma passam por regras: compra no Market do NPC só com ouro e no máximo 9.999 por pedido, Prey só a roletada grátis, arremesso só com bola e corpo válidos. Lista e regras são checadas também dentro da página. Compra com diamante, Gemas, Mercado da Comunidade, chat, transferência de Coins, "desistir do combate" e ações irreversíveis de conta estão bloqueadas.
- Estoque: cada compra só conta como feita quando a quantidade sobe de verdade (ou o jogo manda o evento da compra). O teto por hora usa o que o jogo cobrou e continua valendo depois de reiniciar o app.
- As gravações guardam só a contagem das mensagens de chat, amigos, DMs, tickets e avisos de outros jogadores, nunca o conteúdo, nos dois sentidos.
- Limite de 1 ação por segundo por conta (rajada de 3), e o bot segura as ações por 5 s quando o servidor pede calma.
- Erros de conta (ban, sessão inválida, limite de contas online na mesma rede) e "aberta em outro lugar" mudam o status do cartão e aparecem no log.

## Economia de captura e reposição

Deck e cartão mostram capturas/arremessos, loot, compras confirmadas, consumo estimado, lucro estimado e variação real do saldo. O tooltip separa bolas, poções e revives e mostra o orçamento de reposição. Compras repõem estoque e não são descontadas duas vezes do lucro estimado.

Em **Captura**, a opção de financiar bolas com o loot aguarda lucro observado suficiente para a próxima bola e uma reserva de cura. Em **Estoque**, proteger o saldo inicial faz as compras usarem apenas o ouro acima do saldo da abertura (ou da reserva configurada, se maior). Preço desconhecido, estado incerto ou falta de confirmação interrompem a sequência. Detalhes, limites e relatório `data/measure/<conta>.session.json`: [docs/05-economia-e-reposicao.md](docs/05-economia-e-reposicao.md#captura-reposição-e-economia).

### Suprimentos por duração e análise da hunt

**Configurar → Estoque** agora permite repor conforme o consumo medido de cada hunt: padrão de 60 min de suprimentos, gatilho em 15 min e margem de 25%. O bot espera juntar orçamento para um lote útil; compras pequenas ficam reservadas à emergência, sempre respeitando reserva e teto horário.

No **Deck** ou cartão, clique em **Analisar hunt** para ver se o loot cobre bolas, poções e revives, comparar hunts observadas e acompanhar quanto tempo cada suprimento dura. O painel mostra quando ainda falta amostra, em vez de chamar qualquer resultado inicial de lucro confiável. Configuração, critérios e limites: [docs/05-economia-e-reposicao.md](docs/05-economia-e-reposicao.md#reposição-adaptativa-por-hunt).
