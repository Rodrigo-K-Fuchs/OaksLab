"""Shared, plain-language economics readout for the Deck and account cards."""
from ui.formatting import num


def restock_text(snapshot: dict) -> str:
    stock = snapshot.get("restock") or {}
    if not stock.get("enabled"):
        return ""
    if stock.get("budget_blocked"):
        return "REPOSIÇÃO BLOQUEADA · " + stock.get("plan_note", stock.get("status", "sem orçamento"))
    if stock.get("policy") == "xp_investment":
        return (f"Farm XP · investimento permitido · reserva {num(stock.get('gold_reserve'))} · "
                f"disponível para suprimentos {num(stock.get('budget'))} ouro")
    return ""


def economy_text(snapshot: dict) -> str:
    stock_line = restock_text(snapshot)
    warning = stock_line + "\n" if stock_line else ""
    e = snapshot.get("economy") or {}
    if e.get("start_gold") is None:
        return warning + "Economia: aguardando o saldo da conta"
    profit = num(e.get("operating_profit")) if not e.get("unpriced_uses") else "indeterminado"
    return (warning + f"Capturas {num(e.get('captures'))}/{num(e.get('balls_used'))} arremessos · "
            f"Loot {num(e.get('gross_gold'))} · Compras {num(e.get('purchase_gold'))} · "
            f"Consumo est. {num(e.get('consumable_gold'))} · Lucro est. {profit} · "
            f"Δ saldo {num(e.get('cash_change'))}")


def economy_detail(snapshot: dict) -> str:
    e = snapshot.get("economy") or {}
    stock = snapshot.get("restock") or {}
    lines = [
        "Valores em ouro, desde a abertura desta conta.",
        "Lucro estimado = loot − valor de reposição das bolas, poções e revives usados.",
        "Compras aumentam o estoque: não são descontadas de novo do lucro estimado.",
        "Δ saldo é a mudança real no ouro; inclui compras, vendas, prêmios e outros movimentos.",
        f"Bolas: {num(e.get('balls_used'))} / {num(e.get('ball_gold'))} ouro · "
        f"Poções: {num(e.get('potions_used'))} / {num(e.get('potion_gold'))} ouro · "
        f"Revives: {num(e.get('revives_used'))} / {num(e.get('revive_gold'))} ouro",
        f"Lucro est./h online: {num(e.get('profit_per_hour'))} · "
        f"Ouro em bolas/captura: {num(e.get('ball_gold_per_capture'))}",
        f"Usos sem preço/ID: {num(e.get('unpriced_uses'))} · "
        f"Compras sem custo informado: {num(e.get('unknown_purchases'))} · "
        f"Interrupções de observação: {num(e.get('observation_gaps'))}",
        "Após desconexão, eventos ausentes não podem ser reconstruídos pelo saldo.",
        f"Reserva: {num(stock.get('gold_reserve'))} · "
        f"Gasto reservado/confirmado na última hora: {num(stock.get('spent_last_hour'))} · "
        f"Disponível para reposição: {num(stock.get('budget'))}",
    ]
    if stock.get("policy") == "xp_investment":
        lines.append("Farm XP permite investir em suprimentos até a reserva fixa e o teto por hora; "
                     "não exige lucro nem preserva o saldo de abertura.")
    elif stock.get("protect_starting_gold"):
        lines.append(f"Saldo de abertura protegido. Reserva configurada: {num(stock.get('configured_gold_reserve'))}; "
                     f"reserva efetiva: {num(stock.get('gold_reserve'))}.")
    lines.append("Diagnóstico automático: data/measure/<conta>.session.json, atualizado a cada 5 s.")
    for rule in stock.get("rules") or []:
        lines.append(f"{rule['name']}: {rule['have']} em estoque; abaixo de {rule['below']} → {rule['target']}")
    return "\n".join(lines)
