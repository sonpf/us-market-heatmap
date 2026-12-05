'use strict';
const POLL_MS = 15000;
// 색 단계(11-06 사용자가 시안 E 고름): 1일 기준 ±0.5/1/2/4/8/15%마다 한 칸씩 진해지는 차분한 톤.
// 다른 기간은 같은 단계에 폭만 곱한다(1주 ×2, 1달 ×3.5, 올해 ×8, 평단 대비 ×6).
const EDGES = [0.5, 1, 2, 4, 8, 15]; // 15%는 폭락·폭등일용(11-06 추가)
const SCALE = { d: 1, w: 2, m: 3.5, ytd: 8, pl: 6, since: 3.5 };
const UPS = [[52, 74, 64], [50, 92, 74], [48, 110, 84], [44, 128, 92], [40, 146, 100], [34, 166, 110]];
const DOWNS = [[86, 58, 60], [106, 58, 60], [128, 56, 56], [150, 52, 52], [172, 48, 48], [198, 40, 40]];
const FLAT = [60, 64, 69];
const STATE = { pre: '프리장', post: '애프터장', closed: '장 마감', regular: '본장' };
let data = null, tab = 'owned', period = 'd', selected = null, loadedVersion = null, detailShown = null;

const $ = id => document.getElementById(id);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
const won = n => n === null || n === undefined ? '-' : Math.round(n).toLocaleString('ko-KR') + '원';
const signedWon = n => (n > 0 ? '+' : '') + won(n);
const pct = n => n === null || n === undefined ? '-' : (n > 0 ? '+' : '') + n.toFixed(2) + '%';
const dirClass = n => n > 0 ? 'up' : n < 0 ? 'down' : 'muted';
const marketNum = (n, unit) => n === null || n === undefined ? '-'
  : n.toLocaleString('ko-KR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + (unit || '');
const capText = n => n >= 1e12 ? (n / 1e12).toFixed(2) + '조 달러' : Math.round(n / 1e8).toLocaleString('ko-KR') + '억 달러';

function colorFor(v, p = period) {
  if (v === null || v === undefined) return null;
  const k = SCALE[p] || 1, x = Math.abs(v);
  if (x < EDGES[0] * k) return 'rgb(' + FLAT.join(',') + ')';
  let i = 0;
  while (i + 1 < EDGES.length && x >= EDGES[i + 1] * k) i++;
  return 'rgb(' + (v > 0 ? UPS : DOWNS)[i].join(',') + ')';
}

function valueOf(t) {
  if (period === 'pl') return t.pl_pct === undefined ? null : t.pl_pct;
  return t.chg ? t.chg[period] : null;
}

// 칸 배치: 제곱에 가까운 직사각형으로 나누는 squarified treemap
function squarify(items, x, y, w, h) {
  const total = items.reduce((s, i) => s + i.size, 0);
  if (!total) return [];
  const scale = w * h / total;
  const rest = items.map(i => ({ item: i, area: i.size * scale }));
  const out = [];
  const worst = (row, side) => {
    const s = row.reduce((a, r) => a + r.area, 0);
    const max = Math.max(...row.map(r => r.area)), min = Math.min(...row.map(r => r.area));
    return Math.max(side * side * max / (s * s), s * s / (side * side * min));
  };
  while (rest.length) {
    const side = Math.min(w, h);
    const row = [rest.shift()];
    while (rest.length && worst(row.concat(rest[0]), side) <= worst(row, side)) row.push(rest.shift());
    const s = row.reduce((a, r) => a + r.area, 0);
    if (w >= h) {
      const cw = s / h;
      let cy = y;
      row.forEach(r => { const ch = r.area / cw; out.push({ item: r.item, x, y: cy, w: cw, h: ch }); cy += ch; });
      x += cw; w -= cw;
    } else {
      const ch = s / w;
      let cx = x;
      row.forEach(r => { const cw = r.area / ch; out.push({ item: r.item, x: cx, y, w: cw, h: ch }); cx += cw; });
      y += ch; h -= ch;
    }
  }
  return out;
}

// 실적 발표 7일 전부터 "실적 D-3", 당일 "오늘 실적". 추정 날짜는 물음표(11-06 사용자).
const DAY = 86400000;
const kstDay = ms => Math.floor((ms + 9 * 3600000) / DAY);
function earnDays(earn) {
  if (!earn || !earn.t) return null;
  return kstDay(earn.t * 1000) - kstDay(Date.now());
}
function earnBadge(earn) {
  const n = earnDays(earn);
  if (n === null || n < 0 || n > 7) return null;
  return (n === 0 ? '오늘 실적' : '실적 D-' + n) + (earn.est ? '?' : '');
}
function earnText(earn) {
  const k = new Date(earn.t * 1000 + 9 * 3600000); // 한국 시각을 UTC 칸에 넣어 읽는다
  const two = n => String(n).padStart(2, '0');
  return (k.getUTCMonth() + 1) + '/' + k.getUTCDate() + '(' + '일월화수목금토'[k.getUTCDay()] + ') '
    + two(k.getUTCHours()) + ':' + two(k.getUTCMinutes()) + (earn.est ? ' · 추정' : ' · 확정');
}

function fillTile(node, t, w, h) {
  const v = valueOf(t);
  const color = colorFor(v);
  if (color) node.style.background = color;
  const small = w < 70 || h < 46;
  const scale = Math.max(12, Math.min(26, Math.sqrt(w * h) / 9));
  const label = small ? (t.symbol ? t.symbol.split('.')[0] : t.name) : t.name;
  const nm = el('span', 'nm', label);
  nm.style.fontSize = scale + 'px';
  node.append(nm);
  const val = el('span', '', v === null || v === undefined ? '-' : pct(v));
  val.style.fontSize = Math.max(12, scale * 0.85) + 'px';
  node.append(val);
  if (!small) {
    const tags = [];
    if (t.brokers && t.brokers.length) tags.push(t.brokers.join('+'));
    if (t.weight !== undefined) tags.push(t.weight.toFixed(1) + '%');
    const e = earnBadge(t.earn);
    if (e) tags.unshift(e);
    if (tags.length && h > 62) node.append(el('span', 'tag', tags.join(' · ')));
  }
  node.setAttribute('aria-label', t.name + ' ' + (v === null || v === undefined ? '값 없음' : pct(v)));
  node.addEventListener('click', () => openDetail(t.id));
}

function renderMap() {
  const box = $('map');
  box.replaceChildren();
  const items = data.owned.filter(t => t.value_krw > 0).map(t => ({ size: t.value_krw, t }));
  if (!items.length) { box.append(el('p', 'muted', '보유 종목이 없습니다.')); return; }
  const rect = box.getBoundingClientRect();
  squarify(items, 0, 0, rect.width, rect.height).forEach(c => {
    const node = el('button', 'tile');
    node.type = 'button';
    node.style.left = c.x + 'px'; node.style.top = c.y + 'px';
    node.style.width = c.w + 'px'; node.style.height = c.h + 'px';
    fillTile(node, c.item.t, c.w, c.h);
    box.append(node);
  });
}

// 섹터마다 따로 그린 히트맵. 칸 크기 = 시가총액(섹터 안에서만 비교).
// 한 장에 다 넣으면 빅테크가 화면을 덮고 비스트라 같은 작은 회사는 점이 돼서 섹터별로 나눴다.
function renderWatch() {
  const box = $('watch');
  // 너비는 비우기 전에 잰다: 비운 뒤 재면 그 순간 페이지가 짧아져 스크롤이 맨 위로 튄다(11-06 사용자).
  const width = box.getBoundingClientRect().width;
  const frag = document.createDocumentFragment();
  data.sectors.forEach(sec => {
    const known = sec.items.filter(t => t.cap > 0);
    const floor = known.length ? Math.min(...known.map(t => t.cap)) : 1; // 시총을 못 받은 종목은 가장 작은 칸으로
    const items = sec.items.map(t => ({ size: t.cap > 0 ? t.cap : floor, t })).sort((a, b) => b.size - a.size);

    const wrap = el('section', 'sector');
    const head = el('h2', '', sec.name + ' ');
    let w = 0, s = 0;
    items.forEach(i => { const v = valueOf(i.t); if (v !== null && v !== undefined) { w += i.size; s += v * i.size; } });
    if (w) head.append(el('span', dirClass(s / w), pct(s / w)));
    head.title = '시가총액 가중 평균';
    wrap.append(head);

    const map = el('div', 'smap');
    const height = Math.min(420, 110 + 45 * items.length);
    map.style.height = height + 'px';
    squarify(items, 0, 0, width, height).forEach(c => {
      const node = el('button', 'tile');
      node.type = 'button';
      node.style.left = c.x + 'px'; node.style.top = c.y + 'px';
      node.style.width = c.w + 'px'; node.style.height = c.h + 'px';
      fillTile(node, Object.assign({}, c.item.t, { brokers: c.item.t.held ? ['보유'] : [] }), c.w, c.h);
      map.append(node);
    });
    wrap.append(map);
    frag.append(wrap);
  });
  box.replaceChildren(frag);
}

function renderSummary() {
  const box = $('summary');
  box.replaceChildren();
  const add = (label, text, cls) => {
    const s = el('span');
    s.append(el('span', 'muted', label + ' '), el('b', cls || '', text));
    box.append(s);
  };
  const T = data.total;
  if (tab !== 'report') {
    add('평가금', won(T.value_krw));
    add('손익', signedWon(T.pl_krw) + ' (' + pct(T.pl_pct) + ')', dirClass(T.pl_krw));
  }
  const mk = $('markets');
  mk.replaceChildren();
  (data.markets || []).forEach(m => {
    if (m.symbol === '^IXIC') mk.append(el('div', 'brk')); // 둘째 줄: 미국 지수(나스닥·S&P 500)
    const s = el('button', 'mk');
    s.type = 'button';
    s.append(el('span', 'muted', m.name + ' '), el('b', '', marketNum(m.price, m.unit) + ' '), el('span', dirClass(m.d), pct(m.d)));
    s.addEventListener('click', () => openDetail(m.id));
    mk.append(s);
  });
  // 장 상태는 칸마다 붙이지 않고 여기 한 번만(11-06 사용자)
  const st = sym => ((data.markets || []).find(m => m.symbol === sym) || {}).state;
  [['미국', st('^GSPC')], ['한국', st('^KS11')]].forEach(([where, state]) => {
    if (!STATE[state]) return;
    const chip = el('span', 'session ' + state);
    chip.append(el('i'), where + ' ' + STATE[state]);
    mk.append(chip);
  });
  if (data.stale) box.append(el('span', 'warn', '시세 지연'));
  if (data.quote_missing.length) box.append(el('span', 'warn', '시세 없음: ' + data.quote_missing.join(', ')));
  $('foot').textContent = '시세 ' + data.asof + ' · 보유 수량 ' + (data.holdings_source || '') + ' '
    + (data.holdings_updated || '') + ' 기준 · 시세는 야후 파이낸스, 증권사 값과 조금 다를 수 있습니다.';
}

function render() {
  if (!data) return;
  renderSummary();
  $('map').hidden = tab !== 'owned';
  $('watch').hidden = tab !== 'watch';
  $('report').hidden = tab !== 'report';
  $('periods').hidden = tab === 'report';
  $('plBtn').hidden = tab !== 'owned';
  $('sinceBtn').hidden = tab !== 'watch';
  if (tab !== 'owned' && period === 'pl') setPeriod('d', true);
  if (tab !== 'watch' && period === 'since') setPeriod('d', true);
  if (tab === 'owned') renderMap();
  if (tab === 'watch') renderWatch();
  if (selected) renderDetail();
}

function findTile(id) {
  if (id.startsWith('mk:')) return (data.markets || []).find(m => m.id === id);
  const o = data.owned.find(t => t.id === id);
  if (o && tab === 'owned') return o;
  for (const s of data.sectors) {
    const hit = s.items.find(t => t.id === id);
    if (hit) return hit;
  }
  return o;
}

function row(table, a, b, cls) {
  const tr = el('tr');
  tr.append(el('td', 'muted', a), el('td', cls || '', b));
  table.append(tr);
}

let newsFor = null, newsNode = null;
function loadNews(symbol) {
  if (newsFor === symbol) return newsNode;
  newsFor = symbol;
  newsNode = el('div', 'muted', '뉴스를 불러오는 중입니다.');
  const holder = newsNode;
  fetch('/api/news?symbol=' + encodeURIComponent(symbol)).then(r => r.json()).then(j => {
    holder.replaceChildren();
    holder.className = '';
    if (!j.news || !j.news.length) { holder.append(el('p', 'muted', j.error || '이 종목만 다룬 최근 뉴스를 찾지 못했습니다.')); return; }
    const ul = el('ul');
    j.news.forEach(n => {
      const li = el('li');
      const a = el('a', '', n.title_ko || n.title);
      a.href = n.link; a.target = '_blank'; a.rel = 'noopener noreferrer';
      a.title = n.title; // 원문 제목
      li.append(a);
      if (n.summary_ko) li.append(el('div', 'sum', n.summary_ko));
      const meta = (n.direct ? '' : '다른 종목 위주 · ') + (n.publisher || '')
        + (n.time ? ' · ' + new Date(n.time * 1000).toLocaleString('ko-KR', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '');
      li.append(el('div', 'muted', meta));
      ul.append(li);
    });
    holder.append(ul);
  }).catch(() => { holder.textContent = '뉴스를 받지 못했습니다.'; });
  return newsNode;
}

function priceFormat(t) {
  if (t.kind === 'market') return v => marketNum(v, t.unit);
  if (t.currency === 'USD') return v => '$' + v.toFixed(2);
  return v => won(v);
}

// ---------------------------------------------------------------- 상세 창 그래프
// 선 하나(2px), 옅은 눈금, 오른쪽에 값, 위 한 줄에 짚은 지점 값(기본은 마지막 값).
// 가로축은 시간 간격이 아니라 점 순서라 장이 닫힌 밤·주말이 빈칸으로 남지 않는다.
const RANGES = [['1d', '1일'], ['1w', '1주'], ['1m', '1달'], ['3m', '3달'], ['1y', '1년']];
let chartRange = '1d', chartFor = null, chartNode = null, chartAt = 0;
const SVGNS = 'http://www.w3.org/2000/svg';
const sv = (tag, attrs, cls) => {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (cls) e.setAttribute('class', cls);
  return e;
};

function loadChart(symbol, fmt) {
  const key = symbol + '|' + chartRange;
  const fresh = chartRange === '1d' ? 60000 : chartRange === '1w' ? 300000 : 600000;
  if (chartFor === key && Date.now() - chartAt < fresh) return chartNode;
  const reuse = chartFor === key && chartNode;
  chartFor = key; chartAt = Date.now();
  const wrap = reuse ? chartNode : el('div', 'chart');
  if (!reuse) {
    const bar = el('div', 'ranges');
    RANGES.forEach(([r, label]) => {
      const b = el('button', r === chartRange ? 'on' : '', label);
      b.type = 'button';
      b.addEventListener('click', () => { chartRange = r; chartFor = null; renderDetail(); });
      bar.append(b);
    });
    wrap.append(bar, el('div', 'readout muted', '그래프를 불러오는 중입니다.'), el('div', 'plot'));
  }
  chartNode = wrap;
  fetch('/api/chart?symbol=' + encodeURIComponent(symbol) + '&range=' + chartRange)
    .then(r => r.json())
    .then(j => { if (chartFor === key) drawChart(wrap, j, fmt); })
    .catch(() => { wrap.querySelector('.readout').textContent = '그래프를 받지 못했습니다.'; });
  return wrap;
}

function drawChart(wrap, j, fmt) {
  const plot = wrap.querySelector('.plot'), readout = wrap.querySelector('.readout');
  plot.replaceChildren();
  const pts = j.points || [];
  if (pts.length < 2) { readout.textContent = '그래프 자료가 없습니다.'; return; }
  const W = Math.max(240, (plot.getBoundingClientRect().width || $('detail').clientWidth - 32));
  const H = 170, padR = 64, padT = 6, padB = 18, pw = W - padR, ph = H - padT - padB;
  const vals = pts.map(p => p[1]);
  const base = j.prev || vals[0];
  let lo = Math.min(...vals, base), hi = Math.max(...vals, base);
  if (hi === lo) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.06; lo -= pad; hi += pad;
  const X = i => i / (pts.length - 1) * pw;
  const Y = v => padT + (hi - v) / (hi - lo) * ph;
  const last = vals[vals.length - 1];
  const dir = last >= base ? 'up' : 'down';
  const when = p => j.kind === 'intraday'
    ? new Date(p[0] * 1000).toLocaleString('ko-KR', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
    : p[0];
  const svg = sv('svg', { width: W, height: H, viewBox: '0 0 ' + W + ' ' + H, role: 'img',
    'aria-label': '가격 그래프, 처음 ' + fmt(vals[0]) + ', 마지막 ' + fmt(last) });

  [hi - pad, (hi + lo) / 2, lo + pad].forEach(v => {
    svg.append(sv('line', { x1: 0, x2: pw, y1: Y(v), y2: Y(v) }, 'grid'));
    const tx = sv('text', { x: pw + 6, y: Y(v) + 4 }, 'axis');
    tx.textContent = fmt(v);
    svg.append(tx);
  });
  if (j.prev) svg.append(sv('line', { x1: 0, x2: pw, y1: Y(j.prev), y2: Y(j.prev) }, 'base'));
  [[0, 'start'], [pts.length - 1, 'end']].forEach(([i, anchor]) => {
    const tx = sv('text', { x: anchor === 'start' ? 0 : pw, y: H - 4, 'text-anchor': anchor }, 'axis');
    tx.textContent = when(pts[i]);
    svg.append(tx);
  });
  svg.append(sv('path', { d: pts.map((p, i) => (i ? 'L' : 'M') + X(i).toFixed(1) + ' ' + Y(p[1]).toFixed(1)).join('') }, 'ln ' + dir));

  const cross = sv('line', { y1: padT, y2: padT + ph, x1: -10, x2: -10 }, 'cross');
  const dot = sv('circle', { r: 4, cx: -10, cy: -10 }, 'dot ' + dir);
  svg.append(cross, dot);
  const show = i => {
    const p = pts[i];
    const chg = (p[1] / base - 1) * 100;
    readout.replaceChildren(el('span', 'muted', when(p) + '  '), el('b', '', fmt(p[1]) + ' '), el('span', dirClass(chg), pct(chg)));
    readout.className = 'readout';
  };
  const reset = () => { cross.setAttribute('x1', -10); cross.setAttribute('x2', -10); dot.setAttribute('cx', -10); show(pts.length - 1); };
  const hit = sv('rect', { x: 0, y: 0, width: pw, height: H, fill: 'transparent' }, 'hit');
  hit.addEventListener('pointermove', e => {
    const r = svg.getBoundingClientRect();
    const i = Math.max(0, Math.min(pts.length - 1, Math.round((e.clientX - r.left) / pw * (pts.length - 1))));
    cross.setAttribute('x1', X(i)); cross.setAttribute('x2', X(i));
    dot.setAttribute('cx', X(i)); dot.setAttribute('cy', Y(pts[i][1]));
    show(i);
  });
  hit.addEventListener('pointerleave', reset);
  svg.append(hit);
  plot.append(svg);
  reset();
}

function renderDetail() {
  const t = findTile(selected);
  const box = $('detail');
  if (!t) { closeDetail(); return; }
  box.hidden = false;
  const keep = box.scrollTop; // 15초마다 다시 그려도 읽던 자리 유지
  box.replaceChildren();
  const close = el('button', 'plain close', '닫기');
  close.type = 'button';
  close.addEventListener('click', closeDetail);
  box.append(close, el('h2', '', t.name));
  if (t.symbol) box.append(el('div', 'muted', t.symbol + (STATE[t.state] ? ' · ' + STATE[t.state] : '')));
  if (t.symbol && t.kind !== 'market') { // 지수·환율 설명은 뺌(11-06 사용자: 의미 없음)
    box.append(el('h3', '', '무슨 회사'));
    box.append(el('p', t.about ? '' : 'muted', t.about || '아직 설명이 없습니다.'));
  }
  const fmt = priceFormat(t);

  const tbl = el('table');
  if (t.price) row(tbl, t.kind === 'market' ? '지금' : '현재가', fmt(t.price));
  if (t.cap) row(tbl, '시가총액', capText(t.cap));
  if (t.earn) {
    const n = earnDays(t.earn);
    row(tbl, '다음 실적', earnText(t.earn) + (n !== null && n >= 0 ? ' (D-' + n + ')' : ''));
  }
  [['d', '1일'], ['w', '1주'], ['m', '1달'], ['ytd', '올해']].forEach(([k, label]) => {
    const v = t.chg ? t.chg[k] : null;
    row(tbl, label, pct(v), dirClass(v));
  });
  if (t.added && t.chg && t.chg.since !== undefined) {
    const who = t.by === 'claude' ? 'Claude 추천' : '내가 고름';
    row(tbl, '등록 후 (' + t.added.slice(5).split('-').map(Number).join('/') + ', ' + who + ')', pct(t.chg.since), dirClass(t.chg.since));
  }
  box.append(tbl);
  if (t.symbol) box.append(loadChart(t.symbol, fmt));

  box.append(el('h3', '', '움직인 이유'));
  box.append(el('p', t.reason ? '' : 'muted', t.reason || '장 마감 보고 때 작성합니다.'));

  if (t.value_krw !== undefined) {
    box.append(el('h3', '', '내 투자'));
    const mine = el('table');
    row(mine, '평가금', won(t.value_krw));
    row(mine, '비중', t.weight.toFixed(1) + '%');
    if (t.cost_krw) {
      row(mine, '손익', signedWon(t.pl_krw) + ' (' + pct(t.pl_pct) + ')', dirClass(t.pl_krw));
      if (t.breakeven_pct > 0) row(mine, '본전까지', pct(t.breakeven_pct));
    }
    (t.sources || []).forEach(s => row(mine, s.label, won(s.value_krw)));
    box.append(mine);
  }

  if (t.symbol) {
    box.append(el('h3', '', '뉴스'));
    box.append(loadNews(t.symbol));
  }
  box.scrollTop = detailShown === selected ? keep : 0; // 같은 종목을 다시 그릴 때만 자리 유지
  detailShown = selected;
}

function openDetail(id) { selected = id; renderDetail(); }
function closeDetail() { selected = null; $('detail').hidden = true; }

function setPeriod(p, quiet) {
  period = p;
  document.querySelectorAll('#periods button').forEach(b => b.classList.toggle('on', b.dataset.p === p));
  if (!quiet) render();
}

// ---------------------------------------------------------------- 보고 탭
// 보고 글(body)을 "■ 제목" 줄마다 카드로 나눈다. %는 초록·빨강, 종목·지표 이름은 누르면 상세 창.
// 최신 보고만 펼치고 지난 보고는 접는다(11-06 사용자).
function nameIndex() {
  const idx = [];
  if (!data) return idx;
  // 달러·엔화는 '15억 달러' 같은 말에도 걸려서 빼고 지수만 연결한다
  (data.markets || []).filter(m => !m.symbol.endsWith('=X')).forEach(m => idx.push([m.name, m.id]));
  data.owned.forEach(t => idx.push([t.name, t.id]));
  data.sectors.forEach(s => s.items.forEach(t => idx.push([t.name, t.id])));
  const seen = new Set();
  return idx.filter(([n]) => n.length > 1 && !seen.has(n) && seen.add(n)).sort((x, y) => y[0].length - x[0].length);
}

function richLine(text, idx) {
  const node = el('span');
  const esc = x => x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const names = idx.map(([n]) => esc(n));
  const re = new RegExp('([+-]\\d+(?:\\.\\d+)?%)' + (names.length ? '|(' + names.join('|') + ')' : ''), 'g');
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) node.append(text.slice(last, m.index));
    if (m[1]) node.append(el('b', m[1][0] === '+' ? 'up' : 'down', m[1]));
    else {
      const hit = idx.find(([n]) => n === m[2]);
      const b = el('button', 'name', m[2]);
      b.type = 'button';
      b.addEventListener('click', () => openDetail(hit[1]));
      node.append(b);
    }
    last = re.lastIndex;
  }
  if (last < text.length) node.append(text.slice(last));
  return node;
}

function reportCards(r, idx) {
  const lines = (r.body || '').split('\n');
  const groups = [];
  let cur = { title: '요약', lines: [] };
  lines.forEach(l => {
    if (l.startsWith('■')) { if (cur.lines.length) groups.push(cur); cur = { title: l.replace(/^■\s*/, ''), lines: [] }; }
    else if (l.trim()) cur.lines.push(l);
  });
  if (cur.lines.length) groups.push(cur);
  const wrap = el('div', 'rcards');
  groups.forEach((g, i) => {
    const card = el('section', 'rcard' + (i === 0 ? ' lead' : '') + (g.title.startsWith('출처') ? ' src' : ''));
    if (i > 0) card.append(el('h3', '', g.title));
    g.lines.forEach(l => {
      const src = l.startsWith('출처');
      const p = el('p', src ? 'muted small' : (l.startsWith('→') ? 'arrow' : (/^[-•]\s/.test(l) ? 'item' : '')));
      p.append(richLine(l.replace(/^[-•]\s/, '').replace(/^한 줄 요약:\s*/, ''), idx));
      card.append(p);
    });
    wrap.append(card);
  });
  return wrap;
}

let reportsCache = null, reportsKey = '', reportsAt = 0;
async function loadReports(quiet) {
  const box = $('report');
  if (!reportsCache) box.replaceChildren(el('p', 'muted', '보고를 불러오는 중…'));
  reportsAt = Date.now();
  let list;
  try {
    list = (await (await fetch('/api/reports')).json()).reports || [];
  } catch (e) {
    if (!quiet) box.replaceChildren(el('p', 'warn', '보고를 불러오지 못했습니다.'));
    return;
  }
  // 조용히 다시 받을 때는 목록이 바뀐 경우에만 다시 그린다(읽던 자리·펼친 칸이 안 흔들리게).
  const key = list.map(r => r.name + r.title).join('|');
  if (quiet && key === reportsKey) return;
  reportsCache = list; reportsKey = key;
  renderReports();
}

// 보고 본문은 하나씩 받아 둔다(제목이 바뀌면 다시 쓴 보고라 새로 받는다).
const reportBodies = new Map();
function getReport(r) {
  const k = r.name + '|' + r.title;
  if (!reportBodies.has(k)) {
    reportBodies.set(k, fetch('/api/report?name=' + encodeURIComponent(r.name))
      .then(x => x.ok ? x.json() : Promise.reject(x.status))
      .catch(e => { reportBodies.delete(k); throw e; }));
  }
  return reportBodies.get(k);
}
function reportInto(node, r) {
  node.replaceChildren(el('p', 'muted', '불러오는 중…'));
  getReport(r).then(full => node.replaceChildren(reportCards(full, nameIndex())))
    .catch(() => node.replaceChildren(el('p', 'warn', '이 보고를 불러오지 못했습니다.')));
}

// 보고 탭: 일일 정리(달력에서 날짜를 눌러 그날 장 마감 보고) / 주간 정리(주마다 '이번 주 볼 일'+'주간 정리') — 11-08 사용자.
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* 저장 못 해도 화면은 된다 */ } },
};
let repView = store.get('repView') === 'weekly' ? 'weekly' : 'daily', repDay = null, repMonth = null, weekOpen = null;
const WD = ['일', '월', '화', '수', '목', '금', '토'];
const ymd = s => { const [y, m, d] = s.split('-').map(Number); return new Date(Date.UTC(y, m - 1, d)); };
const iso = dt => dt.toISOString().slice(0, 10);
const md = s => { const dt = ymd(s); return (dt.getUTCMonth() + 1) + '/' + dt.getUTCDate(); };

