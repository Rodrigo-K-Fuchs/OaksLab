"""Configuração do app e de cada instância (uma instância = uma conta).

Fica em data/config.json. Cada opção nova entra aqui com um valor padrão seguro,
para que arquivos antigos continuem abrindo.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, model_validator

from core import paths
from core.fileio import write_text_atomic

log = logging.getLogger(__name__)

MAX_INSTANCES = 4
INSTANCE_COLORS = ("#4f8cff", "#f5a524", "#17c964", "#c084fc")


class StockRule(BaseModel):
    """"Se tiver menos de `below`, completar até `target`" para um item do Market do NPC."""
    kind: Literal["ball", "item"]
    id: int
    enabled: bool = False
    below: int = Field(default=0, ge=0)
    target: int = Field(default=0, ge=0)


class AdaptiveStockConfig(BaseModel):
    enabled: bool = False
    coverage_minutes: int = Field(60, ge=5, le=1440)
    reorder_minutes: int = Field(15, ge=1, le=240)
    minimum_batch_minutes: int = Field(15, ge=1, le=240)
    emergency_minutes: int = Field(3, ge=1, le=60)
    cooldown_minutes: int = Field(5, ge=0, le=240)
    safety_pct: int = Field(25, ge=0, le=200)

    @model_validator(mode="after")
    def ordered_windows(self):
        if self.reorder_minutes >= self.coverage_minutes:
            raise ValueError("reorder window must be shorter than coverage")
        if self.emergency_minutes > self.reorder_minutes:
            raise ValueError("emergency window must not exceed reorder window")
        if self.minimum_batch_minutes > self.coverage_minutes:
            raise ValueError("minimum batch must fit the coverage window")
        return self


class StockConfig(BaseModel):
    enabled: bool = True
    # Nunca gastar abaixo deste ouro.
    gold_reserve: int = Field(default=0, ge=0)
    # Uses the greater of this floor and the opening balance for this session.
    protect_starting_gold: bool = False
    # Teto de gasto por hora (0 = sem teto).
    max_spend_per_hour: int = Field(default=0, ge=0)
    adaptive: AdaptiveStockConfig = Field(default_factory=AdaptiveStockConfig)
    rules: list[StockRule] = Field(default_factory=list)

    def rule(self, kind: str, item_id: int) -> StockRule | None:
        return next((r for r in self.rules if r.kind == kind and r.id == item_id), None)


class GameAutomationConfig(BaseModel):
    """Automações que o próprio jogo executa (auto.set). O bot só as mantém se `manage`."""
    manage: bool = False
    auto_potion: bool = True
    potion_ids: list[int] = Field(default_factory=lambda: [200, 201, 202, 203, 204])
    hp_threshold: float = Field(default=0.3, ge=0.05, le=0.95)
    auto_revive: bool = True
    revive_ids: list[int] = Field(default_factory=lambda: [205, 206])
    auto_return_hunt: bool = True


class BonusConfig(BaseModel):
    passe: bool = True          # resgatar o Passe de Batalha do dia
    prey_free: bool = True      # roletada grátis do Prey + escolher a espécie
    incubator: bool = True      # pôr ovos nas chocadeiras livres


class CaptureConfig(BaseModel):
    """Captura (fase 4): uma bola por corpo de selvagem (bot/capture.py).

    Vem desligada; os Termos do jogo permitem automação que respeite os limites do jogo.
    """
    enabled: bool = False
    # missing = só espécies com menos de `until_count` capturas na Pokédex
    # all = todo corpo (o shiny é sorteado no arremesso: caçar shiny é arremessar em tudo)
    # species = só as espécies de `species_ids`
    targets: Literal["missing", "all", "species"] = "missing"
    until_count: int = Field(1, ge=1, le=999)
    species_ids: list[int] = Field(default_factory=list)
    # com targets="species": para numa espécie quando ela tiver `until_count` capturas
    species_until_count: bool = False
    # Bolas permitidas; só usa as que já estão no inventário.
    ball_ids: list[int] = Field(default_factory=lambda: [1])
    # Com mais de uma permitida: strong = a de maior catchRate primeiro, cheap = a mais barata
    prefer: Literal["strong", "cheap"] = "strong"
    # Confirmed loot must cover consumed supplies, the next ball and a healing buffer.
    protect_profit: bool = False


class ModeConfig(BaseModel):
    """Objetivo da conta (fase 3): o bot escolhe a hunt e o pokemon ativo sozinho."""
    # off = não mexe em hunt nem no ativo; xp / gold = farm; hunt = hunt fixa ou aleatórias
    mode: Literal["off", "xp", "gold", "hunt"] = "off"
    # Opcional: no Farm XP, reposição e captura podem gastar o ouro acima da reserva fixa
    # (sem exigir lucro nem preservar o saldo de abertura). Os outros modos mantêm as proteções.
    spend_for_xp: bool = False
    # xp: "trainer" = XP do treinador (escolhe o melhor par hunt × pokemon);
    #     "pokemon" = upar um pokemon escolhido (ele fica de ativo)
    xp_target: Literal["trainer", "pokemon"] = "trainer"
    level_pokemon_id: int | None = None
    # hunt: slug fixo, ou None com random_uncaught=True para sortear hunts com espécie não capturada
    hunt_slug: str | None = None
    random_uncaught: bool = False
    captures_to_finish: int = Field(default=1, ge=1, le=100)
    # Escolher o melhor pokemon ativo para cada hunt
    choose_pokemon: bool = True
    # A pior luta / o golpe mais forte do selvagem pode tirar no máximo 1/margem do HP
    survival_margin: float = Field(default=3.0, ge=1.0, le=10.0)
    # Hunt até `level_margin` níveis acima do pokemon (0 = nunca acima: Nv 18 não vai na hunt Nv 19)
    level_margin: int = Field(default=0, ge=0, le=1000)
    # Níveis extras liberados quando a vantagem de tipo é ×2,5 ou mais
    strong_type_bonus: int = Field(default=0, ge=0, le=1000)
    # Regiões permitidas (área da hunt no jogo)
    areas: list[str] = Field(default_factory=lambda: ["kanto", "orre"])
    min_level: int = Field(default=0, ge=0)
    max_level: int = Field(default=0, ge=0)  # 0 = sem teto
    # Tempo mínimo numa hunt antes de trocar por outra melhor (minutos)
    min_stay_min: int = Field(default=10, ge=1, le=240)
    # Só troca se a outra for pelo menos X% melhor
    switch_gain_pct: int = Field(default=10, ge=0, le=500)
    # Testar a 2ª melhor de vez em quando para medir de verdade
    explore: bool = True
    # Mortes por hora toleradas numa hunt (0 = qualquer desmaio descarta a hunt para aquele pokemon)
    max_faints_h: float = Field(default=0.0, ge=0.0)


class InstanceConfig(BaseModel):
    id: str
    name: str
    enabled: bool = False
    color: str = "#4f8cff"
    # Fase 0: grava o tráfego do WebSocket para estudar o protocolo (desligado por padrão:
    # a gravação guarda as ações da conta; ligue só quando precisar estudar uma mensagem).
    record_traffic: bool = False
    # Quantas mensagens de cada tipo guardar por sessão de gravação (o resto só é contado).
    record_max_per_type: int = 300
    # Limite de ações enviadas pelo bot (o servidor segura rajadas por conta).
    actions_per_second: float = 1.0
    actions_burst: int = 3
    # Chave geral: com False o bot só observa (painel e gravação), não envia nada.
    actions_enabled: bool = True
    stock: StockConfig = Field(default_factory=StockConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    automation: GameAutomationConfig = Field(default_factory=GameAutomationConfig)
    bonuses: BonusConfig = Field(default_factory=BonusConfig)
    mode: ModeConfig = Field(default_factory=ModeConfig)

    @property
    def xp_spending_enabled(self) -> bool:
        return self.mode.mode == "xp" and self.mode.spend_for_xp


class AppConfig(BaseModel):
    game_url: str = "https://pokeidle.io/app"
    # "chrome" usa o Google Chrome instalado; "chromium" usa o navegador do Playwright.
    browser_channel: Literal["chrome", "msedge", "chromium"] = "chrome"
    # API local de suporte (core/debug_api.py, docs/06-debug-api.md). Desligada: com true,
    # o app abre um servidor só em 127.0.0.1 e grava a senha dele em data/debug-api.json.
    debug_api: bool = False
    instances: list[InstanceConfig] = Field(default_factory=lambda: default_instances())
    # Preenchido por load() quando o arquivo estava quebrado (não vai para o disco).
    _load_problem: str | None = PrivateAttr(default=None)

    @property
    def load_problem(self) -> str | None:
        return self._load_problem

    @load_problem.setter
    def load_problem(self, value: str | None) -> None:
        self._load_problem = value

    def instance(self, instance_id: str) -> InstanceConfig:
        for inst in self.instances:
            if inst.id == instance_id:
                return inst
        raise KeyError(instance_id)

    def replace_instance(self, new: InstanceConfig) -> None:
        for i, inst in enumerate(self.instances):
            if inst.id == new.id:
                self.instances[i] = new
                return
        raise KeyError(new.id)

    # ---- persistência ----
    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        """Lê o config; se o arquivo estiver quebrado, guarda uma cópia e abre com o padrão.

        O motivo fica em `load_problem` para a interface avisar.
        """
        path = path or paths.CONFIG_FILE
        problem: str | None = None
        cfg: AppConfig | None = None
        if path.exists():
            try:
                cfg = cls.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:  # ValidationError é ValueError
                backup = path.with_name(f"{path.stem}.quebrado-{datetime.now():%Y%m%d-%H%M%S}{path.suffix}")
                try:
                    path.replace(backup)
                    where = f"o arquivo antigo foi guardado como {backup.name}"
                except OSError:
                    where = "não deu para guardar uma cópia do arquivo antigo"
                problem = f"{path.name} estava ilegível ({type(exc).__name__}); abri com a configuração padrão e {where}."
                log.warning(problem)
        cfg = cfg or cls()
        cfg._fill_missing_instances()
        cfg.load_problem = problem
        return cfg

    def save(self, path: Path | None = None) -> None:
        path = path or paths.CONFIG_FILE
        data = self.model_dump(mode="json")
        write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False))

    def _fill_missing_instances(self) -> None:
        existing = {i.id for i in self.instances}
        for inst in default_instances():
            if inst.id not in existing and len(self.instances) < MAX_INSTANCES:
                self.instances.append(inst)
        self.instances.sort(key=lambda i: i.id)


def default_instances() -> list[InstanceConfig]:
    return [
        InstanceConfig(
            id=f"conta{n}",
            name=f"Conta {n}",
            enabled=(n == 1),  # fase 1: só a primeira conta vem ligada
            color=INSTANCE_COLORS[n - 1],
        )
        for n in range(1, MAX_INSTANCES + 1)
    ]
