#!/usr/bin/python3
"""개인 주식 히트맵 서버. 표준 라이브러리만 쓴다(python3 -I로 실행 가능).

공개 포트(기본 8787): 비밀번호 로그인 뒤 사이트와 데이터. Tailscale Funnel이 여기로 연결한다.
설정 포트(기본 8788): 비밀번호 설정 화면. 127.0.0.1에서만 열리고 Funnel로 내보내지 않는다.
주문·이체 기능은 없고 증권사 계정 정보도 다루지 않는다.
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import http.cookiejar
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('HEATMAP_DATA', os.path.join(BASE, 'data'))
STATIC = os.path.join(BASE, 'static')
PORT = int(os.environ.get('HEATMAP_PORT', '8787'))
SETUP_PORT = int(os.environ.get('HEATMAP_SETUP_PORT', '8788'))
QUOTE_TTL = 15            # 시세를 새로 받는 최소 간격(초)
STALE_AFTER = 120         # 이 시간 넘게 못 받으면 화면에 "시세 지연"
SESSION_DAYS = 30
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
PBKDF2_ITERS = 600000
MIN_PASSWORD = 12
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'
SYMBOL_RE = re.compile(r'^[A-Z0-9.\-^=]{1,15}$')
KST = timezone(timedelta(hours=9))


def path(name):
    return os.path.join(DATA, name)


def read_json(name, default=None):
    try:
        with open(path(name), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(name, obj, private=False):
    p = path(name)
    tmp = p + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def log(msg):
    sys.stderr.write('%s %s\n' % (datetime.now(KST).strftime('%m-%d %H:%M:%S'), msg))
    sys.stderr.flush()


# ---------------------------------------------------------------- 인증

class Auth:
    lock = threading.Lock()

    @staticmethod
    def load():
        return read_json('auth.json', {}) or {}

    @staticmethod
    def has_password():
        return bool(Auth.load().get('hash'))

    @staticmethod
    def _hash(password, salt, iters):
        return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), iters).hex()

    @classmethod
    def set_password(cls, password):
        salt = secrets.token_hex(16)
        with cls.lock:
            write_json('auth.json', {
                'salt': salt, 'iters': PBKDF2_ITERS,
                'hash': cls._hash(password, salt, PBKDF2_ITERS),
                'sessions': {}, 'fails': 0, 'locked_until': 0,
            }, private=True)

    @classmethod
    def login(cls, password):
        """(토큰, 오류 문구). 성공하면 토큰, 실패하면 None과 문구."""
        with cls.lock:
            a = cls.load()
            if not a.get('hash'):
                return None, '비밀번호가 아직 설정되지 않았습니다.'
            now = time.time()
            if a.get('locked_until', 0) > now:
                left = int((a['locked_until'] - now) // 60) + 1
                return None, '여러 번 틀려 잠겼습니다. %d분 뒤에 다시 시도하세요.' % left
            ok = hmac.compare_digest(cls._hash(password, a['salt'], a['iters']), a['hash'])
            if not ok:
                a['fails'] = a.get('fails', 0) + 1
                if a['fails'] >= MAX_FAILS:
                    a['fails'] = 0
                    a['locked_until'] = now + LOCK_SECONDS
                write_json('auth.json', a, private=True)
                return None, '비밀번호가 틀렸습니다.'
            token = secrets.token_urlsafe(32)
            sessions = {k: v for k, v in a.get('sessions', {}).items() if v > now}
            sessions[hashlib.sha256(token.encode()).hexdigest()] = now + SESSION_DAYS * 86400
            a.update(sessions=sessions, fails=0, locked_until=0)
            write_json('auth.json', a, private=True)
            return token, None

    @classmethod
    def valid(cls, token):
        if not token:
            return False
        key = hashlib.sha256(token.encode()).hexdigest()
        return cls.load().get('sessions', {}).get(key, 0) > time.time()

    @classmethod
    def logout(cls, token):
        if not token:
            return
        with cls.lock:
            a = cls.load()
            if a.get('sessions', {}).pop(hashlib.sha256(token.encode()).hexdigest(), None):
                write_json('auth.json', a, private=True)


# ---------------------------------------------------------------- 시세

class Market:
    quotes = {}
    history = {}          # symbol -> (받은 날짜, [(date, close), ...])
    intraday = {}         # symbol -> [(unix 초, 가격), ...] 마지막 거래일 하루치
    week = {}             # symbol -> (받은 시각, [(unix 초, 가격), ...]) 최근 7일 30분 봉(11-10 사용자 요청)
    last_refresh = 0
    lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=6)

    @staticmethod
    def _chart(symbol, query):
        url = 'https://query1.finance.yahoo.com/v8/finance/chart/%s?%s' % (urllib.parse.quote(symbol), query)
        return json.loads(http_get(url))['chart']['result'][0]

    @classmethod
    def _quote(cls, symbol):
        r = cls._chart(symbol, 'range=1d&interval=1m&includePrePost=true')
        m = r['meta']
        now = time.time()
        periods = m.get('currentTradingPeriod') or {}

        def inside(name):
            p = periods.get(name) or {}
            return p.get('start', 0) <= now < p.get('end', 0)
        state = 'regular' if inside('regular') else 'pre' if inside('pre') else 'post' if inside('post') else 'closed'
        price = m.get('regularMarketPrice')
        closes = (r.get('indicators', {}).get('quote') or [{}])[0].get('close') or []
        # 상세 창의 1일 그래프용(분 단위, 프리·애프터 포함). 화면 데이터에는 넣지 않고 /api/chart로만 준다.
        cls.intraday[symbol] = [(t, c) for t, c in zip(r.get('timestamp') or [], closes) if c is not None]
        if state in ('pre', 'post'):
            last = [c for c in closes if c is not None]
            if last:
                price = last[-1]
        prev = m.get('previousClose') or m.get('chartPreviousClose')
        regular = m.get('regularMarketPrice')
        # 마지막 정규장 하루 등락(보고는 이 값을 쓴다): 정규장 종가 vs 그 전날 종가.
        close_d = round((regular / prev - 1) * 100, 2) if regular and prev else None
        if state == 'pre' and regular:
            # 프리마켓에선 previousClose가 이틀 전 종가라(11-06 18시 확인: 엔비디아 +3.9%가 -5.8%로 보임)
            # 어제 정규장 종가와 비교해야 '오늘 아침 움직임'이 된다.
            prev = regular
        return {
            'symbol': symbol, 'price': price, 'prev': prev, 'close_d': close_d, 'currency': m.get('currency'),
            'name': m.get('shortName') or m.get('longName') or symbol, 'state': state,
            'at': now, 'marketTime': m.get('regularMarketTime'),
        }

    @classmethod
    def week_points(cls, symbol):
        cached = cls.week.get(symbol)
        if cached and time.time() - cached[0] < WEEK_TTL:
            return cached[1]
        now = int(time.time())
        r = cls._chart(symbol, 'period1=%d&period2=%d&interval=30m' % (now - 7 * 86400, now))
        closes = (r.get('indicators', {}).get('quote') or [{}])[0].get('close') or []
        pts = [(t, c) for t, c in zip(r.get('timestamp') or [], closes) if c is not None]
        cls.week[symbol] = (time.time(), pts)
        return pts

    @classmethod
    def _history(cls, symbol):
        today = datetime.now(KST).strftime('%Y-%m-%d')
        cached = cls.history.get(symbol)
        if cached and cached[0] == today:
            return
        r = cls._chart(symbol, 'range=2y&interval=1d')
        off = r['meta'].get('gmtoffset', 0)
        closes = (r.get('indicators', {}).get('quote') or [{}])[0].get('close') or []
        rows = [(datetime.fromtimestamp(t + off, timezone.utc).date(), c)
                for t, c in zip(r.get('timestamp') or [], closes) if c is not None]
        cls.history[symbol] = (today, rows)

    @classmethod
    def _one(cls, symbol):
        try:
            cls.quotes[symbol] = cls._quote(symbol)
        except Exception as e:
            log('quote fail %s: %s' % (symbol, e))
        try:
            cls._history(symbol)
        except Exception as e:
            log('history fail %s: %s' % (symbol, e))

    @classmethod
    def refresh(cls, symbols):
        """화면이 요청할 때만, 15초에 한 번 받는다."""
        with cls.lock:
            missing = [s for s in symbols if s not in cls.quotes]
            if time.time() - cls.last_refresh < QUOTE_TTL and not missing:
                return
            cls.last_refresh = time.time()
            list(cls.pool.map(cls._one, symbols))

    @classmethod
    def change(cls, symbol):
        """기간별 등락률(%). 1주·1달은 달력 기준 그 날짜 이전의 마지막 종가와 비교한다."""
        q = cls.quotes.get(symbol)
        if not q or not q.get('price'):
            return {'d': None, 'w': None, 'm': None, 'ytd': None}
        price = q['price']

        def pct(base):
            return round((price / base - 1) * 100, 2) if base else None
        out = {'d': pct(q.get('prev')), 'w': None, 'm': None, 'ytd': None}
        rows = (cls.history.get(symbol) or (None, []))[1]
        if rows:
            last = rows[-1][0]

            def before(day):
                base = None
                for d, c in rows:
                    if d > day:
                        break
                    base = c
                return base
            out['w'] = pct(before(last - timedelta(days=7)))
            month = last.month - 1 or 12
            year = last.year if last.month > 1 else last.year - 1
            out['m'] = pct(before(last.replace(year=year, month=month, day=min(last.day, 28))))
            out['ytd'] = pct(before(last.replace(year=last.year - 1, month=12, day=31)))
        return out


# ---------------------------------------------------------------- ETF 구성

class Caps:
    """시가총액. 하루 1번 야후 v7 quote로 받아 두고(쿠키+crumb 필요, chart API에는 없음),
    그 사이엔 받을 때 가격 대비 지금 가격 비율로 고친다(ADR 주식 수 환산 문제도 피함)."""
    lock = threading.Lock()
    failed_at = 0

    @staticmethod
    def _fetch(symbols):
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.addheaders = [('User-Agent', UA)]
        try:
            opener.open('https://fc.yahoo.com', timeout=10).read()
        except urllib.error.HTTPError:
            pass  # 404로 답해도 쿠키는 준다
        crumb = opener.open('https://query1.finance.yahoo.com/v1/test/getcrumb', timeout=10).read().decode().strip()
        url = ('https://query1.finance.yahoo.com/v7/finance/quote?fields=marketCap,regularMarketPrice,earningsTimestamp,earningsTimestampStart,isEarningsDateEstimate&symbols=%s&crumb=%s'
               % (urllib.parse.quote(','.join(symbols)), urllib.parse.quote(crumb)))
        rows = json.loads(opener.open(url, timeout=15).read())['quoteResponse']['result']
        out = {}
        for r in rows:
            item = {'cap': r.get('marketCap'), 'price': r.get('regularMarketPrice'), 'earn': Caps._earn(r)}
            if item['cap'] or item['earn']:
                out[r['symbol']] = item
        return out

    @staticmethod
    def _earn(r):
        """다음 실적 발표 시각. earningsTimestamp는 지난 발표일 수 있어 오늘 이후인 것 중 이른 걸 쓴다.
        11-06 확인: 엔비디아 11/18 06:00 확정, 마이크론은 ts=지난 10/1·start=12/24 추정."""
        start_of_today = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        ts, start = r.get('earningsTimestamp'), r.get('earningsTimestampStart')
        nxt = [t for t in (ts, start) if t and t >= start_of_today]
        if not nxt:
            return None
        t = min(nxt)
        return {'t': t, 'est': bool(r.get('isEarningsDateEstimate')) and t == start and t != ts}

    @classmethod
    def table(cls, symbols):
        with cls.lock:
            cache = read_json('caps_cache.json', {}) or {}
            today = datetime.now(KST).strftime('%Y-%m-%d')
            # v2 = 실적 날짜까지 받은 항목(11-06 추가). 그 전에 받은 건 다시 받는다.
            need = sorted(s for s in symbols if (cache.get(s) or {}).get('fetched') != today
                          or (cache.get(s) or {}).get('v') != 2)
            if need and time.time() - cls.failed_at > 600:
                try:
                    got = cls._fetch(need)
                    for s in need:
                        if s in got or s not in cache:
                            cache[s] = dict(got.get(s) or {'cap': None, 'price': None, 'earn': None}, fetched=today, v=2)
                    write_json('caps_cache.json', cache)
                except Exception as e:
                    cls.failed_at = time.time()
                    log('caps fail: %s' % e)
            return cache

    @staticmethod
    def now(entry, price):
        if not entry or not entry.get('cap'):
            return None
        if price and entry.get('price'):
            return entry['cap'] * price / entry['price']
        return entry['cap']


def static_version():
    """화면 파일이 바뀌면 열린 페이지가 알아서 새로고침하도록 알려 주는 값."""
    return int(max(os.path.getmtime(os.path.join(STATIC, n)) for n in os.listdir(STATIC)))


class Etf:
    lock = threading.Lock()

    @staticmethod
    def _parse(raw):
        text = raw.decode('utf-8', 'ignore')
        rows = []
        for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', text, flags=re.S):
            try:
                doc = json.loads(block)
            except ValueError:
                continue

            def walk(o):
                if isinstance(o, dict):
                    if o.get('propertyID') == 'etf:holding':
                        yield o
                    for v in o.values():
                        yield from walk(v)
                elif isinstance(o, list):
                    for v in o:
                        yield from walk(v)
            for h in walk(doc):
                extra = {a.get('propertyID'): a.get('value') for a in h.get('additionalProperty', [])}
                if extra.get('etf:holding.weight') is None:
                    continue
                rows.append({
                    'ticker': str(h.get('value') or '').upper(),
                    'name': str(h.get('name') or '').split('/')[0].strip(),
                    'rank': extra.get('etf:holding.rank') or 99,
                    'weight': float(extra['etf:holding.weight']),
                })
        rows.sort(key=lambda r: r['rank'])
        m = re.search(r'(\d{4}\.\d{2}\.\d{2}) 기준', text)
        return rows[:10], (m.group(1) if m else None)

    @classmethod
    def holdings(cls, symbol, info):
        """상위 10개 구성. 하루 1번 funetf에서 받고, 실패하면 마지막 값을 쓴다."""
        with cls.lock:
            cache = read_json('etf_cache.json', {}) or {}
            item = cache.get(symbol)
            today = datetime.now(KST).strftime('%Y-%m-%d')
            if item and item.get('fetched') == today:
                return item
            try:
                raw = http_get('https://www.funetf.co.kr/product/etf/view/%s' % info['isin'], timeout=20)
                rows, base = cls._parse(raw)
                if rows:
                    item = {'fetched': today, 'base': base, 'rows': rows}
                    cache[symbol] = item
                    write_json('etf_cache.json', cache)
            except Exception as e:
                log('etf fail %s: %s' % (symbol, e))
            return item


# ---------------------------------------------------------------- 화면 데이터

def latest_report():
    try:
        # 주간 정리(날짜w.json)는 '움직인 이유'에 쓰지 않는다: 하루 보고의 이유만.
        names = sorted(n for n in os.listdir(path('reports')) if re.fullmatch(r'\d{4}-\d{2}-\d{2}\.json', n))
    except OSError:
        return None
    return read_json(os.path.join('reports', names[-1])) if names else None


def since_added(symbol, added):
    """관심 등록 뒤 수익률(11-06 사용자). 기준 = 등록일(한국 날짜) 전 마지막 정규장 종가."""
    q = Market.quotes.get(symbol) or {}
    rows = (Market.history.get(symbol) or (None, []))[1]
    if not added or not q.get('price') or not rows:
        return None, None
    try:
        day = datetime.strptime(added, '%Y-%m-%d').date()
    except ValueError:
        return None, None
    before = [(d, c) for d, c in rows if d < day]
    if not before:
        return None, None
    d, base = before[-1]
    return round((q['price'] / base - 1) * 100, 2), {'date': d.isoformat(), 'close': base}


# 위쪽 시장 지표 줄: (이름, 야후 기호, 곱할 값, 단위). 엔화는 1엔 값이라 100엔으로 바꿔 보여 준다.
MARKETS = [
    ('달러', 'USDKRW=X', 1, '원'),
    ('엔화(100엔)', 'JPYKRW=X', 100, '원'),
    ('코스피', '^KS11', 1, ''),
    ('나스닥', '^IXIC', 1, ''),
    ('S&P 500', '^GSPC', 1, ''),
]


MARKET_MULT = {m[1]: m[2] for m in MARKETS}
CHART_DAYS = {'1m': 31, '3m': 92, '1y': 366}
WEEK_TTL = 300  # 1주 그래프(30분 봉)는 열 때만 받고 5분 동안 재사용


def market_row(name, symbol, mult, unit):
    q = Market.quotes.get(symbol) or {}
    price, prev = q.get('price'), q.get('prev')
    chg = Market.change(symbol)
    chg['d'] = round((price / prev - 1) * 100, 2) if price and prev else chg.get('d')
    return {
        'id': 'mk:' + symbol, 'kind': 'market', 'name': name, 'symbol': symbol, 'unit': unit,
        'state': q.get('state'), 'price': price * mult if price else None, 'd': chg['d'], 'chg': chg,
    }


def chart_points(symbol, rng):
    """상세 창 그래프. 1d = 마지막 거래일 분 단위, 1w = 최근 7일 30분 봉, 나머지 = 일봉 종가."""
    mult = MARKET_MULT.get(symbol, 1)
    if rng == '1d':
        prev = (Market.quotes.get(symbol) or {}).get('prev')
        return {'kind': 'intraday', 'prev': prev * mult if prev else None,
                'points': [[t, c * mult] for t, c in Market.intraday.get(symbol, [])]}
    if rng == '1w':
        try:
            pts = Market.week_points(symbol)
        except Exception as e:
            log('week chart fail %s: %s' % (symbol, e))
            pts = []
        return {'kind': 'intraday', 'prev': None, 'points': [[t, c * mult] for t, c in pts]}
    cut = datetime.now(KST).date() - timedelta(days=CHART_DAYS[rng])
    rows = (Market.history.get(symbol) or (None, []))[1]
    return {'kind': 'daily', 'points': [[d.isoformat(), c * mult] for d, c in rows if d >= cut]}


def build_data():
    holdings = read_json('holdings.json', {'accounts': []})
    watch = read_json('watchlist.json', {'sectors': []})
    etfs = read_json('etfs.json', {})

    split = {}
    symbols = {'USDKRW=X'} | {m[1] for m in MARKETS}
    for acc in holdings.get('accounts', []):
        for pos in acc.get('positions', []):
            sym = pos['symbol']
            symbols.add(sym)
            info = etfs.get(sym)
            if info and info.get('split'):
                item = Etf.holdings(sym, info)
                if item:
                    split[sym] = item
                    symbols.update(r['ticker'] for r in item['rows'] if r['ticker'])
    for sec in watch.get('sectors', []):
        symbols.update(i['symbol'] for i in sec.get('items', []))

    Market.refresh(sorted(symbols))
    fx_quote = Market.quotes.get('USDKRW=X') or {}
    fx = fx_quote.get('price')
    reasons = (latest_report() or {}).get('reasons', {})
    about = read_json('companies.json', {})

    def to_krw(q, price):
        return price * fx if q.get('currency') == 'USD' and fx else price

    tiles = {}

    def tile(key, name, symbol=None):
        if key not in tiles:
            q = Market.quotes.get(symbol or '') or {}
            tiles[key] = {
                'id': key, 'symbol': symbol, 'name': name, 'value_krw': 0.0, 'cost_krw': 0.0,
                'price': q.get('price'), 'currency': q.get('currency'), 'state': q.get('state'),
                'chg': Market.change(symbol) if symbol else {'d': None, 'w': None, 'm': None, 'ytd': None},
                'sources': [], 'brokers': [], 'reason': reasons.get(key), 'about': about.get(key),
            }
        return tiles[key]

    def add(t, value, cost, broker, label, shares=None):
        t['value_krw'] += value
        t['cost_krw'] += cost
        if broker not in t['brokers']:
            t['brokers'].append(broker)
        t['sources'].append({'label': label, 'broker': broker, 'value_krw': round(value), 'shares': shares})

    total_value = total_cost = 0.0
    quote_missing = []
    for acc in holdings.get('accounts', []):
        broker = acc.get('broker', '')
        for pos in acc.get('positions', []):
            sym = pos['symbol']
            q = Market.quotes.get(sym)
            if not q or not q.get('price'):
                quote_missing.append(sym)
                continue
            value = pos['shares'] * to_krw(q, q['price'])
            cost = float(pos.get('cost_krw', 0))
            total_value += value
            total_cost += cost
            item = split.get(sym)
            if not item:
                add(tile(sym, pos.get('name') or q.get('name'), sym), value, cost, broker,
                    '%s 직접 보유 %s주' % (broker, pos['shares']), pos['shares'])
                continue
            etf_name = pos.get('name') or sym
            used = 0.0
            for r in item['rows']:
                if not (Market.quotes.get(r['ticker']) or {}).get('price'):
                    continue
                part = r['weight'] / 100
                used += part
                add(tile(r['ticker'], r['name'], r['ticker']), value * part, cost * part, broker,
                    '%s %s 안 %.1f%%' % (broker, etf_name, r['weight']))
            if used < 1:
                add(tile('OTHER', 'ETF 기타'), value * (1 - used), cost * (1 - used), broker,
                    '%s %s 상위 10개 밖 %.1f%%' % (broker, etf_name, (1 - used) * 100))

    owned = []
    for t in tiles.values():
        value, cost = t['value_krw'], t['cost_krw']
        t['weight'] = round(value / total_value * 100, 2) if total_value else 0
        t['pl_krw'] = round(value - cost)
        t['pl_pct'] = round((value / cost - 1) * 100, 2) if cost else None
        t['breakeven_pct'] = round((cost / value - 1) * 100, 2) if value and cost else None
        t['value_krw'], t['cost_krw'] = round(value), round(cost)
        owned.append(t)
    owned.sort(key=lambda t: -t['value_krw'])

    sectors = []
    caps = Caps.table([i['symbol'] for sec in watch.get('sectors', []) for i in sec.get('items', [])]
                      + [t['symbol'] for t in owned if t.get('symbol')])
    for t in owned:
        t['earn'] = (caps.get(t.get('symbol') or '') or {}).get('earn')
    for sec in watch.get('sectors', []):
        items = []
        for i in sec.get('items', []):
            sym = i['symbol']
            q = Market.quotes.get(sym) or {}
            chg = Market.change(sym)
            chg['since'], base = since_added(sym, i.get('added'))
            items.append({
                'id': sym, 'symbol': sym, 'name': i.get('name') or q.get('name') or sym,
                'price': q.get('price'), 'currency': q.get('currency'), 'state': q.get('state'),
                'chg': chg, 'reason': reasons.get(sym), 'note': i.get('note'), 'about': about.get(sym),
                'held': sym in tiles, 'cap': Caps.now(caps.get(sym), q.get('price')),
                'earn': (caps.get(sym) or {}).get('earn'), 'added': i.get('added'), 'by': i.get('by'), 'base': base,
            })
        sectors.append({'name': sec.get('name'), 'items': items})

    ages = [time.time() - q['at'] for s, q in Market.quotes.items() if s in symbols]
    return {
        'asof': datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S'),
        'version': static_version(),
        'markets': [dict(market_row(*m), about=about.get(m[1]), reason=reasons.get(m[1])) for m in MARKETS],
        'stale': (not ages) or max(ages) > STALE_AFTER,
        'fx': {'rate': fx, 'prev': fx_quote.get('prev')},
        'holdings_updated': holdings.get('updated_at'),
        'holdings_source': holdings.get('source'),
        'quote_missing': quote_missing,
        'etf_base': {s: i.get('base') for s, i in split.items()},
        'total': {
            'value_krw': round(total_value), 'cost_krw': round(total_cost),
            'pl_krw': round(total_value - total_cost),
            'pl_pct': round((total_value / total_cost - 1) * 100, 2) if total_cost else None,
        },
        'owned': owned, 'sectors': sectors,
    }


news_cache = {}


# 원화 환율 기호로는 야후 뉴스가 안 나와서 그 통화 기호로 찾는다(11-06 확인: KRW=X·JPY=X는 나옴).
NEWS_ALIAS = {'USDKRW=X': 'KRW=X', 'JPYKRW=X': 'JPY=X'}


# 제목에 이 말이 있으면 그 종목을 직접 다룬 기사로 보고 앞에 둔다. relatedTickers만 보면 팔란티어 칸에
# 이노데이터·에어비앤비 기사가 섞였다(11-06 사용자 화면). 없는 종목은 야후 이름의 첫 단어와 티커를 쓴다.
NEWS_WORDS = {
    'GOOGL': ['Google', 'Alphabet'], 'TSM': ['TSMC', 'Taiwan Semi'], 'SPCX': ['SpaceX'], 'AMD': ['AMD'],
    'AMZN': ['Amazon', 'AWS'], 'META': ['Meta'], '005930.KS': ['Samsung'], '012450.KS': ['Hanwha'],
    '^IXIC': ['Nasdaq', 'stock', 'Wall St'], '^GSPC': ['S&P', 'stock', 'Wall St'], '^KS11': ['KOSPI', 'Korea'],
    'USDKRW=X': ['won', 'Korea', 'dollar'], 'JPYKRW=X': ['yen', 'Japan'], 'TQQQ': ['Nasdaq', 'TQQQ'],
    'WDC': ['Western Digital'], 'SNDK': ['Sandisk', 'SanDisk'], 'MU': ['Micron'],
}
news_pool = ThreadPoolExecutor(max_workers=8)
ko_cache = {}  # 기사 주소 -> (한국어 제목, 한국어 요약). 같은 기사는 다시 번역하지 않는다.


def translate_ko(text):
    """구글 번역의 무료 주소(키 없음, 공식 API 아님). 막히면 원문을 그대로 쓴다."""
    if not text:
        return text
    url = ('https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t&q='
           + urllib.parse.quote(text[:1500]))
    try:
        return ''.join(part[0] for part in json.loads(http_get(url, timeout=8))[0] if part and part[0])
    except Exception as e:
        log('translate fail: %s' % e)
        return text


def article_summary(link):
    """기사 페이지의 요약 문구(meta description). 로그인·유료 기사는 비어 있을 수 있다."""
    try:
        req = urllib.request.Request(link, headers={'User-Agent': UA})
        with urllib.request.urlopen(req, timeout=6) as r:
            page = r.read(600000).decode('utf-8', 'replace')
    except Exception:
        return ''
    for pat in (r'<meta[^>]+property="og:description"[^>]+content="([^"]*)"',
                r'<meta[^>]+name="description"[^>]+content="([^"]*)"',
                r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="(?:og:)?description"'):
        m = re.search(pat, page)
        if m and m.group(1).strip():
            return html.unescape(m.group(1)).strip()[:400]
    return ''


def korean(item):
    link = item['link']
    if link not in ko_cache:
        summary = article_summary(link)
        ko_cache[link] = (translate_ko(item['title']), translate_ko(summary) if summary else '')
    item['title_ko'], item['summary_ko'] = ko_cache[link]
    return item


def fetch_news(symbol):
    cached = news_cache.get(symbol)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    key = NEWS_ALIAS.get(symbol, symbol)
    url = ('https://query1.finance.yahoo.com/v1/finance/search?q=%s&quotesCount=0&newsCount=15'
           % urllib.parse.quote(key))
    raw = json.loads(http_get(url)).get('news', [])
    name = ((Market.quotes.get(symbol) or {}).get('name') or '').replace('.com', '').split(' ')[0]
    words = [w.lower() for w in NEWS_WORDS.get(symbol, []) + [name, symbol.split('.')[0].lstrip('^')] if len(w) > 1]
    direct, other = [], []
    for n in raw:
        link = n.get('link') or ''
        if key not in (n.get('relatedTickers') or []) or not link.startswith('https://'):
            continue
        item = {'title': n.get('title'), 'link': link, 'publisher': n.get('publisher'),
                'time': n.get('providerPublishTime')}
        title = (item['title'] or '').lower()
        (direct if any(w in title for w in words) else other).append(item)
    out = (direct + other)[:5]
    for item in out:
        item['direct'] = item in direct
    out = list(news_pool.map(korean, out))
    news_cache[symbol] = (time.time(), out)
    return out


REPORT_NAME = re.compile(r'\d{4}-\d{2}-\d{2}[wp]?')
_report_meta = {}  # 파일 이름 -> (수정 시각, 목록용 요약). 본문은 /api/report로 하나씩 준다.


def list_reports():
    """보고 목록(본문 없이): name·date·kind(daily/weekly/preview)·title, 장 마감 보고는 그날 나스닥 등락(nq)."""
    try:
        names = [n[:-5] for n in os.listdir(path('reports')) if n.endswith('.json') and REPORT_NAME.fullmatch(n[:-5])]
    except OSError:
        return []
    order = {'w': 1, 'p': 0}  # 같은 날이면 장 마감 > 주간 정리 > 미리보기
    names.sort(key=lambda n: (n[:10], order.get(n[10:], 2)), reverse=True)
    out = []
    for n in names:
        try:
            mt = os.path.getmtime(path(os.path.join('reports', n + '.json')))
        except OSError:
            continue
        hit = _report_meta.get(n)
        if not hit or hit[0] != mt:
            r = read_json(os.path.join('reports', n + '.json'))
            if not r:
                continue
            meta = {'name': n, 'date': r.get('date') or n[:10], 'title': r.get('title') or '',
                    'kind': {'w': 'weekly', 'p': 'preview'}.get(n[10:], 'daily')}
            if meta['kind'] == 'daily':
                b = read_json(os.path.join('report_input', n + '.json'), {}) or {}
                nq = next((m for m in b.get('markets', []) if m.get('symbol') == '^IXIC'), None)
                meta['nq'] = ((nq or {}).get('chg') or {}).get('d')
            hit = _report_meta[n] = (mt, meta)
        out.append(hit[1])
    return out


def one_report(name):
    if not REPORT_NAME.fullmatch(name or ''):
        return None
    return read_json(os.path.join('reports', name + '.json'))


# ---------------------------------------------------------------- 웹 서버

LOGIN_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>주식 히트맵 로그인</title>
<link rel="stylesheet" href="/style.css"></head><body class="center">
<form class="box" method="post" action="/login"><h1>주식 히트맵</h1>
<p class="err">%s</p><label for="pw">비밀번호</label>
<input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>
<button type="submit">들어가기</button></form></body></html>"""