function renderReports() {
  const box = $('report');
  box.replaceChildren();
  if (!reportsCache || !reportsCache.length) {
    box.append(el('p', 'muted', '아직 보고가 없습니다. 정규장 마감 보고가 시작되면 여기에 쌓입니다.'));
    return;
  }
  const sw = el('nav', 'rswitch');
  [['daily', '일일 정리'], ['weekly', '주간 정리']].forEach(([v, label]) => {
    const b = el('button', v === repView ? 'on' : '', label);
    b.type = 'button';
    b.addEventListener('click', () => { repView = v; store.set('repView', v); renderReports(); });
    sw.append(b);
  });
  box.append(sw);
  if (repView === 'daily') renderDaily(box); else renderWeekly(box);
}

function renderDaily(box) {
  const days = reportsCache.filter(r => r.kind === 'daily');
  if (!days.length) { box.append(el('p', 'muted', '아직 장 마감 보고가 없습니다.')); return; }
  if (!repDay || !days.some(d => d.name === repDay)) repDay = days[0].name;
  const cur = days.find(d => d.name === repDay);
  if (!repMonth) repMonth = cur.date.slice(0, 7);
  const byDate = new Map(days.map(d => [d.date, d]));
  const minM = days[days.length - 1].date.slice(0, 7), maxM = days[0].date.slice(0, 7);
  const [y, m] = repMonth.split('-').map(Number);

  const wrap = el('div', 'rdaily');
  const cal = el('section', 'cal');
  const head = el('div', 'calhead');
  const shift = n => { const dt = new Date(Date.UTC(y, m - 1 + n, 1)); repMonth = iso(dt).slice(0, 7); renderReports(); };
  const prev = el('button', 'plain', '◀'), next = el('button', 'plain', '▶');
  prev.type = next.type = 'button';
  prev.setAttribute('aria-label', '이전 달'); next.setAttribute('aria-label', '다음 달');
  prev.disabled = repMonth <= minM; next.disabled = repMonth >= maxM;
  prev.addEventListener('click', () => shift(-1)); next.addEventListener('click', () => shift(1));
  head.append(prev, el('b', '', y + '년 ' + m + '월'), next);
  const grid = el('div', 'calgrid');
  WD.forEach((w, i) => grid.append(el('span', 'wd' + (i === 0 || i === 6 ? ' muted' : ''), w)));
  const first = new Date(Date.UTC(y, m - 1, 1)), last = new Date(Date.UTC(y, m, 0)).getUTCDate();
  for (let i = 0; i < first.getUTCDay(); i++) grid.append(el('span', 'cd blank'));
  for (let d = 1; d <= last; d++) {
    const date = repMonth + '-' + String(d).padStart(2, '0');
    const r = byDate.get(date);
    if (!r) { grid.append(el('span', 'cd none', String(d))); continue; }
    const b = el('button', 'cd has' + (r.name === repDay ? ' sel' : ''));
    b.type = 'button';
    b.title = r.title;
    const bg = colorFor(r.nq, 'd');
    if (bg) b.style.background = bg;
    b.append(el('span', 'dn', String(d)), el('span', 'dv', r.nq === null || r.nq === undefined ? '' : pct(r.nq)));
    b.addEventListener('click', () => { repDay = r.name; renderReports(); });
    grid.append(b);
  }
  cal.append(head, grid, el('p', 'muted small', '날짜는 미국 장 날짜(보고는 한국 다음 날 아침에 옴) · 칸 숫자는 그날 나스닥'));

  const view = el('section', 'rview');
  const h = el('div', 'rhead');
  h.append(el('span', 'rdate', cur.date + ' · 장 마감'), el('span', 'rtitle', cur.title.replace(/^미국\s*/, '')));
  const body = el('div');
  view.append(h, body);
  reportInto(body, cur);
  wrap.append(cal, view);
  box.append(wrap);
}

