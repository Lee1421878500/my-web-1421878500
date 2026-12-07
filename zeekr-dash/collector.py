#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
极氪充电数据采集服务
=====================================
零第三方依赖，只用 Python 标准库。

作用：
  1. 定时抓取车辆状态（充电功率 / 电压 / 电流 / SOC 等）
  2. 存入 SQLite，自动识别「充电开始 → 充电结束」生成充电历史
  3. 起一个网页，手机上打开就能看充电曲线和历史

启动：
  python collector.py

访问：
  电脑：http://127.0.0.1:8765
  手机（同一局域网）：http://你的电脑IP:8765
"""

import json
import os
import sqlite3
import sys
import threading
import time
import traceback
import urllib.request
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, 'config.json')
DB_FILE = os.path.join(BASE_DIR, 'zeekr.db')

DB_LOCK = threading.Lock()
STATE = {'last': None, 'error': '', 'last_fetch': 0, 'fetches': 0, 'mode': 'mock'}


# ═══════════════════════════════════════════
# 一、配置
# ═══════════════════════════════════════════
def load_config():
    if not os.path.exists(CONFIG_FILE):
        print(f'❌ 找不到配置文件：{CONFIG_FILE}')
        sys.exit(1)
    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        cfg = json.load(f)
    cfg.setdefault('mode', 'mock')
    cfg.setdefault('base_url', 'https://api-gw-toc.zeekrlife.com')
    cfg.setdefault('token', '')
    cfg.setdefault('vin', '')
    cfg.setdefault('headers', {})
    cfg.setdefault('poll_charging_sec', 60)
    cfg.setdefault('poll_idle_sec', 600)
    cfg.setdefault('web_port', 8765)
    return cfg


def log(*args):
    ts = datetime.now().strftime('%H:%M:%S')
    print(f'[{ts}]', *args, flush=True)


def f1(v, unit='', digits=1):
    """数值格式化，避免浮点精度显示成一长串"""
    if v is None:
        return '—'
    return f'{v:.{digits}f}{unit}'


def rnd(v, digits=2):
    """存库前收敛精度，避免 90.19999999999992 这类脏数据"""
    return None if v is None else round(v, digits)


# ═══════════════════════════════════════════
# 二、数据库
# ═══════════════════════════════════════════
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    soc         REAL,
    range_km    REAL,
    odometer    REAL,
    is_charging INTEGER,
    plug_in     INTEGER,
    power_kw    REAL,
    voltage_v   REAL,
    current_a   REAL,
    raw         TEXT
);
CREATE INDEX IF NOT EXISTS idx_snapshot_ts ON snapshot(ts);

CREATE TABLE IF NOT EXISTS session (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts     INTEGER NOT NULL,
    end_ts       INTEGER,
    start_soc    REAL,
    end_soc      REAL,
    energy_kwh   REAL,
    max_power_kw REAL,
    avg_power_kw REAL,
    duration_min REAL
);
"""


def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


def db():
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


# ═══════════════════════════════════════════
# 三、字段解析（不依赖具体字段名，模糊匹配）
# ═══════════════════════════════════════════
def _norm_key(k):
    return str(k).lower().replace('_', '').replace('-', '')


def deep_find(obj, names, default=None):
    """
    在任意嵌套结构里查找匹配的键。
    忽略大小写与下划线差异，这样 chargePower / charge_power / chrgingPwr 都能命中。
    """
    targets = [_norm_key(n) for n in names]

    if isinstance(obj, dict):
        for k, v in obj.items():
            if _norm_key(k) in targets:
                if isinstance(v, (int, float, str, bool)) or v is None:
                    return v
        for v in obj.values():
            r = deep_find(v, names)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = deep_find(item, names)
            if r is not None:
                return r
    return default


def to_num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    try:
        return float(v)
    except (TypeError, ValueError):
        s = str(v).strip().lower()
        if s in ('true', 'yes', 'on', 'charging'):
            return 1.0
        if s in ('false', 'no', 'off', 'idle'):
            return 0.0
        return None