SETUP_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>주식 히트맵 비밀번호</title>
<style>body{font:15px system-ui;margin:0;min-height:100vh;display:grid;place-items:center;background:#f3f4f4;color:#1c2024}
@media(prefers-color-scheme:dark){body{background:#17191b;color:#e6e8ea}}
form{display:grid;gap:10px;width:min(360px,90vw)}input,button{font:inherit;padding:10px}.err{color:#c43a3a}.ok{color:#23875a}</style>
</head><body><form method="post" action="/"><h1>히트맵 비밀번호 %s</h1><p class="%s">%s</p>
<p>%d자 이상으로 정하세요. 이 화면은 이 맥에서만 열리고, 변환된 값만 저장합니다.</p>
<label for="p1">새 비밀번호</label><input id="p1" name="p1" type="password" autocomplete="new-password" required>
<label for="p2">한 번 더</label><input id="p2" name="p2" type="password" autocomplete="new-password" required>
<button type="submit">저장</button></form></body></html>"""

STATIC_TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
                '.css': 'text/css; charset=utf-8'}
PRIVATE_STATIC = {'/': 'index.html', '/app.js': 'app.js'}
PUBLIC_STATIC = {'/style.css': 'style.css'}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")


class BaseHandler(BaseHTTPRequestHandler):
    server_version = 'heatmap'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, code, body, ctype, extra=None, csp=CSP):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        # no-referrer면 브라우저가 폼 전송 때 Origin을 "null"로 보내 설정 화면의 Origin 검사에 막힌다.
        self.send_header('Referrer-Policy', 'same-origin')
        if csp:
            self.send_header('Content-Security-Policy', csp)
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                        'application/json; charset=utf-8')

    def redirect(self, where, extra=None):
        self.send_bytes(303, b'', 'text/plain', [('Location', where)] + (extra or []))

    def read_form(self):
        try:
            size = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            size = 0
        if size <= 0 or size > 4096:
            self.close_connection = True
            return {}
        form = urllib.parse.parse_qs(self.rfile.read(size).decode('utf-8', 'ignore'), keep_blank_values=True)
        return {k: v[0] for k, v in form.items()}


class PublicHandler(BaseHandler):
    def token(self):
        try:
            c = SimpleCookie(self.headers.get('Cookie') or '')
        except Exception:
            return None
        return c['hm_session'].value if 'hm_session' in c else None

    def cookie(self, value, max_age):
        secure = (self.headers.get('X-Forwarded-Proto') == 'https'
                  or self.headers.get('Tailscale-Funnel-Request') is not None)
        return ('Set-Cookie', 'hm_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s'
                % (value, max_age, '; Secure' if secure else ''))

    def serve_static(self, name):
        with open(os.path.join(STATIC, name), 'rb') as f:
            body = f.read()
        self.send_bytes(200, body, STATIC_TYPES[os.path.splitext(name)[1]])

    def login_page(self, message='', code=200):
        if not Auth.has_password():
            message = message or '비밀번호가 아직 설정되지 않았습니다. 맥에서 먼저 설정하세요.'
        body = LOGIN_PAGE % html.escape(message)
        self.send_bytes(code, body.encode('utf-8'), 'text/html; charset=utf-8')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            url = urllib.parse.urlsplit(self.path)
            route = url.path
            if route in PUBLIC_STATIC:
                return self.serve_static(PUBLIC_STATIC[route])
            if route == '/login':
                return self.login_page()
            if not Auth.valid(self.token()):
                if route.startswith('/api/'):
                    return self.send_json(401, {'error': 'login'})
                if route in PRIVATE_STATIC:
                    return self.redirect('/login')
                return self.send_json(404, {'error': 'not found'})
            if route in PRIVATE_STATIC:
                return self.serve_static(PRIVATE_STATIC[route])
            if route == '/api/data':
                return self.send_json(200, build_data())
            if route == '/api/reports':
                return self.send_json(200, {'reports': list_reports()})
            if route == '/api/report':
                r = one_report(urllib.parse.parse_qs(url.query).get('name', [''])[0])
                return self.send_json(200 if r else 404, r or {'error': 'not found'})
            if route == '/api/chart':
                qs = urllib.parse.parse_qs(url.query)
                sym, rng = qs.get('symbol', [''])[0], qs.get('range', ['1d'])[0]
                # 화면에 있는 종목만(아무 기호나 받아 야후를 대신 부르는 통로가 되지 않게)
                if sym not in Market.quotes or (rng not in ('1d', '1w') and rng not in CHART_DAYS):
                    return self.send_json(400, {'error': 'symbol'})
                return self.send_json(200, chart_points(sym, rng))
            if route == '/api/news':
                sym = urllib.parse.parse_qs(url.query).get('symbol', [''])[0]
                if not SYMBOL_RE.match(sym):
                    return self.send_json(400, {'error': 'symbol'})
                try:
                    return self.send_json(200, {'news': fetch_news(sym)})
                except Exception as e:
                    log('news fail %s: %s' % (sym, e))
                    return self.send_json(200, {'news': [], 'error': '뉴스를 받지 못했습니다.'})
            return self.send_json(404, {'error': 'not found'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log(traceback.format_exc())
            try:
                self.send_json(500, {'error': 'server'})
            except OSError:
                pass

    def do_POST(self):
        try:
            route = urllib.parse.urlsplit(self.path).path
            if route == '/login':
                form = self.read_form()
                token, err = Auth.login(form.get('password', ''))
                if token:
                    return self.redirect('/', [self.cookie(token, SESSION_DAYS * 86400)])
                time.sleep(0.5)
                return self.login_page(err, 401)
            if route == '/logout':
                self.read_form()
                Auth.logout(self.token())
                return self.redirect('/login', [self.cookie('', 0)])
            self.send_json(404, {'error': 'not found'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log(traceback.format_exc())


class SetupHandler(BaseHandler):
    """127.0.0.1에만 열린다. 다른 사이트가 이 맥의 브라우저로 시도하는 경우도 Host·Origin으로 막는다."""

    def allowed(self):
        hosts = ('127.0.0.1:%d' % SETUP_PORT, 'localhost:%d' % SETUP_PORT)
        origin = self.headers.get('Origin')
        if self.headers.get('Host') not in hosts:
            return False
        return not origin or urllib.parse.urlsplit(origin).netloc in hosts

    def page(self, message='', cls='', code=200):
        word = '바꾸기' if Auth.has_password() else '정하기'
        body = SETUP_PAGE % (word, cls, html.escape(message), MIN_PASSWORD)
        self.send_bytes(code, body.encode('utf-8'), 'text/html; charset=utf-8', csp=None)

    def do_GET(self):
        if not self.allowed():
            return self.send_bytes(403, b'forbidden', 'text/plain')
        if urllib.parse.urlsplit(self.path).path != '/':
            return self.send_bytes(404, b'not found', 'text/plain')
        self.page()

    def do_POST(self):
        if not self.allowed():
            return self.send_bytes(403, b'forbidden', 'text/plain')
        form = self.read_form()
        p1, p2 = form.get('p1', ''), form.get('p2', '')
        if len(p1) < MIN_PASSWORD:
            return self.page('%d자 이상이어야 합니다.' % MIN_PASSWORD, 'err', 400)
        if p1 != p2:
            return self.page('두 칸이 다릅니다.', 'err', 400)
        Auth.set_password(p1)
        self.page('저장했습니다. 이제 이 창은 닫아도 됩니다. 다른 기기의 로그인은 모두 풀렸습니다.', 'ok')


def keep_awake():
    """덮개가 열린 동안 잠들지 않게 한다. 배터리로 쓸 때 20% 아래면 풀어 준다."""
    child = None
    while True:
        try:
            out = subprocess.run(['/usr/bin/pmset', '-g', 'batt'], capture_output=True, text=True, timeout=10).stdout
            m = re.search(r'(\d+)%', out)
            low = 'Battery Power' in out and m and int(m.group(1)) < 20
            alive = child is not None and child.poll() is None
            if low and alive:
                child.terminate()
            elif not low and not alive:
                child = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-w', str(os.getpid())])
        except Exception as e:
            log('keep_awake: %s' % e)
        time.sleep(60)


def main():
    os.makedirs(path('reports'), exist_ok=True)
    public = ThreadingHTTPServer(('127.0.0.1', PORT), PublicHandler)
    setup = ThreadingHTTPServer(('127.0.0.1', SETUP_PORT), SetupHandler)
    public.daemon_threads = setup.daemon_threads = True
    threading.Thread(target=setup.serve_forever, daemon=True).start()
    if not os.environ.get('HEATMAP_NO_CAFFEINATE'):
        threading.Thread(target=keep_awake, daemon=True).start()
    log('listening %d, setup %d' % (PORT, SETUP_PORT))
    public.serve_forever()


if __name__ == '__main__':
    main()