function renderWeekly(box) {
  // 주(월요일 날짜)마다 '이번 주 볼 일'(월요일 날짜)과 '주간 정리'(금요일 장 날짜)를 묶는다.
  const weeks = new Map();
  reportsCache.filter(r => r.kind !== 'daily').forEach(r => {
    const dt = ymd(r.date);
    const mon = iso(new Date(dt.getTime() - ((dt.getUTCDay() + 6) % 7) * DAY));
    if (!weeks.has(mon)) weeks.set(mon, {});
    weeks.get(mon)[r.kind] = r;
  });
  const keys = [...weeks.keys()].sort().reverse();
  if (!keys.length) { box.append(el('p', 'muted', '아직 주간 보고가 없습니다. 토요일 아침에 주간 정리, 일요일 밤에 이번 주 볼 일이 써집니다.')); return; }
  if (!weekOpen) weekOpen = new Set([keys[0]]);
  keys.forEach(mon => {
    const w = weeks.get(mon);
    const fri = iso(new Date(ymd(mon).getTime() + 4 * DAY));
    const d = el('details', 'report');
    const sum = el('summary');
    sum.append(el('span', 'rdate', md(mon) + '~' + md(fri) + ' 주'),
               el('span', 'rtitle', [w.preview && '이번 주 볼 일', w.weekly && '주간 정리'].filter(Boolean).join(' · ')));
    d.append(sum);
    const parts = [['preview', '이번 주 볼 일'], ['weekly', '주간 정리']].filter(([k]) => w[k]);
    let filled = false;
    const fill = () => {
      if (filled) return;
      filled = true;
      parts.forEach(([k, label]) => {
        const sec = el('section', 'wpart');
        sec.append(el('h3', '', label + ' — ' + w[k].title.replace(/^(이번 주 볼 일|주간 정리)\s*/, '')));
        const body = el('div');
        sec.append(body);
        d.append(sec);
        reportInto(body, w[k]);
      });
    };
    d.open = weekOpen.has(mon);
    if (d.open) fill();
    d.addEventListener('toggle', () => { if (d.open) { weekOpen.add(mon); fill(); } else weekOpen.delete(mon); });
    box.append(d);
  });
}