def normalize(raw):
    """把接口返回的原始 JSON 转成统一的字段（真实字段名不确定，用多候选名匹配）"""
    return {
        'soc': to_num(deep_find(raw, ['soc', 'chrgSoc', 'chargeSoc', 'batterySoc', 'powerPercent', 'remainingPercent'])),
        'range_km': to_num(deep_find(raw, ['range', 'avalDist', 'availableDistance', 'rangeKm', 'remainRange', 'endurance'])),
        'odometer': to_num(deep_find(raw, ['odometer', 'totalMileage', 'mileage', 'totalDistance'])),
        'is_charging': to_num(deep_find(raw, ['isCharging', 'charging', 'chrgSts', 'chargeStatus', 'chargingState'])),
        'plug_in': to_num(deep_find(raw, ['plugIn', 'gunStatus', 'chargeGunStatus', 'connected', 'plugConnected'])),
        'power_kw': to_num(deep_find(raw, ['chargePower', 'chargingPower', 'chrgPwr', 'power', 'chargePwr'])),
        'voltage_v': to_num(deep_find(raw, ['chargeVoltage', 'voltage', 'chrgVol', 'chargeVol'])),
        'current_a': to_num(deep_find(raw, ['chargeCurrent', 'current', 'chrgCur', 'chargeCur'])),
    }


# ═══════════════════════════════════════════
# 四、数据获取
# ═══════════════════════════════════════════
def http_get(url, headers, timeout=20):
    req = urllib.request.Request(url, headers=headers, method='GET')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


# 采集时依次尝试的接口（哪个能通就用哪个的数据）
LIVE_ENDPOINTS = [
    '/ms-vehicle-status/api/v1.0/vehicle/status/latest',
    '/ms-vehicle-status/api/v1.0/vehicle/status/qrvs',
]


def fetch_live(cfg):
    headers = dict(cfg.get('headers') or {})
    token = (cfg.get('token') or '').strip()
    if token:
        headers.setdefault('authorization', token)

    vin = (cfg.get('vin') or '').strip()
    last_err = ''
    collected = {}

    for path in LIVE_ENDPOINTS:
        url = cfg['base_url'].rstrip('/') + path
        if vin:
            url += ('&' if '?' in url else '?') + 'vin=' + urllib.parse.quote(vin)
        try:
            data = http_get(url, headers)
            collected[path] = data
            # 只要解析到 SOC 就认为这个接口有效，可以提前结束
            n = normalize(data)
            if n.get('soc') is not None:
                return data, collected
        except urllib.error.HTTPError as e:
            last_err = f'HTTP {e.code} @ {path}'
        except Exception as e:
            last_err = f'{type(e).__name__}: {e} @ {path}'

    if collected:
        return collected, collected
    raise RuntimeError(last_err or '所有接口均失败')


# ── 模拟数据：模拟一次完整快充过程，方便先验证链路 ──
MOCK = {
    'soc': 22.0,
    'phase': 0,
    'charging': True,
    'odometer': 31250.0,
}


def fetch_mock(cfg):
    """模拟一条真实感较强的充电曲线：低电量功率高，高电量功率衰减"""
    soc = MOCK['soc']

    if MOCK['charging']:
        soc = round(min(95.0, soc + 1.8), 1)
        if soc >= 95.0:
            MOCK['charging'] = False
    else:
        # 充满后「过一会」重置，开始新一轮，便于反复观察
        MOCK['phase'] += 1
        if MOCK['phase'] >= 3:
            MOCK['soc'] = 20.0
            MOCK['charging'] = True
            MOCK['phase'] = 0
        soc = MOCK['soc']

    MOCK['soc'] = soc

    charging = MOCK['charging']
    if charging:
        if soc < 50:
            power = 112.0 + (soc % 3) * 0.8      # 低谷段功率最高
        elif soc < 80:
            power = 72.0 - (soc - 50) * 0.9
        else:
            power = 36.0 - (soc - 80) * 1.4
        power = max(8.0, power)
        voltage = 405.0 + (soc - 50) * 0.35      # 老款 001 是 400V 平台
        current = power * 1000 / voltage
    else:
        power, voltage, current = 0.0, 400.0, 0.0

    return {
        'mock': True,
        'soc': soc,
        'range': round(300 + soc * 2.4, 1),
        'odometer': round(MOCK['odometer'] + soc * 0.1, 1),
        'isCharging': charging,
        'plugIn': True,
        'chargePower': round(power, 1),
        'chargeVoltage': round(voltage, 1),
        'chargeCurrent': round(current, 1),
    }


