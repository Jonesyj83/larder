// Shared bits for every page.
const BASE = window.BASE_PATH || '';
const STORE_NAMES = {woolworths: 'Woolworths', coles: 'Coles', aldi: 'Aldi', iga: 'IGA'};
const STORE_COLOURS = {woolworths: 'var(--store-woolworths)', coles: 'var(--store-coles)', aldi: 'var(--store-aldi)', iga: 'var(--store-iga)'};

async function api(path, options = {}) {
  const opts = {...options, headers: {'X-Requested-With': 'fetch', ...(options.headers || {})}};
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(BASE + '/api' + path, opts);
  if (res.status === 401 && !path.startsWith('/login')) { location.href = BASE + '/login'; throw new Error('Not logged in'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || 'Something went wrong');
  return data;
}

function money(v) { return v == null ? '–' : '$' + Number(v).toFixed(2); }
function storeName(s) { return STORE_NAMES[s] || s || 'Unknown store'; }
function nice(d) { if (!d) return ''; const [y, m, day] = d.slice(0, 10).split('-'); return `${day}/${m}/${y}`; }

document.addEventListener('alpine:init', () => {
  Alpine.store('toast', {
    msg: '', bad: false, timer: null,
    show(msg, bad = false) { this.msg = msg; this.bad = bad; clearTimeout(this.timer); this.timer = setTimeout(() => this.msg = '', bad ? 6000 : 3000); },
  });
});
function toast(msg, bad = false) { Alpine.store('toast').show(msg, bad); }
async function attempt(fn) { try { return await fn(); } catch (e) { toast(e.message, true); } }

// Price history: one line per store, open circles on specials that aren't
// really cheaper than usual, and white dots for what you actually paid.
function drawChart(svg, history) {
  svg.replaceChildren();
  const series = history.series.filter(s => s.points.length);
  const paid = history.paid;
  const all = [...series.flatMap(s => s.points), ...paid];
  if (!all.length) return false;
  const W = 360, H = 200, L = 46, R = 352, T = 10, B = 176;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  const t = p => Date.parse(p.date + 'T00:00:00Z');
  const times = all.map(t), prices = all.map(p => p.price);
  let t0 = Math.min(...times), t1 = Math.max(...times);
  let lo = Math.min(...prices), hi = Math.max(...prices);
  if (t0 === t1) { t0 -= 864e5 * 3; t1 += 864e5 * 3; }
  if (lo === hi) { lo = lo * .9; hi = hi * 1.1 || 1; }
  const pad = (hi - lo) * .08; lo = Math.max(0, lo - pad); hi += pad;
  const x = p => L + (t(p) - t0) / (t1 - t0) * (R - L);
  const y = v => B - (v - lo) / (hi - lo) * (B - T);
  const el = (tag, attrs, text) => {
    const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (text !== undefined) e.textContent = text;
    svg.appendChild(e); return e;
  };
  for (let i = 0; i <= 3; i++) {
    const v = lo + (hi - lo) * i / 3;
    el('line', {x1: L, x2: R, y1: y(v), y2: y(v), stroke: 'var(--line)', 'stroke-width': 1});
    el('text', {x: L - 6, y: y(v) + 4, 'text-anchor': 'end'}, '$' + v.toFixed(2));
  }
  el('text', {x: L, y: H - 8}, nice(new Date(t0).toISOString()));
  el('text', {x: R, y: H - 8, 'text-anchor': 'end'}, nice(new Date(t1).toISOString()));
  for (const s of series) {
    const c = STORE_COLOURS[s.store] || 'var(--muted)';
    // a step line: a price holds until the next one is seen
    let d = '';
    s.points.forEach((p, i) => { d += (i ? `H${x(p)}V${y(p.price)}` : `M${x(p)} ${y(p.price)}`); });
    d += `H${R}`;
    el('path', {d, fill: 'none', stroke: c, 'stroke-width': 2.2});
    for (const p of s.points) {
      const special = p.verdict === 'cheaper', fake = p.verdict === 'not_cheaper';
      const dot = el('circle', {cx: x(p), cy: y(p.price), r: special || fake ? 4.5 : 2.5,
        fill: fake ? 'var(--surface)' : c, stroke: c, 'stroke-width': 2});
      const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
      title.textContent = `${storeName(s.store)} ${nice(p.date)} ${money(p.price)}` +
        (special ? ' · real special' : fake ? ' · "special" but not cheaper than usual' : '');
      dot.appendChild(title);
    }
  }
  for (const p of paid) {
    const dot = el('circle', {cx: x(p), cy: y(p.price), r: 5, fill: 'var(--text)', stroke: 'var(--bg)', 'stroke-width': 2});
    const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
    title.textContent = `You paid ${money(p.price)} at ${storeName(p.store)} on ${nice(p.date)}`;
    dot.appendChild(title);
  }
  return true;
}

if ('serviceWorker' in navigator) navigator.serviceWorker.register(BASE + '/sw.js').catch(() => {});
