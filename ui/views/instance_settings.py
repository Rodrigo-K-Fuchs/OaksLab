"""Configuração de uma conta: Modo · Estoque · Captura · Automações do jogo · Bônus.

Edita uma cópia da configuração; só vale quando o usuário clica em Salvar.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QRadioButton, QScrollArea,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from core.config import InstanceConfig, StockRule, AdaptiveStockConfig
from game.catalog import CATEGORY_TITLES, DEFAULT_BALLS, MAX_PER_ORDER, ShopEntry
from ui.formatting import num
from ui.icons import IconProvider
from ui.views.mode_tab import ModeTab

CAPTURE_RULES = (
    "<b>Regras do jogo:</b> os Termos (seção 5, Automação) permitem automação, desde que siga as mesmas "
    "regras de quem joga na mão: sem explorar falhas, sem burlar limites e sem sobrecarregar o servidor. "
    "Por isso a captura fica dentro dos limites do próprio jogo: uma bola por corpo, no máximo um "
    "arremesso a cada tique, nada se a automação VIP do jogo já estiver ligada, e espera quando o jogo recusa."
)
ICON_PX = 32


def _spin(value: int, maximum: int, suffix: str = "", step: int = 1) -> QSpinBox:
    s = QSpinBox()
    s.setRange(0, maximum)
    s.setSingleStep(step)
    s.setGroupSeparatorShown(True)
    s.setValue(int(value))
    if suffix:
        s.setSuffix(suffix)
    s.setMinimumWidth(110)
    return s


def _note(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName("note")
    lab.setWordWrap(True)
    return lab


class _StockRow:
    def __init__(self, entry: ShopEntry, rule: StockRule | None, have: int) -> None:
        self.entry = entry
        self.have = have
        self.icon = QLabel()
        self.icon.setFixedSize(ICON_PX + 8, ICON_PX + 8)
        self.icon.setAlignment(Qt.AlignCenter)
        self.icon.setObjectName("itemIcon")
        self.name = QLabel(f"<b>{entry.name}</b><br><span style='color:#9ca3af'>"
                           f"{num(entry.price)} ouro/un · tenho {num(have)}</span>")
        self.active = QCheckBox("Ativa")
        self.active.setChecked(bool(rule and rule.enabled))
        self.below = _spin(rule.below if rule else 0, 999_999, step=50)
        self.target = _spin(rule.target if rule else 0, 999_999, step=100)
        self.cost = QLabel()
        self.cost.setObjectName("note")
        self.cost.setMinimumWidth(170)
        self.below.valueChanged.connect(self._below_changed)
        self.target.valueChanged.connect(self._refresh)
        self.active.toggled.connect(self._refresh)
        self._refresh()

    def _below_changed(self, v: int) -> None:
        if self.target.value() < v:
            self.target.setValue(v)
        self._refresh()

    def _refresh(self, *_):
        on = self.active.isChecked()
        for w in (self.below, self.target):
            w.setEnabled(on)
        target = max(self.target.value(), self.below.value())
        if not on:
            self.cost.setText("")
        elif self.have < self.below.value() and target > self.have:
            falta = target - self.have
            pedidos = -(-falta // MAX_PER_ORDER)
            extra = f" em {pedidos} compras" if pedidos > 1 else ""
            self.cost.setText(f"compra agora: {num(falta)} · ≈ {num(falta * self.entry.price)} ouro{extra}")
        else:
            self.cost.setText("estoque ok")

    def rule(self) -> StockRule | None:
        below, target = self.below.value(), max(self.target.value(), self.below.value())
        if not self.active.isChecked() and below == 0 and target == 0:
            return None
        return StockRule(kind=self.entry.kind, id=self.entry.id, enabled=self.active.isChecked(),
                         below=below, target=target)


class InstanceSettingsDialog(QDialog):
    def __init__(self, cfg: InstanceConfig, shop: list[ShopEntry], snapshot: dict | None,
                 icons: IconProvider, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Configurar · {cfg.name}")
        self.resize(1180, 780)
        self.cfg = cfg.model_copy(deep=True)
        self.result_cfg: InstanceConfig | None = None
        self.shop = shop
        self.snap = snapshot or {}
        self.icons = icons
        self._icon_slots: list[tuple[QLabel, str | None, str]] = []

        root = QVBoxLayout(self)
        tabs = QTabWidget()
        self.mode_tab = ModeTab(self.cfg.mode, self.snap)
        tabs.addTab(self.mode_tab, "Modo")
        tabs.addTab(self._stock_tab(), "Estoque")
        tabs.addTab(self._capture_tab(), "Captura")
        tabs.addTab(self._automation_tab(), "Automações do jogo")
        tabs.addTab(self._bonus_tab(), "Bônus")
        root.addWidget(tabs, 1)

        buttons = QDialogButtonBox()
        save = buttons.addButton("Salvar", QDialogButtonBox.AcceptRole)
        save.setObjectName("primary")
        buttons.addButton("Cancelar", QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        icons.ready.connect(self._icon_ready)
        self._paint_icons()

    # ------------------------------------------------------------------ ícones
    def _icon_label(self, entry: ShopEntry, px: int = ICON_PX, label: QLabel | None = None) -> QLabel:
        lab = label or QLabel()
        if label is None:
            lab.setFixedSize(px + 8, px + 8)
            lab.setAlignment(Qt.AlignCenter)
            lab.setObjectName("itemIcon")
        self._icon_slots.append((lab, entry.icon, entry.name[:1]))
        return lab

    def _paint_icons(self, only: str | None = None) -> None:
        for lab, path, letter in self._icon_slots:
            if only is not None and path != only:
                continue
            pm = self.icons.pixmap(path, ICON_PX)
            if pm is not None:
                lab.setPixmap(pm)
            elif not lab.text():
                lab.setText(letter)

    def _icon_ready(self, path: str) -> None:
        self._paint_icons(only=path)

    def _have(self, entry: ShopEntry) -> int:
        return int((self.snap.get("inventory") or {}).get(entry.key, 0) or 0)

    def _sync_adaptive_ranges(self, *_):
        f = self.adaptive_fields
        f["reorder_minutes"].setMaximum(min(240, f["coverage_minutes"].value() - 1))
        f["minimum_batch_minutes"].setMaximum(min(240, f["coverage_minutes"].value()))
        f["emergency_minutes"].setMaximum(min(60, f["reorder_minutes"].value()))

    # ------------------------------------------------------------------ Estoque
    def _stock_tab(self) -> QWidget:
        st = self.cfg.stock
        w = QWidget()
        lay = QVBoxLayout(w)
        self.stock_on = QCheckBox("Repor estoque automaticamente")
        self.stock_on.setChecked(st.enabled)
        lay.addWidget(self.stock_on)
        self.protect_gold = QCheckBox("Preservar também o saldo de ouro ao abrir a conta")
        self.protect_gold.setChecked(st.protect_starting_gold)
        self.protect_gold.setToolTip('Usa o maior valor entre a reserva fixa e o saldo ao abrir. '
                                    'Compras manuais podem deixar a reposição sem orçamento. '
                                    'Não se aplica ao investimento em Farm XP.')
        lay.addWidget(self.protect_gold)
        self.xp_spending = QCheckBox('Farm XP: permitir investimento em suprimentos até a reserva fixa')
        self.xp_spending.setChecked(self.cfg.mode.spend_for_xp)
        self.xp_spending.setToolTip('Só no modo Farm XP: permite reposição e captura sem exigir lucro. '
                                   'Respeita a reserva fixa, o teto por hora e as regras de estoque. '
                                   'Ao sair de Farm XP, as proteções salvas voltam a valer.')
        lay.addWidget(self.xp_spending)
        lay.addWidget(_note(
            "Quando a quantidade de um item fica abaixo do mínimo, o bot compra no Market do NPC "
            "até chegar no alvo. Cada compra tem no máximo 9.999 unidades; se faltar mais, ele faz outra."
        ))

        limits = QHBoxLayout()
        self.gold_reserve = _spin(st.gold_reserve, 2_000_000_000, " ouro", step=10_000)
        self.max_hour = _spin(st.max_spend_per_hour, 2_000_000_000, " ouro", step=10_000)
        limits.addWidget(QLabel("Nunca gastar abaixo de"))
        limits.addWidget(self.gold_reserve)
        limits.addSpacing(18)
        limits.addWidget(QLabel("Teto de gasto por hora"))
        limits.addWidget(self.max_hour)
        limits.addWidget(_note("(0 = sem teto)"))
        limits.addStretch(1)
        gold = self.snap.get("gold")
        if gold is not None:
            limits.addWidget(QLabel(f"Ouro agora: <b>{num(gold)}</b>"))
        lay.addLayout(limits)
        self.stock_budget_preview = _note('')
        lay.addWidget(self.stock_budget_preview)
        self.xp_spending.toggled.connect(self._refresh_stock_budget)
        self.protect_gold.toggled.connect(self._refresh_stock_budget)
        self.gold_reserve.valueChanged.connect(self._refresh_stock_budget)
        self.max_hour.valueChanged.connect(self._refresh_stock_budget)
        for button in self.mode_tab.mode_buttons.values():
            button.toggled.connect(self._refresh_stock_budget)
        self._refresh_stock_budget()

        self.adaptive_on = QGroupBox("Planejar a reposição pela duração dos suprimentos nesta hunt")
        self.adaptive_on.setCheckable(True)
        self.adaptive_on.setChecked(st.adaptive.enabled)
        coverage = QGridLayout(self.adaptive_on)
        self.adaptive_fields = {}
        fields = [("coverage_minutes", "Cobrir", 1440, " min"),
                  ("reorder_minutes", "Repor quando restarem", 240, " min"),
                  ("minimum_batch_minutes", "Lote mínimo", 240, " min"),
                  ("emergency_minutes", "Emergência abaixo de", 60, " min"),
                  ("cooldown_minutes", "Intervalo mínimo", 240, " min"),
                  ("safety_pct", "Margem extra", 200, "%")]
        for i, (key, label, maximum, suffix) in enumerate(fields):
            field = _spin(getattr(st.adaptive, key), maximum, suffix)
            field.setMinimum(5 if key == "coverage_minutes" else 0 if key in ("cooldown_minutes", "safety_pct") else 1)
            self.adaptive_fields[key] = field
            coverage.addWidget(QLabel(label), i // 3, (i % 3) * 2)
            coverage.addWidget(field, i // 3, (i % 3) * 2 + 1)
        self.adaptive_fields["coverage_minutes"].valueChanged.connect(self._sync_adaptive_ranges)
        self.adaptive_fields["reorder_minutes"].valueChanged.connect(self._sync_adaptive_ranges)
        self._sync_adaptive_ranges()
        coverage.addWidget(_note("Usa consumo confirmado desta hunt e Pokémon. Até medir, usa os limites manuais abaixo, "
            "esperando um lote útil. Com pouco estoque, permite uma reposição de emergência dentro do orçamento. "
            "Veja quantidades e duração previstas em Analisar hunt."), 2, 0, 1, 6)
        lay.addWidget(self.adaptive_on)

        box = QWidget()
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        self.stock_rows: list[_StockRow] = []
        row = 0
        for category in ("ball", "heal", "revive"):
            entries = [e for e in self.shop if e.category == category]
            if not entries:
                continue
            head = QLabel(CATEGORY_TITLES.get(category, category))
            head.setObjectName("sectionTitle")
            grid.addWidget(head, row, 0, 1, 8)
            row += 1
            for e in entries:
                r = _StockRow(e, st.rule(e.kind, e.id), self._have(e))
                self._icon_label(e, label=r.icon)
                self.stock_rows.append(r)
                grid.addWidget(r.icon, row, 0)
                grid.addWidget(r.name, row, 1)
                grid.addWidget(r.active, row, 2)
                grid.addWidget(QLabel("se tiver menos de"), row, 3)
                grid.addWidget(r.below, row, 4)
                grid.addWidget(QLabel("completar até"), row, 5)
                grid.addWidget(r.target, row, 6)
                grid.addWidget(r.cost, row, 7)
                row += 1
        grid.setColumnStretch(1, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(box)
        lay.addWidget(scroll, 1)
        if not self.snap.get("inventory"):
            lay.addWidget(_note("As quantidades aparecem quando a conta estiver online."))
        return w

    def _refresh_stock_budget(self, *_):
        xp = self.mode_tab.mode_buttons['xp'].isChecked() and self.xp_spending.isChecked()
        stock = self.snap.get('restock') or {}
        gold = self.snap.get('gold')
        opening = (self.snap.get('economy') or {}).get('start_gold')
        floor = self.gold_reserve.value()
        if self.protect_gold.isChecked() and not xp:
            floor = max(floor, opening if opening is not None else gold or 0)
        budget = max(0, gold - floor) if gold is not None else None
        if budget is not None and self.max_hour.value():
            budget = min(budget, max(0, self.max_hour.value() - stock.get('spent_last_hour', 0)))
        policy = 'Farm XP: investir para progredir' if xp else 'Proteção de ouro'
        self.stock_budget_preview.setText(f'{policy} · reserva efetiva {num(floor)} · '
                                          f'disponível para reposição {num(budget)} ouro (saldo ao abrir esta tela)')

    # ------------------------------------------------------------------ Captura
    def _capture_tab(self) -> QWidget:
        capture = self.cfg.capture
        status = {t["key"]: t["status"] for t in self.snap.get("tasks") or []}
        w = QWidget()
        lay = QVBoxLayout(w)
        self.capture_on = QCheckBox("Arremessar bolas nos corpos dos selvagens derrotados")
        self.capture_on.setObjectName("bigCheck")
        self.capture_on.setChecked(capture.enabled)
        lay.addWidget(self.capture_on)
        self.protect_profit = QCheckBox("Capturar só com loot suficiente para repor os consumíveis")
        self.protect_profit.setChecked(capture.protect_profit)
        self.protect_profit.setToolTip("Espera o loot cobrir o consumo confirmado, a próxima bola e mais duas poções. "
                                      "Se faltar preço ou houver desconexão, espera inspeção e reabertura. "
                                      "Não se aplica quando o investimento em Farm XP está ativo.")
        lay.addWidget(self.protect_profit)
        rules = _note(CAPTURE_RULES)
        rules.setTextFormat(Qt.RichText)
        lay.addWidget(rules)
        lay.addWidget(_note(
            "Uma bola por corpo, como o jogo permite (errou, o corpo some). Só usa bolas que já estão "
            "na mochila; para repor, crie uma regra na aba Estoque."
        ))
        if "capture" in status:
            s = QLabel(f"Agora: {status['capture']}")
            s.setObjectName("statusLine")
            lay.addWidget(s)

        targets = QGroupBox("Em quais corpos")
        tl = QVBoxLayout(targets)
        self.capture_missing = QRadioButton("Só as espécies que faltam na Pokédex")
        self.capture_all = QRadioButton("Todo pokemon que derrotar na hunt (também serve para caçar shiny)")
        self.capture_species = QRadioButton("Só as espécies que eu escolher")
        group = QButtonGroup(targets)
        for rb in (self.capture_missing, self.capture_all, self.capture_species):
            group.addButton(rb)
        {"all": self.capture_all, "species": self.capture_species}.get(
            capture.targets, self.capture_missing).setChecked(True)
        tl.addWidget(self.capture_missing)
        tl.addWidget(self.capture_all)
        tl.addWidget(_note(
            "O shiny é sorteado em cada arremesso (1 em 24.000), antes de saber se a bola pega; não dá para "
            "ver um shiny antes. Caçar shiny é arremessar em todo corpo: numa hunt rápida são ~1.000 bolas por hora."
        ))
        tl.addWidget(self.capture_species)

        self.species_box = QWidget()
        sp = QVBoxLayout(self.species_box)
        sp.setContentsMargins(24, 2, 0, 0)
        species = self.snap.get("species") or []
        listed = {int(s["id"]) for s in species}
        self._hidden_species = [i for i in capture.species_ids if i not in listed]
        self.species_filter = QLineEdit()
        self.species_filter.setPlaceholderText("Filtrar espécies…")
        self.species_filter.setClearButtonEnabled(True)
        self.species_list = QListWidget()
        self.species_list.setMinimumHeight(160)
        for s in sorted(species, key=lambda s: str(s.get("nome") or "").casefold()):
            text = str(s.get("nome") or f"#{s['id']}") + ("   · já capturado" if s.get("caught") else "")
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, int(s["id"]))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if int(s["id"]) in capture.species_ids else Qt.Unchecked)
            self.species_list.addItem(item)
        self.species_filter.textChanged.connect(self._filter_species)
        sp.addWidget(self.species_filter)
        sp.addWidget(self.species_list, 1)
        if not species:
            sp.addWidget(_note("A lista de espécies aparece quando a conta estiver online."))
        if self._hidden_species:
            sp.addWidget(_note(f"Mais {len(self._hidden_species)} espécie(s) escolhida(s) antes "
                               "que não estão na lista agora continuam valendo."))
        self.species_until = QCheckBox("Parar numa espécie escolhida quando ela chegar no limite abaixo")
        self.species_until.setChecked(capture.species_until_count)
        sp.addWidget(self.species_until)
        tl.addWidget(self.species_box, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("Limite: até ter"))
        self.capture_until = _spin(capture.until_count, 999, " captura(s)")
        self.capture_until.setMinimum(1)
        row.addWidget(self.capture_until)
        row.addWidget(QLabel("de cada espécie"))
        row.addStretch(1)
        tl.addLayout(row)
        tl.addWidget(_note("No modo Hunt vale o maior entre este número e as capturas para concluir a hunt."))
        lay.addWidget(targets, 1)

        balls_box = QGroupBox("Bolas")
        bl = QVBoxLayout(balls_box)
        self.capture_ball_checks: dict[int, QCheckBox] = {}
        inv = self.snap.get("inventory") or {}
        balls = [entry for entry in self.shop if entry.category == "ball"]
        if not balls:
            bl.addWidget(_note("O catálogo de bolas aparece quando a conta estiver online."))
        for entry in balls:
            have = inv.get(f"ball:{entry.id}")
            cb = QCheckBox(f"{entry.name} · {num(entry.price)} ouro na loja"
                           + (f" · tenho {num(have)}" if have is not None else ""))
            cb.setChecked(entry.id in capture.ball_ids)
            self.capture_ball_checks[entry.id] = cb
            bl.addWidget(cb)
        names = {int(b["id"]): b["nome"] for b in DEFAULT_BALLS}
        names[5] = "Beast Ball"
        for key, qty in sorted(inv.items()):   # bolas que a conta tem e o Market não vende
            if not (key.startswith("ball:") and key[5:].isdigit() and qty):
                continue
            bid = int(key[5:])
            if bid in self.capture_ball_checks:
                continue
            cb = QCheckBox(f"{names.get(bid, f'Bola #{bid}')} · fora da loja · tenho {num(qty)}")
            cb.setChecked(bid in capture.ball_ids)
            self.capture_ball_checks[bid] = cb
            bl.addWidget(cb)
        prefer_row = QHBoxLayout()
        prefer_row.addWidget(QLabel("Com mais de uma marcada, usar primeiro:"))
        self.capture_prefer = QComboBox()
        self.capture_prefer.addItem("a mais forte (mais chance por corpo)", "strong")
        self.capture_prefer.addItem("a mais barata", "cheap")
        self.capture_prefer.setCurrentIndex(0 if capture.prefer == "strong" else 1)
        prefer_row.addWidget(self.capture_prefer)
        prefer_row.addStretch(1)
        bl.addLayout(prefer_row)
        bl.addWidget(_note(
            "Chance num corpo (espécie do meio da cadeia): Poke 0,30% · Great 0,59% · Super 0,88% · Ultra 1,17%. "
            "Se a preferida acabar, usa a próxima marcada."
        ))
        lay.addWidget(balls_box)

        def refresh(*_):
            on = self.capture_on.isChecked()
            targets.setEnabled(on)
            balls_box.setEnabled(on)
            self.species_box.setEnabled(self.capture_species.isChecked())
            self.capture_until.setEnabled(self.capture_missing.isChecked() or (
                self.capture_species.isChecked() and self.species_until.isChecked()))
        for signal in (self.capture_on.toggled, self.capture_missing.toggled, self.capture_all.toggled,
                       self.capture_species.toggled, self.species_until.toggled):
            signal.connect(refresh)
        refresh()
        return w

    def _filter_species(self, text: str) -> None:
        needle = text.strip().casefold()
        for i in range(self.species_list.count()):
            item = self.species_list.item(i)
            item.setHidden(bool(needle) and needle not in item.text().casefold())

    def _capture_values(self) -> dict:
        """O que a aba Captura salva (sem tocar em self.cfg até tudo estar válido)."""
        cur = self.cfg.capture
        if self.capture_all.isChecked():
            targets = "all"
        elif self.capture_species.isChecked():
            targets = "species"
        else:
            targets = "missing"
        species = [self.species_list.item(i).data(Qt.UserRole) for i in range(self.species_list.count())
                   if self.species_list.item(i).checkState() == Qt.Checked]
        ball_ids = list(cur.ball_ids)
        if self.capture_ball_checks:   # offline o catálogo não aparece: mantém as bolas escolhidas
            ball_ids = [i for i, cb in self.capture_ball_checks.items() if cb.isChecked()]
            ball_ids += [i for i in cur.ball_ids if i not in self.capture_ball_checks]  # fora da lista agora
        return {
            "enabled": self.capture_on.isChecked(),
            "protect_profit": self.protect_profit.isChecked(),
            "targets": targets,
            "until_count": self.capture_until.value(),
            "species_ids": sorted({int(i) for i in species} | set(self._hidden_species)),
            "species_until_count": self.species_until.isChecked(),
            "ball_ids": ball_ids,
            "prefer": self.capture_prefer.currentData() or "strong",
        }

    @staticmethod
    def _capture_problem(v: dict) -> str | None:
        if not v["enabled"]:
            return None
        if not v["ball_ids"]:
            return "Marque pelo menos uma bola para a captura."
        if v["targets"] == "species" and not v["species_ids"]:
            return "Escolha pelo menos uma espécie (ou mude para outra opção)."
        return None

    # ------------------------------------------------------------------ Automações
    def _automation_tab(self) -> QWidget:
        a = self.cfg.automation
        w = QWidget()
        lay = QVBoxLayout(w)
        self.auto_manage = QCheckBox("O bot mantém estas automações no jogo")
        self.auto_manage.setChecked(a.manage)
        lay.addWidget(self.auto_manage)
        lay.addWidget(_note(
            "As automações rodam no servidor do jogo (o mesmo menu de automações do jogo). "
            "Com esta opção desligada o bot não mexe nelas. Ligada, ele só envia quando o jogo estiver diferente do que está aqui."
        ))
        game_now = QHBoxLayout()
        self.game_auto_label = QLabel(self._game_automation_text())
        self.game_auto_label.setObjectName("note")
        self.game_auto_label.setWordWrap(True)
        copy_btn = QPushButton("Copiar o que está no jogo")
        copy_btn.setEnabled(bool(self.snap.get("automation")))
        copy_btn.clicked.connect(self._copy_game_automation)
        game_now.addWidget(self.game_auto_label, 1)
        game_now.addWidget(copy_btn)
        lay.addLayout(game_now)

        self.auto_box = QWidget()
        box = QVBoxLayout(self.auto_box)
        box.setContentsMargins(0, 8, 0, 0)

        hp_row = QHBoxLayout()
        self.auto_potion = QCheckBox("Usar poção quando o HP do pokemon ficar abaixo de")
        self.auto_potion.setChecked(a.auto_potion)
        self.hp = _spin(round(a.hp_threshold * 100), 95, " %", step=5)
        self.hp.setMinimum(5)
        hp_row.addWidget(self.auto_potion)
        hp_row.addWidget(self.hp)
        hp_row.addStretch(1)
        box.addLayout(hp_row)
        self.potion_checks = self._id_checks(box, "heal", a.potion_ids)

        self.auto_revive = QCheckBox("Usar revive quando um pokemon desmaiar")
        self.auto_revive.setChecked(a.auto_revive)
        box.addSpacing(10)
        box.addWidget(self.auto_revive)
        self.revive_checks = self._id_checks(box, "revive", a.revive_ids)

        self.auto_return = QCheckBox("Voltar para a hunt sozinho depois do Centro")
        self.auto_return.setChecked(a.auto_return_hunt)
        box.addSpacing(10)
        box.addWidget(self.auto_return)
        lay.addWidget(self.auto_box)
        lay.addStretch(1)

        self.auto_manage.toggled.connect(self.auto_box.setEnabled)
        self.auto_box.setEnabled(a.manage)
        return w

    def _id_checks(self, parent_layout: QVBoxLayout, category: str, selected: list[int]) -> dict[int, QCheckBox]:
        grid = QGridLayout()
        grid.setContentsMargins(24, 2, 0, 0)
        checks: dict[int, QCheckBox] = {}
        for i, e in enumerate(x for x in self.shop if x.category == category):
            icon = self._icon_label(e, 24)
            cb = QCheckBox(e.name)
            cb.setChecked(e.id in selected)
            checks[e.id] = cb
            cell = QHBoxLayout()
            cell.addWidget(icon)
            cell.addWidget(cb)
            cell.addStretch(1)
            grid.addLayout(cell, i // 3, i % 3)
        parent_layout.addLayout(grid)
        return checks

    def _game_automation_text(self) -> str:
        g = self.snap.get("automation")
        if not g:
            return "No jogo agora: aparece quando a conta estiver online."
        names = {e.id: e.name for e in self.shop}
        names.update({int(k): v for k, v in (g.get("nomes") or {}).items()})
        pots = ", ".join(names.get(i, f"#{i}") for i in g.get("potionIds") or []) or "nenhuma"
        revs = ", ".join(names.get(i, f"#{i}") for i in g.get("reviveIds") or []) or "nenhum"
        hp = round((g.get("hpLimiar") or 0) * 100)
        return (
            f"No jogo agora: poção {'ligada' if g.get('autoPotion') else 'desligada'} abaixo de {hp}% ({pots}) · "
            f"revive {'ligado' if g.get('autoRevive') else 'desligado'} ({revs}) · "
            f"volta para a hunt: {'sim' if g.get('autoVoltarHunt') else 'não'}"
        )

    def _copy_game_automation(self) -> None:
        g = self.snap.get("automation") or {}
        self.auto_potion.setChecked(bool(g.get("autoPotion")))
        self.hp.setValue(max(5, round((g.get("hpLimiar") or 0.3) * 100)))
        for i, cb in self.potion_checks.items():
            cb.setChecked(i in (g.get("potionIds") or []))
        self.auto_revive.setChecked(bool(g.get("autoRevive")))
        for i, cb in self.revive_checks.items():
            cb.setChecked(i in (g.get("reviveIds") or []))
        self.auto_return.setChecked(bool(g.get("autoVoltarHunt")))

    # ------------------------------------------------------------------ Bônus
    def _bonus_tab(self) -> QWidget:
        b = self.cfg.bonuses
        status = {t["key"]: t["status"] for t in self.snap.get("tasks") or []}
        w = QWidget()
        lay = QVBoxLayout(w)

        def option(title: str, text: str, checked: bool, key: str) -> QCheckBox:
            cb = QCheckBox(title)
            cb.setObjectName("bigCheck")
            cb.setChecked(checked)
            lay.addWidget(cb)
            lay.addWidget(_note(text))
            if key in status:
                s = QLabel(f"Agora: {status[key]}")
                s.setObjectName("statusLine")
                lay.addWidget(s)
            lay.addSpacing(10)
            return cb

        self.b_passe = option(
            "Passe de Batalha", "Resgata o prêmio do dia (a partir do Nv 10). O dia vira às 00:00 de Brasília.",
            b.passe, "passe")
        self.b_prey = option(
            "Prey (roletada grátis)",
            "Faz a roletada grátis do dia e escolhe a espécie: primeiro uma da hunt atual; senão a da hunt de "
            "nível mais alto que o seu time já aguenta. O Prey vira às 18:00 de Brasília. Roletadas pagas: nunca.",
            b.prey_free, "prey")
        self.b_incubator = option(
            "Chocadeira", "Coloca os ovos da mochila nas chocadeiras livres (Shiny Egg primeiro, depois P4, P3, P2). "
                          "O ovo choca sozinho.",
            b.incubator, "incubator")
        lay.addWidget(_note(
            "Fora do bot de propósito: tudo que usa diamante ou Gemas, bônus de Twitch/Kick, Discord e votos em sites "
            "externos, e as roletadas pagas do Prey."
        ))
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------ salvar
    def _save(self) -> None:
        c = self.cfg
        problem = self.mode_tab.validation_error()
        if problem:
            QMessageBox.warning(self, "Modo", problem)
            return
        capture = self._capture_values()
        problem = self._capture_problem(capture)
        if problem:
            QMessageBox.warning(self, "Captura", problem)
            return
        self.mode_tab.apply(c.mode)
        c.mode.spend_for_xp = self.xp_spending.isChecked()
        c.stock.enabled = self.stock_on.isChecked()
        c.stock.adaptive = AdaptiveStockConfig(enabled=self.adaptive_on.isChecked(),
            **{key: field.value() for key, field in self.adaptive_fields.items()})
        c.stock.gold_reserve = self.gold_reserve.value()
        c.stock.protect_starting_gold = self.protect_gold.isChecked()
        c.stock.max_spend_per_hour = self.max_hour.value()
        c.stock.rules = [r for r in (row.rule() for row in self.stock_rows) if r is not None]

        c.capture = c.capture.model_validate(capture)

        a = c.automation
        a.manage = self.auto_manage.isChecked()
        a.auto_potion = self.auto_potion.isChecked()
        a.hp_threshold = self.hp.value() / 100
        a.potion_ids = [i for i, cb in self.potion_checks.items() if cb.isChecked()]
        a.auto_revive = self.auto_revive.isChecked()
        a.revive_ids = [i for i, cb in self.revive_checks.items() if cb.isChecked()]
        a.auto_return_hunt = self.auto_return.isChecked()

        c.bonuses.passe = self.b_passe.isChecked()
        c.bonuses.prey_free = self.b_prey.isChecked()
        c.bonuses.incubator = self.b_incubator.isChecked()

        self.result_cfg = InstanceConfig.model_validate(c.model_dump())
        self.accept()
