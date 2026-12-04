# 05 — Economia de captura e reposição

Como o bot conta o que a hunt rende e o que ela consome, e como ele repõe bolas, poções e revives. Veio do PR #1 (CamposIgor97), sem a parte de acesso por cliques no navegador.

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

Em **Farm XP**, a opção **permitir investimento em suprimentos** (`mode.spend_for_xp`, desligada por padrão) permite gastar o excedente da reserva fixa sem exigir lucro nem preservar o saldo de abertura. A reserva fixa, o teto por hora e a confirmação das compras continuam valendo. Ao sair de Farm XP, as proteções de lucro e saldo de abertura salvas voltam a valer. A interface mostra **Investindo em XP** quando esse modo tem custo líquido; o custo permanece visível. Quando a reserva ou o teto por hora bloqueiam uma compra, o status do Estoque diz qual dos dois foi.

Essas proteções limitam os comandos do bot; não garantem saldo ou lucro futuro contra mudanças de preço, gastos manuais, falta de loot ou consumo contínuo da automação de cura do jogo. Pausar o bot deixa essas automações do próprio jogo como estavam. Para encerrar a observação, pare a conta.

O relatório resumido é salvo a cada cinco segundos e ao encerrar em `data/measure/<conta>.session.json`: economia, estoque, orçamento, tarefas, ranking de hunts, política efetiva de captura e as últimas 40 ações do bot (só tipo, item, quantidade, bola e slot). Ele é a fonte da [API local de suporte](06-debug-api.md). Não contém chat, credenciais ou tráfego bruto. Reabrir a conta começa uma nova sessão e uma nova referência de saldo. Os ensaios locais de 02/12/2026 foram preservados em `data/measure/trials/` (dados locais ignorados pelo Git).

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
