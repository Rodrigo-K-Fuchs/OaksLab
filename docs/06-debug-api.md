# 06 — API local de suporte

Serve para investigar e recuperar uma conta sem mexer no desktop: o estado de cada conta, as últimas ações do bot, os bloqueios observados e alguns controles (pausar, retomar, abrir, fechar, reabrir a conta e reiniciar o app). Veio do PR #1 (CamposIgor97), sem a parte do estudo de acesso.

## Vem desligada

O app só abre a API com esta linha em `data/config.json` (no nível de cima, junto de `game_url`):

```json
"debug_api": true
```

Por que desligada: com ela ligada, a senha (token) fica em `data/debug-api.json`. Essa pasta fica dentro do OneDrive, então o arquivo vai para a nuvem enquanto o app estiver aberto (a senha muda a cada abertura e só vale para `127.0.0.1` deste PC). No Windows o `chmod` do arquivo não restringe nada, então **qualquer programa do seu PC que consiga ler a pasta pode controlar o bot pela API**. Ligue só quando for investigar algo e desligue depois.

Sem a opção, `python -m core.debug_api serve` ainda abre um servidor independente que serve as leituras; os comandos de controle são recusados (`runtime_unavailable`), porque ninguém no app atende a fila.

## Uso rápido

Na pasta do projeto, com o ambiente Python ativo:

```powershell
python -m core.debug_api health
python -m core.debug_api instances
python -m core.debug_api doctor conta1
python -m core.debug_api snapshot conta1
python -m core.debug_api actions conta1
python -m core.debug_api runtime
python -m core.debug_api pause conta1
python -m core.debug_api resume conta1
python -m core.debug_api reopen conta1
python -m core.debug_api restart
```

O cliente lê `data/debug-api.json` a cada chamada (porta e senha mudam quando o app reabre). `--data-dir CAMINHO` usa outra pasta de dados (testes).

## HTTP e autenticação

- Só `127.0.0.1`, porta livre escolhida pelo sistema. Não abre acesso de outra máquina.
- Toda rota exige `Authorization: Bearer <token>`. Requisições com `Origin` (vindas de um site), `Host` diferente ou senha errada são recusadas. Não há CORS.
- O cliente ignora proxies do ambiente e não segue redirecionamentos.
- A API não serve config, logs, perfis, cookies, armazenamento do navegador nem gravações de tráfego. As seções do relatório são uma lista fixa e campos com cara de credencial passam pela mesma redação do gravador.

```powershell
$api = Get-Content data/debug-api.json -Raw | ConvertFrom-Json
$headers = @{Authorization = "Bearer $($api.token)"}
Invoke-RestMethod "$($api.base_url)/v1/instances/conta1/diagnosis" -Headers $headers
```

| Método e rota | Resposta |
|---|---|
| `GET /v1/health` | Saúde da API, PID, quantos relatórios estão recentes ou velhos |
| `GET /v1/instances` | Contas, status observado e PID do bot |
| `GET /v1/instances/{id}` | Relatório completo de suporte |
| `GET /v1/instances/{id}/actions` | Até 40 tentativas recentes de ação |
| `GET /v1/instances/{id}/diagnosis` | Bloqueios observados e esperas das tarefas |
| `GET /v1/openapi.json` | Contrato OpenAPI 3.0.3 |
| `GET /v1/runtime` | Sessão do app, PID, versão do código e pulso de 1 s |
| `POST /v1/instances/{id}/control` | `pause`, `resume`, `start`, `stop` ou `restart` da conta |
| `POST /v1/app/control` | `restart` do app, reabrindo só as contas que estavam abertas |
| `GET /v1/commands/{command_id}` | Recibo do comando e resultado |

## O relatório

Cada conta grava `data/measure/<conta>.session.json` a cada 5 s (e ao abrir o app e ao parar a conta). A API lê o último arquivo completo; se o bot travar, ela continua respondendo e marca os dados como velhos (`stale`, mais de 30 s).

Seções: `economy`, `hunt_economy`, `restock` (política efetiva, reserva, orçamento, se está bloqueado), `tasks`, `automation`, `capture_policy`, `capture` (corpos acompanhados, alvos vistos, corpos que sumiram sem arremesso, arremessos, capturas, arremessos sem resposta), `game` (hunt, Centro, nível e HP do ativo, sem nick), `inventory`, `planner` (objetivo, idade do ranking, até 80 alternativas com base simulada/medida e os multiplicadores de XP observados) e `diagnostics` (PID, versão do código, últimas 40 ações com só tipo, item, quantidade, bola e slot).

Status de uma ação: `sent` (o hook entregou ao WebSocket; a resposta do jogo chega pelos eventos), `not_completed`, `state_changed_before_input` (a rechecagem cancelou) ou `interrupted`.

`doctor` aponta `no_observation`, `telemetry_stale`, `account_offline`, `actions_paused`, `restock_budget_blocked`, `supply_empty` e `repeated_action_failure` (3 das últimas 5 ações não concluídas).

## Controles

- `pause` desliga as ações da conta (salva no config) e espera a ação em andamento terminar antes de concluir o recibo. `resume` liga de novo.
- `start` e `stop` abrem e fecham a conta. `reopen` fecha e reabre com filas novas (sem reaproveitar corpos ou compras pendentes), usando o perfil já salvo.
- `restart` (app) fecha o app pelo caminho normal, abre `python -m app.main` de novo e restaura só as contas que estavam abertas, com o mesmo painel em foco. O pedido não escolhe executável, caminho nem comando.

Um POST aceito devolve HTTP 202 e `command_id`: isso ainda não quer dizer que terminou. Consulte `python -m core.debug_api command ID` até `completed`, `failed`, `expired` ou `interrupted`. Abrir o navegador não garante login: confira `status=online` no relatório. Login que pede o titular continua manual.

Corpo obrigatório de um POST:

```json
{
  "request_id": "32 caracteres hexadecimais de um UUID novo",
  "app_session": "valor de GET /v1/runtime",
  "action": "pause"
}
```

Repetir o mesmo `request_id` devolve o recibo anterior sem executar de novo; reutilizá-lo com outro conteúdo dá 409. Um comando espera no máximo 30 s na fila, exige o pulso recente do app e a mesma sessão, e nunca é reaplicado em outro processo. No máximo 16 comandos ativos. Os recibos ficam em `data/control/commands.sqlite`.

## Testes

```powershell
.venv\Scripts\python -m pytest -q tests/test_debug_api.py tests/test_debug_control.py
```

Usam arquivos temporários e localhost, sem conta real.
