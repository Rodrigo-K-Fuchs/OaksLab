// Observation only. Never records DOM text, input values, key names, URLs or account data.
(() => {
  if (window !== window.top || window.__oaksStudyInstalled) return;
  Object.defineProperty(window, '__oaksStudyInstalled', {value: true});
  const rules = [
    ['#caidos-lista .caido, #time .poke-linha, .marcador[data-slug], .ml-linha[data-slug]', 'new_target'],
    ['.menu-topo [data-modal], #modal-fechar, #caidos-bolas .caidos-bola, .mk-cat', 'menu'],
    ['#ps-resgatar, #ir-centro, #centro-curar, .pry-girar, .pry-c-pk, .chc-por, .mk-pal-comprar', 'new_target'],
    ['#auto-potion, #auto-revive, #auto-voltar-hunt, .auto-chip, .auto-limiar-barra', 'new_target'],
    ['#confirmar:has(.pry-esc) #confirmar-sim', 'result'],
  ];
  const emit = (kind, data) => {
    try { Promise.resolve(window.__oaksStudy?.(kind, data)).catch(() => {}); } catch {}
  };
  const visible = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (!el.isConnected || el.disabled || r.width <= 0 || r.height <= 0 ||
        s.visibility !== 'visible' || s.display === 'none' || Number(s.opacity) === 0) return false;
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    return !!hit && (el === hit || el.contains(hit));
  };
  let ready = new WeakMap(), lastScan = -Infinity, lastNode = null, lastDown = null;
  let pointer = null, motionStart = null, motionEnd = null, lastClick = null;
  let down = null;
  const metadata = () => emit('metadata', {webdriver: navigator.webdriver,
    visibility: document.visibilityState, width: innerWidth, height: innerHeight});
  document.addEventListener('visibilitychange', () => {
    ready = new WeakMap(); down = null; motionStart = null; motionEnd = null;
    lastDown = null; lastNode = null; lastClick = null;
    emit('behavior', {event: 'visibility', visible: !document.hidden});
    metadata();
  });
  const scan = now => {
    if (!document.hidden && now - lastScan >= 50) {
      lastScan = now;
      for (const [selector] of rules) for (const el of document.querySelectorAll(selector)) {
        if (visible(el)) { if (!ready.has(el)) ready.set(el, now); }
        else ready.delete(el);
      }
    }
    requestAnimationFrame(scan);
  };
  const match = target => {
    if (!(target instanceof Element)) return null;
    for (const [selector, kind] of rules) {
      const el = target.closest(selector);
      if (el) return {el, kind};
    }
    return null;
  };
  document.addEventListener('pointermove', ev => {
    const now = performance.now();
    pointer = {x: ev.clientX, y: ev.clientY};
    if (motionStart === null) motionStart = now;
    motionEnd = now;
  }, {passive: true});
  document.addEventListener('pointerdown', ev => {
    const m = match(ev.target);
    if (!m || ev.button !== 0 || document.hidden || !visible(m.el)) return;
    const now = performance.now(), r = m.el.getBoundingClientRect();
    down = {node: m.el, at: now, row: {event: 'sample',
      action_type: m.kind === 'new_target' && lastNode === m.el ? 'repeat' : m.kind,
      visible: true, x: (ev.clientX - r.x) / r.width, y: (ev.clientY - r.y) / r.height,
      ...(ready.has(m.el) ? {reaction_ms: now - ready.get(m.el)} : {}),
      ...(lastDown !== null ? {interval_ms: now - lastDown} : {}),
      ...(motionStart !== null ? {movement_ms: motionEnd - motionStart} : {}),
      ...(lastClick ? {distance_px: Math.hypot(ev.clientX-lastClick.x, ev.clientY-lastClick.y)} : {}),
    }};
    lastNode = m.el; lastDown = now; lastClick = {x: ev.clientX, y: ev.clientY};
    motionStart = null; motionEnd = null;
    emit('metadata', {trusted_input: ev.isTrusted});
  }, true);
  document.addEventListener('pointerup', () => {
    if (!down) return;
    emit('behavior', {...down.row, hold_ms: performance.now() - down.at});
    ready.set(down.node, performance.now()); down = null;
  }, true);
  const keys = new Map();
  document.addEventListener('keydown', ev => {
    const m = match(ev.target);
    if (!m || ev.repeat || document.hidden) return;
    // Key identity lives only in memory to match its release; it is never emitted.
    keys.set(ev.code, {at: performance.now(), kind: m.kind});
  }, true);
  document.addEventListener('keyup', ev => {
    const k = keys.get(ev.code); keys.delete(ev.code);
    if (k) emit('behavior', {event: 'key', action_type: k.kind,
      hold_ms: performance.now() - k.at, visible: !document.hidden});
  }, true);
  metadata(); requestAnimationFrame(scan);
})();