async function poll() {
  // 처음 한 번은 화면이 가려져 있어도 받는다(cmux 등에서 뒤에 열린 탭이 빈 화면으로 남지 않게).
  if (data && document.visibilityState !== 'visible') return;
  try {
    const r = await fetch('/api/data');
    if (r.status === 401) { location.href = '/login'; return; }
    data = await r.json();
    // 화면 코드가 바뀌었으면 새로 받는다(시세만 다시 받으면 열린 페이지는 예전 코드로 계속 돈다).
    if (loadedVersion === null) {
      loadedVersion = data.version;
      if (tab === 'report' && reportsCache) renderReports(); // 이름 연결은 시세 데이터가 있어야 된다
    }
    else if (data.version !== loadedVersion) { location.reload(); return; }
    render();
    if (tab === 'report' && Date.now() - reportsAt > 120000) loadReports(true); // 보고 탭을 켜 둔 채 새 보고가 써지면 2분 안에 나타난다
  } catch (e) {
    $('foot').textContent = '서버에 연결하지 못했습니다. 맥이 잠들었거나 덮개가 닫혔을 수 있습니다.';
  }
}

document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => {
  tab = b.dataset.tab;
  document.querySelectorAll('#tabs button').forEach(x => x.classList.toggle('on', x === b));
  closeDetail();
  if (tab === 'report') loadReports();
  render();
}));
document.querySelectorAll('#periods button').forEach(b => b.addEventListener('click', () => setPeriod(b.dataset.p)));
document.addEventListener('visibilitychange', poll);
let resizeTimer;
window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(render, 150); });
poll();
setInterval(poll, POLL_MS);