# ═══════════════════════════════════════════
# 五、存储 + 充电会话管理
# ═══════════════════════════════════════════
def save_snapshot(n, raw):
    now = int(time.time())
    with DB_LOCK:
        conn = db()
        try:
            conn.execute(
                '''INSERT INTO snapshot
                   (ts, soc, range_km, odometer, is_charging, plug_in, power_kw, voltage_v, current_a, raw)
                   VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (now, rnd(n['soc'], 1), rnd(n['range_km'], 1), rnd(n['odometer'], 1),
                 n['is_charging'], n['plug_in'],
                 rnd(n['power_kw'], 1), rnd(n['voltage_v'], 1), rnd(n['current_a'], 1),
                 json.dumps(raw, ensure_ascii=False)[:20000])
            )
            conn.commit()
            manage_session(conn, now, n)
            conn.commit()
        finally:
            conn.close()


def manage_session(conn, now, n):
    """检测充电状态变化，自动创建/结束充电会话"""
    charging = bool(n['is_charging']) and (n['power_kw'] or 0) > 0.3
    row = conn.execute('SELECT * FROM session ORDER BY id DESC LIMIT 1').fetchone()
    open_session = row if (row and row['end_ts'] is None) else None

    if charging and not open_session:
        conn.execute(
            'INSERT INTO session (start_ts, start_soc, max_power_kw) VALUES (?,?,?)',
            (now, rnd(n['soc'], 1), rnd(n['power_kw'], 1))
        )
        log(f'🔌 开始充电，起始 SOC {f1(n["soc"], "%")}')

    elif charging and open_session:
        conn.execute(
            'UPDATE session SET end_soc=?, max_power_kw=MAX(COALESCE(max_power_kw,0),?) WHERE id=?',
            (n['soc'], n['power_kw'], open_session['id'])
        )

    elif (not charging) and open_session:
        duration = (now - open_session['start_ts']) / 60.0
        avg = conn.execute(
            'SELECT AVG(power_kw) AS a FROM snapshot WHERE ts>=? AND ts<=? AND power_kw>0.3',
            (open_session['start_ts'], now)
        ).fetchone()['a']
        start_soc = open_session['start_soc'] or 0
        end_soc = n['soc'] or start_soc
        # 粗略估算电量：按主流 100kWh 电池
        energy = max(0.0, (end_soc - start_soc) / 100.0 * 100.0)
        conn.execute(
            '''UPDATE session SET end_ts=?, end_soc=?, energy_kwh=?, avg_power_kw=?, duration_min=?
               WHERE id=?''',
            (now, end_soc, round(energy, 2), round(avg or 0, 1), round(duration, 1), open_session['id'])
        )
        log(f'✅ 充电结束：{f1(start_soc, "%", 0)} → {f1(end_soc, "%", 0)}，用时 {round(duration, 1)} 分钟')


# ═══════════════════════════════════════════
# 六、采集循环
# ═══════════════════════════════════════════
def collector_loop(cfg):
    mode = cfg['mode']
    STATE['mode'] = mode
    log(f'采集模式：{mode}' + ('' if mode == 'live' else '（模拟数据，用于先跑通链路）'))

    while True:
        interval = cfg['poll_idle_sec']
        try:
            if mode == 'live':
                raw, _ = fetch_live(cfg)
            else:
                raw = fetch_mock(cfg)

            n = normalize(raw)
            save_snapshot(n, raw)

            STATE['last'] = n
            STATE['error'] = ''
            STATE['last_fetch'] = int(time.time())
            STATE['fetches'] += 1

            if n['is_charging'] and (n['power_kw'] or 0) > 0.3:
                interval = cfg['poll_charging_sec']
                log(f'⚡ 充电中 SOC {f1(n["soc"], "%")} · {f1(n["power_kw"], "kW")} · {f1(n["voltage_v"], "V", 0)}')
            else:
                log(f'💤 未充电 SOC {f1(n["soc"], "%")} · 里程 {f1(n["odometer"], "", 0)}')

        except Exception as e:
            STATE['error'] = f'{type(e).__name__}: {e}'
            log('❌ 采集失败：', STATE['error'])
            interval = 30

        # 模拟模式加快节奏，方便几分钟内看到完整曲线
        if mode != 'live':
            interval = 6
        time.sleep(interval)


# ═══════════════════════════════════════════
# 七、Web 服务
# ═══════════════════════════════════════════
PAGE = r'''<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>极氪充电数据</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
  background:#0a0e17;color:#e8edf7;padding:16px;font-size:15px}
.wrap{max-width:980px;margin:0 auto}
h1{font-size:20px;margin-bottom:4px}
.sub{font-size:12px;color:#7a879c;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:18px}
.card{background:#141c2b;border:1px solid rgba(255,255,255,.08);border-radius:12px;padding:14px}
.card .k{font-size:12px;color:#7a879c;margin-bottom:6px}
.card .v{font-size:26px;font-weight:800}
.card .v small{font-size:13px;font-weight:600;color:#7a879c;margin-left:3px}
.on{color:#34d399}.off{color:#64748b}
.box{background:#141c2b;border:1px solid rgba(255,255,255,.08);border-radius:12px;padding:16px;margin-bottom:18px}
.box h2{font-size:15px;margin-bottom:12px;font-weight:700}
canvas{max-height:300px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:9px 6px;text-align:left;border-bottom:1px solid rgba(255,255,255,.06)}
th{color:#7a879c;font-weight:600;font-size:12px}
.err{background:#3b1d1d;border-color:#7f1d1d;color:#fca5a5}
</style></head>
<body><div class="wrap">
<h1>极氪充电数据</h1>
<div class="sub" id="sub">加载中…</div>

<div id="errBox"></div>

<div class="grid" id="cards"></div>

<div class="box">
  <h2>本次充电曲线</h2>
  <canvas id="curve"></canvas>
</div>

<div class="box">
  <h2>充电历史</h2>
  <table id="hist"><thead><tr>
    <th>开始</th><th>时长</th><th>SOC</th><th>充入</th><th>峰值功率</th><th>均功率</th>
  </tr></thead><tbody></tbody></table>
</div>
</div>
<script>
let chart=null;
function fmt(ts){if(!ts)return '-';const d=new Date(ts*1000);
  return `${d.getMonth()+1}/${d.getDate()} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;}
function n(v,u='',d=1){return v==null?'—':(typeof v==='number'?v.toFixed(d):v)+u;}

async function tick(){
  try{
    const r=await fetch('/api/all');const d=await r.json();
    const s=d.last;

    document.getElementById('sub').textContent =
      `模式：${d.mode} · 最近采集 ${fmt(d.last_fetch)} · 累计 ${d.fetches} 次`;

    const eb=document.getElementById('errBox');
    eb.innerHTML = d.error ? `<div class="box err">⚠️ ${d.error}</div>` : '';

    const chg = s && s.is_charging && (s.power_kw||0)>0.3;
    document.getElementById('cards').innerHTML = `
      <div class="card"><div class="k">电量 SOC</div><div class="v">${n(s&&s.soc,'%',1)}</div></div>
      <div class="card"><div class="k">充电功率</div><div class="v">${n(s&&s.power_kw,'kW',1)}</div></div>
      <div class="card"><div class="k">充电电压</div><div class="v">${n(s&&s.voltage_v,'V',0)}</div></div>
      <div class="card"><div class="k">充电电流</div><div class="v">${n(s&&s.current_a,'A',0)}</div></div>
      <div class="card"><div class="k">续航</div><div class="v">${n(s&&s.range_km,'km',0)}</div></div>
      <div class="card"><div class="k">状态</div><div class="v ${chg?'on':'off'}">${chg?'充电中':'未充电'}</div></div>`;

    // 曲线（最近 200 条）
    const pts=d.series||[];
    const labels=pts.map(p=>fmt(p.ts));
    const datasets=[{label:'功率 kW',data:pts.map(p=>p.power_kw),borderColor:'#a855f7',
      backgroundColor:'rgba(168,85,247,.15)',fill:true,tension:.3,pointRadius:0,borderWidth:2}];
    if(chart){
      chart.data.labels=labels;chart.data.datasets=datasets;chart.update('none');
    }else{
      const cfg={
        type:'line',
        data:{labels:labels,datasets:datasets},
        options:{
          responsive:true,
          animation:false,
          interaction:{intersect:false,mode:'index'},
          plugins:{legend:{labels:{color:'#9aa7bd'}}},
          scales:{
            x:{ticks:{color:'#64748b',maxTicksLimit:8},grid:{color:'rgba(255,255,255,.05)'}},
            y:{ticks:{color:'#64748b'},grid:{color:'rgba(255,255,255,.05)'}}
          }
        }
      };
      chart=new Chart(document.getElementById('curve'),cfg);
    }

    // 历史
    const tb=document.querySelector('#hist tbody');
    tb.innerHTML=(d.sessions||[]).map(x=>`<tr>
      <td>${fmt(x.start_ts)}</td>
      <td>${x.duration_min!=null?Math.round(x.duration_min)+' 分':'进行中'}</td>
      <td>${n(x.start_soc,'%',0)} → ${n(x.end_soc,'%',0)}</td>
      <td>${n(x.energy_kwh,' kWh',1)}</td>
      <td>${n(x.max_power_kw,' kW',1)}</td>
      <td>${n(x.avg_power_kw,' kW',1)}</td></tr>`).join('')
      || '<tr><td colspan="6" style="color:#64748b">暂无记录</td></tr>';

  }catch(e){console.error(e);}
}
tick();setInterval(tick,5000);
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split('?')[0]
        try:
            if path in ('/', '/index.html'):
                return self._send(200, PAGE, 'text/html; charset=utf-8')
            if path == '/api/all':
                return self._send(200, json.dumps(api_all(), ensure_ascii=False))
            return self._send(404, json.dumps({'error': 'not found'}))
        except Exception as e:
            return self._send(500, json.dumps({'error': str(e)}, ensure_ascii=False))

    def log_message(self, *args):
        pass  # 静音 HTTP 访问日志，避免刷屏


def api_all():
    with DB_LOCK:
        conn = db()
        try:
            # 只取最近一次「充电开始」之后的曲线
            last = conn.execute('SELECT * FROM session ORDER BY id DESC LIMIT 1').fetchone()
            series = []
            if last:
                rows = conn.execute(
                    'SELECT ts, soc, power_kw, voltage_v, current_a FROM snapshot WHERE ts>=? ORDER BY ts',
                    (last['start_ts'],)
                ).fetchall()
                series = [dict(r) for r in rows][-200:]
            else:
                rows = conn.execute(
                    'SELECT ts, soc, power_kw, voltage_v, current_a FROM snapshot ORDER BY ts DESC LIMIT 200'
                ).fetchall()
                series = [dict(r) for r in reversed(rows)]

            sessions = [dict(r) for r in conn.execute(
                'SELECT * FROM session ORDER BY id DESC LIMIT 20').fetchall()]
        finally:
            conn.close()

    return {
        'mode': STATE['mode'],
        'error': STATE['error'],
        'last_fetch': STATE['last_fetch'],
        'fetches': STATE['fetches'],
        'last': STATE['last'],
        'series': series,
        'sessions': sessions,
    }


def guess_lan_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


def main():
    cfg = load_config()
    init_db()

    log('═' * 50)
    log('极氪充电数据采集服务启动')
    log('═' * 50)

    t = threading.Thread(target=collector_loop, args=(cfg,), daemon=True)
    t.start()

    port = cfg['web_port']
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)

    log('')
    log(f'📱 电脑访问：http://127.0.0.1:{port}')
    log(f'📱 手机访问（同一 WiFi）：http://{guess_lan_ip()}:{port}')
    log('   按 Ctrl+C 停止')
    log('')

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log('已停止')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        traceback.print_exc()
        input('\n出错了，按回车退出...')
