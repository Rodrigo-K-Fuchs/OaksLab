"""Shared live hunt verdict and supply-coverage view for Deck and Bot cards."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ui.formatting import num
from ui.economy import restock_text

COLORS = {'worth': '#5ee0a0', 'loss': '#ff8096', 'risk': '#ff8096', 'thin': '#ffd080',
          'measuring': '#c1b5ff', 'unknown': '#ffd080', 'stale': '#a5a9b5'}


def hunt_verdict(snapshot, current):
    if ((snapshot.get('restock') or {}).get('policy') == 'xp_investment'
            and current.get('verdict') == 'loss'):
        return 'Investindo em XP', '#ffd080'
    return current.get('verdict_label', 'Aguardando uma hunt observada'), COLORS.get(current.get('verdict'), '#c1b5ff')


def minutes(value):
    if value is None:
        return '—'
    return (f'{value / 60:.1f} h' if value >= 60 else f'{value:.0f} min').replace('.', ',')


def plain_label(text='', *, wrap=False):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(wrap)
    return label


def table(columns):
    view = QTableWidget(0, len(columns))
    view.setHorizontalHeaderLabels(columns)
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setAlternatingRowColors(True)
    view.setShowGrid(False)
    view.verticalHeader().setVisible(False)
    view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    view.horizontalHeader().setStretchLastSection(True)
    view.setMinimumHeight(150)
    return view


class HuntProfitWidget(QWidget):
    def __init__(self, snapshot=None, parent=None):
        super().__init__(parent)
        self.setObjectName('huntProfit')
        self.setStyleSheet('''QWidget#huntProfit {background:#14151d; color:#e6e8ef;}
            QFrame#huntMetric {background:#222431; border:1px solid #34364a; border-radius:8px;}
            QTableWidget {background:#1b1d28; alternate-background-color:#222431; color:#e6e8ef;
                border:1px solid #34364a; border-radius:5px; selection-background-color:#42396b;}
            QHeaderView::section {background:#282b3b; color:#cfd2e2; border:0; padding:7px;}
            QWidget#huntProfit QLabel {background:transparent;}
            QTableWidget::item {padding:4px 8px;}
            QLabel#huntMuted {color:#aeb2c5;}
        ''')
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)
        self.title = plain_label('Rentabilidade da hunt')
        self.title.setStyleSheet('font-size:21px; font-weight:600;')
        root.addWidget(self.title)
        self.verdict = plain_label(wrap=True)
        self.verdict.setStyleSheet('font-size:17px; font-weight:600;')
        root.addWidget(self.verdict)
        self.evidence = plain_label(wrap=True)
        self.evidence.setObjectName('huntMuted')
        root.addWidget(self.evidence)
        metrics = QHBoxLayout()
        self.values = {}
        for key, caption in [('gold_h', 'Loot / hora'), ('cost_h', 'Consumíveis / hora'),
                             ('net_gold_h', 'Lucro estimado / hora'), ('projection', 'Projeção do período')]:
            frame = QFrame()
            frame.setObjectName('huntMetric')
            box = QVBoxLayout(frame)
            value = plain_label('—')
            value.setStyleSheet('font-size:24px; font-weight:600;')
            label = plain_label(caption)
            label.setObjectName('huntMuted')
            box.addWidget(value)
            box.addWidget(label)
            self.values[key] = value
            metrics.addWidget(frame, 1)
        root.addLayout(metrics)
        self.costs = plain_label(wrap=True)
        root.addWidget(self.costs)
        root.addWidget(plain_label('Suprimentos e próxima reposição'))
        self.stock_note = plain_label(wrap=True)
        self.stock_note.setObjectName('huntMuted')
        root.addWidget(self.stock_note)
        self.supplies = table(['Item', 'Tenho', 'Uso / h', 'Dura aprox.', 'Repor abaixo', 'Alvo',
                               'Próximo lote', 'Custo', 'Base'])
        root.addWidget(self.supplies, 1)
        self.budget = plain_label(wrap=True)
        root.addWidget(self.budget)
        root.addWidget(plain_label('Hunts observadas · cada Pokémon e configuração têm sua própria amostra'))
        self.history = table(['Hunt', 'Pokémon', 'Captura', 'Avaliação', 'Loot / h', 'Consumo / h',
                              'Líquido / h', 'Capturas / bolas', 'Amostra'])
        root.addWidget(self.history, 1)
        footer = plain_label('Lucro = loot − bolas − poções − revives. Compras repõem estoque e não são descontadas '
                             'duas vezes. Pokémon capturados não têm valor de revenda atribuído. Projeções não garantem ganhos.', wrap=True)
        footer.setObjectName('huntMuted')
        root.addWidget(footer)
        self.set_snapshot(snapshot or {})

    @staticmethod
    def fill(view, rows):
        view.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                view.setItem(i, j, item)

    def set_snapshot(self, snapshot):
        info = snapshot.get('hunt_economy') or {}
        current = info.get('current') or {}
        stock = snapshot.get('restock') or {}
        adaptive = stock.get('adaptive') or {}
        horizon = adaptive.get('coverage_minutes', 60)
        suffix = '' if info.get('observing') else ' · última observação'
        self.title.setText((f"{current['name']} · {current['pokemon_name']} Nv {current['level']}{suffix}"
                            if current else 'Rentabilidade da hunt'))
        label, color = hunt_verdict(snapshot, current)
        self.verdict.setText(label)
        self.verdict.setStyleSheet(f'color:{color}; font-size:17px; font-weight:600;')
        self.evidence.setText((f"{minutes(current.get('seconds', 0) / 60)} medidos · {num(current.get('kills'))} abates · "
                              f"{current.get('reason', '')}" if current else
                              'Abra a conta para medir. O saldo geral da sessão não é usado como prova de lucro de outra hunt.'))
        for key in ('gold_h', 'cost_h', 'net_gold_h'):
            self.values[key].setText(num(current.get(key)))
        net = current.get('net_gold_h')
        self.values['projection'].setText(f"{num(net * horizon / 60 if net is not None else None)} / {horizon} min")
        self.values['net_gold_h'].setStyleSheet(f'color:{color}; font-size:24px; font-weight:600;')
        self.costs.setText(f"Bolas: {num(current.get('ball_cost_h'))} ouro/h · Cura e revives: "
                           f"{num(current.get('healing_cost_h'))} ouro/h · Capturas: {num(current.get('captures'))}/"
                           f"{num(current.get('balls_used'))} · Ouro em bolas/captura: {num(current.get('gold_per_capture'))}")
        self.stock_note.setText((f"Adaptativo: cobrir {horizon} min · repor com {adaptive.get('reorder_minutes', 15)} min · "
                                f"margem de consumo {adaptive.get('safety_pct', 25)}% · lote mínimo "
                                f"{adaptive.get('minimum_batch_minutes', 15)} min" if adaptive.get('enabled') else
                                'Reposição por quantidades fixas. Ative a cobertura por hunt em Configurar → Estoque.'))
        rows = []
        for r in stock.get('rules') or []:
            source = {'measured': 'Medido nesta hunt', 'manual_until_measured': 'Manual até medir', 'manual': 'Manual'}.get(r.get('source'), 'Manual')
            if r.get('emergency'):
                source += ' · urgente'
            rows.append([r['name'], num(r['have']), num(r.get('rate_h')), minutes(r.get('coverage_minutes')),
                         num(r['below']), num(r['target']), num(r.get('next_qty', 0)), num(r.get('next_cost', 0)), source])
        self.fill(self.supplies, rows)
        self.budget.setText(f"Disponível: {num(stock.get('budget'))} ouro · Reserva: {num(stock.get('gold_reserve'))} · "
                            f"{stock.get('plan_note', stock.get('status', 'aguardando o jogo'))}" +
                            ('\n' + restock_text(snapshot) if stock.get('policy') == 'xp_investment' else ''))
        profiles = info.get('profiles') or []
        self.fill(self.history, [[r['name'], f"{r['pokemon_name']} Nv {r['level']}", r['capture_mode'],
            r['verdict_label'], num(r['gold_h']), num(r['cost_h']), num(r['net_gold_h']),
            f"{r['captures']}/{r['balls_used']}", f"{minutes(r['seconds'] / 60)} · {r['kills']} abates"] for r in profiles])
        for i, r in enumerate(profiles):
            self.history.item(i, 3).setForeground(QColor(COLORS.get(r['verdict'], '#c1b5ff')))
            self.history.item(i, 3).setToolTip(r['reason'])


class HuntSummary(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._snapshot = {}
        self._dialog = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        self.text = plain_label('Hunt: aguardando medição', wrap=True)
        self.button = QPushButton('Analisar hunt')
        self.button.setToolTip('Ver lucro, custos, cobertura dos suprimentos e comparar hunts observadas')
        self.button.clicked.connect(self.open)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.button)

    def set_snapshot(self, snapshot):
        self._snapshot = snapshot
        current = (snapshot.get('hunt_economy') or {}).get('current') or {}
        label, color = hunt_verdict(snapshot, current)
        self.text.setText((f"Hunt: {label} · {num(current['net_gold_h'])} ouro líquido/h · "
                           f"{minutes(current['seconds'] / 60)} medidos" if current else 'Hunt: aguardando medição'))
        self.text.setStyleSheet(f"color:{color};")
        if self._dialog is not None and self._dialog.isVisible():
            self._panel.set_snapshot(snapshot)

    def open(self):
        if self._dialog is None:
            self._dialog = QDialog(self.window())
            self._dialog.setWindowTitle('Hunt · lucro e suprimentos')
            self._dialog.resize(1220, 820)
            layout = QVBoxLayout(self._dialog)
            layout.setContentsMargins(0, 0, 0, 0)
            self._panel = HuntProfitWidget(parent=self._dialog)
            layout.addWidget(self._panel)
        self._panel.set_snapshot(self._snapshot)
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
