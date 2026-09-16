# =====================================================================
#  工数打刻 M5Dial 版   UIFlow2 / MicroPython v1.27 (M5STACK_Dial)
# ---------------------------------------------------------------------
#  スマホなしで単体動作する打刻端末。
#    - 内蔵 RFID でカードを読み、社員 / 案件 / 工程 / 休憩 を打刻する
#    - 打刻は /flash/kosu_queue.jsonl に追記し、Wi-Fi があれば GAS へ送る
#    - 圏外や電源断でもキューは残り、次に繋がったときまとめて送られる
#
#  設定ファイル(PC の tools/dial_setup.py で書き込む):
#    /flash/kosu_cfg.json   {"url": "...exec", "token": "..."}
#
#  通信の作法(実機で確認済み):
#    GAS は POST を 302 で返し、結果は Location への GET で取る。
#    POST で追うと 405 になるので、必ず GET で追うこと。
# =====================================================================

import gc, esp32


def hp(tag):
    """ヒープの内訳を出す。TLS は ESP-IDF 側のヒープを使うので、
    mpy free だけ見ていても足りるかどうか分からない。"""
    try:
        i = esp32.idf_heap_info(esp32.HEAP_DATA)
        gc.collect()
        print('heap %-9s idf=%6d largest=%6d mpy=%6d'
              % (tag, sum(r[1] for r in i), max(r[2] for r in i), gc.mem_free()))
    except Exception:
        pass


import machine, network, socket, ssl, json, os, time

# M5 系は「あとで」読み込む。
# Wi-Fi は ESP-IDF ヒープを 48〜66KB 確保するが、確保できる量は
# そのとき空いている連続領域に左右される。M5 を先に読み込んでから
# Wi-Fi を張ると残りが 35KB まで落ち、mbedTLS(合計40KB前後が必要)が
# ENOMEM で失敗する。Wi-Fi を先に張れば全部載せても 52KB 残る。
M5 = Widgets = Speaker = BtnA = RFID = Rotary = None
FONT_JA = FONT_S = FONT_N = None


def load_ui():
    """Wi-Fi 接続後に呼ぶこと。順序を逆にすると通信できなくなる。"""
    global M5, Widgets, Speaker, BtnA, RFID, Rotary, FONT_JA, FONT_S, FONT_N
    import M5 as _M5
    from M5 import Widgets as _W, Speaker as _Sp, BtnA as _B
    from hardware import RFID as _R, Rotary as _Ro
    M5, Widgets, Speaker, BtnA, RFID, Rotary = _M5, _W, _Sp, _B, _R, _Ro
    FONT_JA = Widgets.FONTS.EFontJA24      # 日本語。24px しか無い
    FONT_S = Widgets.FONTS.Montserrat14    # 英数字の小さい行
    FONT_N = Widgets.FONTS.DejaVu24        # 経過時間などの数字

CFG_PATH   = '/flash/kosu_cfg.json'
CARDS_PATH = '/flash/kosu_cards.json'
STATE_PATH = '/flash/kosu_state.json'
QUEUE_PATH = '/flash/kosu_queue.jsonl'
WIFI_PATH  = '/flash/kosu_wifi.json'   # 一度繋がった接続先のパスワード

TZ = 9 * 3600            # JST。表示にだけ使う。保存と送信は UTC
POLL_MS = 120            # RFID ポーリング間隔
DEBOUNCE_MS = 8000       # 同じカードの連打を無視する時間
SYNC_EVERY = 60          # 秒。定期同期の間隔

BG      = 0x101018
RING_BG = 0x2a2a3a
GREEN   = 0x1e6b4a
AMBER   = 0xa8730f
BLUE    = 0x2f5d8a
PURPLE  = 0x6b3fa0
RED     = 0xb3372e
WHITE   = 0xffffff
GREY    = 0x7f8fa6

CX = CY = 120
R_IN, R_OUT = 96, 114

UNSET = ''              # 社員・案件が未設定のときの値。集計側でも空文字で通す
NAME_UNSET = '未設定'
GUEST_ID = 'guest'      # 未登録カードの持ち主。人ごとに分けず1つにまとめる
GUEST_NAME = 'ゲスト'
ASSIGN_WINDOW = 8       # 未登録カードのあと、登録メニューに入れる猶予(秒)

KIND_JA = {'employee': '社員', 'project': '案件', 'process': '工程', 'break': '休憩'}
KIND_COLOR = {'employee': BLUE, 'project': PURPLE, 'process': GREEN, 'break': AMBER}


# ------------------------------------------------------------ 小物
def jload(path, default):
    try:
        f = open(path)
        v = json.load(f)
        f.close()
        return v
    except Exception:
        return default


def jsave(path, obj):
    try:
        f = open(path, 'w')
        json.dump(obj, f)
        f.close()
        return True
    except Exception as e:
        print('save failed', path, e)
        return False


def iso(t=None):
    """UTC の ISO8601。スマホ版が送る形式と揃える。"""
    tm = time.gmtime(t if t is not None else time.time())
    return '%04d-%02d-%02dT%02d:%02d:%02d.000Z' % (tm[0], tm[1], tm[2], tm[3], tm[4], tm[5])


def hhmm(t):
    tm = time.localtime(t + TZ)
    return '%02d:%02d' % (tm[3], tm[4])


def dur(sec):
    sec = max(0, int(sec))
    return '%d:%02d:%02d' % (sec // 3600, sec % 3600 // 60, sec % 60)


def hexs(b):
    return ':'.join('%02x' % x for x in b)


def uid_candidates(raw):
    """読み取りバッファから、UID としてあり得る表記を短い順に返す。

    read_card_uid() は常に 10 バイトのバッファを返すが、実際の UID は
    4 バイト(MIFARE Classic)か 7 バイト(NTAG)。しかも**前に読んだカードの
    残骸がバッファに残る**ことがあり、末尾の 0 を見るだけでは長さを誤る。
    実際、4 バイトの d2:c1:30:54 を NTAG の直後に読むと
    d2:c1:30:54:85:21:90 になっていた。
    そこで長さを決め打ちせず、4→7→10 の順に既知のカードと突き合わせる。
    """
    b = list(raw)
    out = []
    for n in (4, 7, 10):
        if len(b) >= n:
            out.append(hexs(b[:n]))
    if not out:
        out.append(hexs(b))
    return out


def uid_str(raw):
    """新規登録時の推定表記。末尾の 0 を落とした長さを採用する。"""
    b = list(raw)
    if len(b) > 4 and not any(b[4:]):
        b = b[:4]
    elif len(b) > 7 and not any(b[7:]):
        b = b[:7]
    return hexs(b)


def trim_uid_key(u):
    """保存済みの 0 埋め UID を、正しい長さに直す。"""
    p = u.split(':')
    if len(p) > 4 and all(x == '00' for x in p[4:]):
        return ':'.join(p[:4])
    if len(p) > 7 and all(x == '00' for x in p[7:]):
        return ':'.join(p[:7])
    return u


def beep(f, ms=80):
    if Speaker is None:
        return
    try:
        Speaker.tone(f, ms)
    except Exception:
        pass


# ------------------------------------------------------------ HTTP(GAS 用)
def _req(host, path, body, ctype='text/plain'):
    ai = socket.getaddrinfo(host, 443)[0][-1]
    sk = socket.socket()
    sk.settimeout(20)
    sk.connect(ai)
    sk = ssl.wrap_socket(sk, server_hostname=host)
    if body is None:
        sk.write(('GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n'
                  % (path, host)).encode())
    else:
        # Content-Length は「バイト数」。文字数で数えると日本語が入った瞬間に
        # 本文が途中で切られ、受け側で JSON パースエラーになる。
        bb = body.encode('utf-8') if isinstance(body, str) else body
        sk.write(('POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: %s\r\n'
                  'Content-Length: %d\r\nConnection: close\r\n\r\n'
                  % (path, host, ctype, len(bb))).encode())
        sk.write(bb)
    buf = b''
    while True:
        d = sk.read(1024)
        if not d:
            break
        buf += d
        if len(buf) > 20000:
            break
    sk.close()
    h, _, b = buf.partition(b'\r\n\r\n')
    return h.decode('utf-8', 'replace'), b


def _hdr(h, name):
    for line in h.split('\r\n')[1:]:
        if line.lower().startswith(name.lower() + ':'):
            return line.split(':', 1)[1].strip()
    return None


def _code(h):
    try:
        return int(h.split(' ')[1])
    except Exception:
        return 0


def _dechunk(b):
    out = b''
    while b:
        i = b.find(b'\r\n')
        if i < 0:
            break
        try:
            n = int(b[:i].split(b';')[0], 16)
        except Exception:
            return b
        if n == 0:
            break
        out += b[i + 2:i + 2 + n]
        b = b[i + 2 + n + 2:]
    return out


MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
          'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def clock_ok():
    return time.gmtime()[0] >= 2024


def set_clock_from_http(d):
    """HTTP の Date ヘッダ(GMT)で時計を合わせる。
    ntptime は ESP-IDF ヒープを19KB確保したまま返さず、その後の TLS が
    ENOMEM になる。どうせ GAS と通信するので、その応答で合わせる。"""
    try:
        p = d.split(' ')                    # 'Mon, 08 Sep 2026 01:23:45 GMT'
        yr, mon, day = int(p[3]), MONTHS.index(p[2]) + 1, int(p[1])
        hh, mm, ss = [int(x) for x in p[4].split(':')]
        machine.RTC().datetime((yr, mon, day, 0, hh, mm, ss, 0))
        return True
    except Exception as e:
        print('clock parse failed:', e)
        return False


def gas_post(url, payload):
    """GAS へ POST し、302 は GET で追って JSON を返す。失敗時は None。"""
    try:
        host = url.split('/')[2]
        path = url[url.index(host) + len(host):]
        gc.collect()
        h, b = _req(host, path, json.dumps(payload))
        if not clock_ok():
            d = _hdr(h, 'Date')
            if d and set_clock_from_http(d):
                print('clock set from HTTP Date')
        if _code(h) in (301, 302, 303, 307):
            loc = _hdr(h, 'Location')
            lhost = loc.split('/')[2]
            lpath = loc[loc.index(lhost) + len(lhost):]
            gc.collect()
            h, b = _req(lhost, lpath, None)
        if (_hdr(h, 'Transfer-Encoding') or '').lower() == 'chunked':
            b = _dechunk(b)
        if _code(h) != 200:
            print('gas http', _code(h))
            return None
        return json.loads(b.decode('utf-8', 'replace'))
    except Exception as e:
        print('gas error:', type(e).__name__, e)
        return None
    finally:
        gc.collect()


# ------------------------------------------------------------ ネットワーク
#
# いま使う1件は NVS(ssid0/pswd0)。起動時はまずこれを試す。
# 過去に繋がった分は WIFI_PATH に新しい順で残す。保存済みの接続先を
# 選び直したときはパスワードを聞かず、そのまま繋ぐ。
MAX_KNOWN = 8


def wifi_known():
    """[[ssid, pw], ...] 最後に繋がったものが先頭。"""
    out = []
    v = jload(WIFI_PATH, [])
    if isinstance(v, list):
        for it in v:
            try:
                if it[0]:
                    out.append([it[0], it[1]])
            except Exception:
                pass
    return out


def wifi_password(ssid):
    for s, pw in wifi_known():
        if s == ssid:
            return pw
    return None


def wifi_remember(ssid, pw):
    """繋がった接続先を覚える。次からパスワードを入れ直さなくていい。"""
    if not ssid:
        return
    ks = [x for x in wifi_known() if x[0] != ssid]
    ks.insert(0, [ssid, pw])
    jsave(WIFI_PATH, ks[:MAX_KNOWN])


def wifi_store_current(ssid, pw):
    """次の起動でまずここに繋ぐ。"""
    try:
        nvs = esp32.NVS('uiflow')
        nvs.set_str('ssid0', ssid)
        nvs.set_str('pswd0', pw)
        nvs.commit()
    except Exception as e:
        print('nvs save:', e)


def wifi_current():
    try:
        nvs = esp32.NVS('uiflow')
        return nvs.get_str('ssid0'), nvs.get_str('pswd0')
    except Exception:
        return '', ''


def wifi_try(w, ssid, pw, timeout):
    """繋がったら覚えて True。重ねて connect すると
    「Wifi Internal State Error」になるので、先に必ず切る。"""
    try:
        w.disconnect()
    except Exception:
        pass
    try:
        w.connect(ssid, pw)
    except Exception as e:
        print('connect failed:', ssid, e)
        return False
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout * 1000:
        if w.isconnected():
            wifi_remember(ssid, pw)
            return True
        time.sleep_ms(200)
    return False


def wifi_connect(timeout=20, roam=False):
    """roam=True なら、保存済みの別の接続先が見えていればそちらに繋ぐ。
    スキャンで数秒止まるので、起動時と復帰時だけ True にすること。"""
    w = network.WLAN(network.STA_IF)
    w.active(True)
    if w.isconnected():
        return True
    ssid, pw = wifi_current()
    if ssid and wifi_try(w, ssid, pw, timeout):
        return True
    if not roam:
        return False
    ks = [x for x in wifi_known() if x[0] != ssid]
    if not ks:
        return False
    near = wifi_scan()
    for s, p in ks:
        if s not in near:
            continue
        print('wifi roam ->', s)
        if wifi_try(w, s, p, 12):
            wifi_store_current(s, p)
            return True
    return False


# ------------------------------------------------------------ Wi-Fi 設定
#
# SSID は本体のダイヤルで選び、パスワードだけスマホから入れる。
# 240x240 の丸画面で文字入力をさせないための作り。
# 手順: 本体で SSID を選ぶ → 本体が AP を立てる → スマホをその AP に繋いで
#       http://192.168.4.1 を開き、パスワードを入れる → 本体が保存して再起動。

AP_SSID = 'kosu-dial'


def ap_password():
    """MAC から作る固定のAPパスワード。画面に出して読んでもらう。
    開放APにすると近くの誰でも設定画面を触れてしまうので WPA2 にする。"""
    try:
        mac = network.WLAN(network.STA_IF).config('mac')
        return '%08d' % (int.from_bytes(mac[3:6], 'big') % 100000000)
    except Exception:
        return '12345678'


def wifi_scan():
    """周囲の SSID を電波の強い順に返す。

    先に disconnect() しておくこと。保存済み SSID が存在しないと
    ドライバが再接続を試み続け、その間 scan() が空を返す。
    つまり「接続先を間違えたときほど一覧が出ない」ことになる。
    """
    w = network.WLAN(network.STA_IF)
    w.active(True)
    try:
        w.disconnect()
    except Exception:
        pass
    time.sleep(2)
    best = {}
    nets = []
    for attempt in range(3):
        try:
            nets = w.scan()
        except Exception as e:
            print('scan failed:', e)
            nets = []
        if nets:
            break
        time.sleep(2)
    try:
        for n in nets:
            try:
                ssid = n[0].decode('utf-8')
            except Exception:
                continue
            if not ssid:
                continue
            if ssid not in best or n[3] > best[ssid]:
                best[ssid] = n[3]
    except Exception as e:
        print('scan parse failed:', e)
    return sorted(best.keys(), key=lambda k: -best[k])


def _page(ssid, msg=''):
    return ("""<!DOCTYPE html><html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>M5Dial Wi-Fi設定</title>
<style>body{font-family:system-ui,sans-serif;background:#f2f4f1;color:#161b18;
margin:0;padding:20px;max-width:420px}h1{font-size:17px;letter-spacing:.1em}
label{display:block;font-size:13px;color:#5c6661;margin:14px 0 4px}
input{width:100%%;font-size:16px;padding:11px;border:1px solid #d7ddd8;border-radius:8px;
box-sizing:border-box}button{width:100%%;margin-top:16px;padding:14px;font-size:16px;
border:0;border-radius:10px;background:#1e6b4a;color:#fff}
.m{margin-top:14px;font-size:14px;color:#b3372e}
.n{margin-top:18px;font-size:12px;color:#5c6661;line-height:1.7}</style>
<h1>M5Dial Wi-Fi設定</h1>
<form method="POST" action="/">
<label>接続先(本体で選んだもの。変更もできます)</label>
<input name="s" value="%s" autocapitalize="off" autocomplete="off">
<label>パスワード</label>
<input name="p" type="password" autocapitalize="off" autocomplete="off">
<button type="submit">保存して接続</button></form>
<div class="m">%s</div>
<div class="n">保存すると本体が再起動し、この設定用の電波は消えます。
スマホは元のWi-Fiに戻してください。</div>""" % (ssid, msg))


def _unquote(v):
    """application/x-www-form-urlencoded を戻す。"""
    v = v.replace('+', ' ')
    out = ''
    i = 0
    while i < len(v):
        if v[i] == '%' and i + 2 < len(v):
            try:
                out += chr(int(v[i + 1:i + 3], 16))
                i += 3
                continue
            except Exception:
                pass
        out += v[i]
        i += 1
    # UTF-8 のパーセントエンコードを戻す
    try:
        return bytes([ord(c) for c in out]).decode('utf-8')
    except Exception:
        return out


def _form(body):
    d = {}
    for kv in body.split('&'):
        if '=' in kv:
            k, _, v = kv.partition('=')
            d[k] = _unquote(v)
    return d


def wifi_portal(scr, ssid, msg=''):
    """AP を立ててパスワード入力を待つ。保存できたら True。"""
    pw_ap = ap_password()
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    try:
        ap.config(essid=AP_SSID, password=pw_ap, authmode=3)
    except Exception as e:
        print('ap config:', e)
        try:
            ap.config(essid=AP_SSID, password=pw_ap)
        except Exception:
            pass

    scr.wipe()
    scr.ring(BLUE)
    scr.line(0, 'WIFI SETUP', GREY, FONT_S, 14)
    scr.line(1, AP_SSID, WHITE)
    scr.line(2, pw_ap, WHITE)
    scr.line(3, '192.168.4.1', GREY)
    scr.line(4, ssid[:12], GREY)
    print('portal: ap=%s pw=%s target=%s' % (AP_SSID, pw_ap, ssid))

    srv = socket.socket()
    try:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except Exception:
        pass
    srv.settimeout(1)
    srv.bind(('0.0.0.0', 80))
    srv.listen(1)

    saved = False
    t0 = time.ticks_ms()
    while not saved and time.ticks_diff(time.ticks_ms(), t0) < 300000:   # 5分で諦める
        try:
            cl, addr = srv.accept()
        except Exception:
            if BtnA is not None:
                try:
                    M5.update()
                    if BtnA.wasClicked():
                        break                      # ボタンで中止
                except Exception:
                    pass
            continue
        try:
            cl.settimeout(5)
            req = cl.recv(2048).decode('utf-8', 'replace')
            head, _, body = req.partition('\r\n\r\n')
            if head.startswith('POST'):
                f = _form(body)
                new_ssid = f.get('s', '').strip()
                new_pw = f.get('p', '')
                if new_ssid:
                    wifi_store_current(new_ssid, new_pw)
                    wifi_remember(new_ssid, new_pw)
                    saved = True
                    html = ('<!DOCTYPE html><meta charset="utf-8">'
                            '<body style="font-family:system-ui;padding:24px">'
                            '<h2>保存しました</h2><p>本体を再起動して接続します。</p>'
                            '<p>スマホは元のWi-Fiに戻してください。</p>')
                else:
                    html = _page(ssid, 'SSID が空です')
            else:
                html = _page(ssid, msg)
            b = html.encode('utf-8')
            cl.send(b'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n'
                    b'Content-Length: ' + str(len(b)).encode() + b'\r\nConnection: close\r\n\r\n')
            cl.send(b)
        except Exception as e:
            print('portal req:', e)
        finally:
            try:
                cl.close()
            except Exception:
                pass

    try:
        srv.close()
    except Exception:
        pass
    ap.active(False)
    return saved


def ntp_sync():
    try:
        import ntptime
        ntptime.settime()          # RTC は UTC のまま。表示時に TZ を足す
        return True
    except Exception as e:
        print('ntp failed:', e)
        return False


# ------------------------------------------------------------ キュー
def queue_append(ev):
    try:
        f = open(QUEUE_PATH, 'a')
        f.write(json.dumps(ev))
        f.write('\n')
        f.close()
    except Exception as e:
        print('queue write failed:', e)


def queue_count():
    n = 0
    try:
        f = open(QUEUE_PATH)
        for line in f:
            if line.strip():
                n += 1
        f.close()
    except Exception:
        pass
    return n


def queue_take(limit):
    """先頭から limit 件を読む。まだ消さない。"""
    rows = []
    try:
        f = open(QUEUE_PATH)
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
            if len(rows) >= limit:
                break
        f.close()
    except Exception:
        pass
    return rows


def queue_drop(n):
    """送信できた先頭 n 件を捨てる。"""
    try:
        keep = []
        f = open(QUEUE_PATH)
        i = 0
        for line in f:
            if line.strip():
                i += 1
                if i > n:
                    keep.append(line if line.endswith('\n') else line + '\n')
        f.close()
        f = open(QUEUE_PATH, 'w')
        for line in keep:
            f.write(line)
        f.close()
    except Exception as e:
        print('queue drop failed:', e)


# ------------------------------------------------------------ アプリ本体
class App:
    def __init__(self):
        self.cfg = jload(CFG_PATH, {})
        self.cards = jload(CARDS_PATH, {})        # {uid: {kind, id, name}}
        self.master = jload('/flash/kosu_master.json',
                            {'employees': [], 'projects': [], 'processes': []})
        self.st = jload(STATE_PATH, {})           # {emp: {proj, proc, start, brk, brkAt}}
        self.ctx_emp = self.st.get('_ctx_emp')
        self.ctx_proj = {}                        # emp -> proj(表示用。永続化は state に含む)
        for k, v in self.st.items():
            if not k.startswith('_') and v.get('proj'):
                self.ctx_proj[k] = v['proj']
        self.ctx_proj.update(self.st.get('_ctx_proj', {}))
        for k, v in self.st.items():          # 旧形式の保存状態を補う
            if not k.startswith('_') and isinstance(v, dict) and 'emp' not in v:
                v['emp'] = k
        fixed = {}
        n_fixed = 0
        for u, v in self.cards.items():
            nu = trim_uid_key(u)
            if nu != u:
                n_fixed += 1
            fixed[nu] = v
        if n_fixed:
            # 0 埋めのまま登録されていたカードを直す。シートにも送り直す
            self.cards = fixed
            jsave(CARDS_PATH, self.cards)
            self._fix_uid_pending = n_fixed
            print('card uid fixed:', n_fixed)
        else:
            self._fix_uid_pending = 0
        self.last_uid = None
        self.last_ts = 0
        self.online = False
        self.last_sync = 0
        self.msg = ''
        self.msg_col = GREY
        self.rotary = None
        self.rfid = None
        self.mode = 'run'          # run | assign_kind | assign_item
        self.pending_uid = None
        self.sel = 0
        self.sel_kind = None
        self.assign_until = 0
        self.msg_at = 0
        self.wifi_retry_at = 0     # 次に接続を試す時刻
        self.wifi_fails = 0       # 連続失敗回数。乗り換え判断に使う
        self.unsent = 0        # 未送信件数。毎フレーム数え直さない

    # ---------------- 保存 ----------------
    def save_state(self):
        self.st['_ctx_emp'] = self.ctx_emp
        self.st['_ctx_proj'] = self.ctx_proj
        jsave(STATE_PATH, self.st)

    # ---------------- 名前解決 ----------------
    def card(self, uid):
        return self.cards.get(uid)

    def resolve(self, raw):
        """読み取りバッファから登録済みカードを引く。見つからなければ
        新規登録用の推定 UID を返す。"""
        for u in uid_candidates(raw):
            if u in self.cards:
                return u
        return uid_str(raw)

    def name_of(self, kind, ident):
        for o in self.master.get(kind + 's' if kind != 'process' else 'processes', []):
            if o.get('id') == ident:
                return o.get('name', ident)
        return ident or '-'

    def emp_name(self, i):
        if i == GUEST_ID:
            return GUEST_NAME
        return self.name_of('employee', i) if i else NAME_UNSET

    def proj_name(self, i):
        if not i:
            return NAME_UNSET
        for o in self.master.get('projects', []):
            if o.get('id') == i:
                c = o.get('code') or ''
                return (c + ' ' + o.get('name', '')).strip()
        return i

    def proc_name(self, i):
        return self.name_of('process', i) if i else NAME_UNSET

    # ---------------- 打刻 ----------------
    def emit(self, typ, emp, proj, proc):
        """イベントをキューに積み、その辞書を返す。
        返り値を持っておくと、あとで同じ id で送り直して内容を訂正できる。"""
        ev = {
            'id': '%s%d' % (''.join('%02x' % b for b in os.urandom(3)), time.time()),
            'ts': iso(), 'type': typ,
            'emp': emp or '', 'empName': self.emp_name(emp) if emp else '',
            'proj': proj or '', 'projCode': '', 'projName': self.proj_name(proj) if proj else '',
            'proc': proc or '', 'procName': self.proc_name(proc) if proc else '',
            'src': 'dial',
        }
        queue_append(ev)
        self.unsent += 1
        return ev

    def repatch(self, s):
        """進行中セッションの開始イベントを、同じ id で送り直す。
        GAS は id で上書きするので、あとから社員や案件が判明しても
        記録が分断されず、最初から正しい紐づけになる。"""
        ev = s.get('ev')
        if not ev:
            return
        ev['emp'] = s['emp']
        ev['empName'] = self.emp_name(s['emp']) if s['emp'] else ''
        ev['proj'] = s['proj']
        ev['projName'] = self.proj_name(s['proj']) if s['proj'] else ''
        queue_append(ev)
        self.unsent += 1

    def repush_cards(self):
        """手元のカード割り当てをシートへ送り直す。
        0 埋め UID で登録されていたものを正しい UID で登録し直すために使う。"""
        n = 0
        for u, v in self.cards.items():
            queue_append({'id': 'card' + u.replace(':', ''), 'ts': iso(),
                          'type': 'card', 'uid': u, 'kind': v.get('kind', ''),
                          'refId': v.get('id', '') or '', 'name': v.get('name', '') or '',
                          'src': 'dial'})
            n += 1
        self.unsent += n
        print('cards repushed:', n)
        return n

    def wifi_tick(self):
        """落ちている間も打刻は続けたまま、裏で接続を回復させる。
        起動時の待ち時間に間に合わなくても、あとから繋がれば拾える。"""
        w = network.WLAN(network.STA_IF)
        try:
            if w.isconnected():
                if not self.online:
                    self.online = True
                    self.wifi_fails = 0
                    ssid, pw = wifi_current()
                    wifi_remember(ssid, pw)
                    self.say('接続しました', GREEN)
                    self.fetch_master()
                return
        except Exception:
            pass
        self.online = False
        now = time.time()
        if now < self.wifi_retry_at:
            return
        # まだ試行中なら邪魔しない。重ねて connect すると
        # 「Wifi Internal State Error」になって、かえって繋がらなくなる
        try:
            if w.status() == getattr(network, 'STAT_CONNECTING', 1001):
                self.wifi_retry_at = now + 10
                return
        except Exception:
            pass
        self.wifi_retry_at = now + 30
        self.wifi_fails += 1
        ssid, pw = wifi_current()
        # 何度も駄目なら、覚えている別の接続先を探す。スキャンで数秒止まるので
        # 打刻の直後は避ける
        idle = time.ticks_diff(time.ticks_ms(), self.last_ts) > 20000
        if self.wifi_fails % 10 == 0 and len(wifi_known()) > 1 and idle:
            near = wifi_scan()
            for s2, p2 in wifi_known():
                if s2 == ssid or s2 not in near:
                    continue
                print('wifi roam ->', s2)
                if wifi_try(w, s2, p2, 12):
                    wifi_store_current(s2, p2)
                    self.wifi_fails = 0
                    return
            return
        if not ssid:
            return
        try:
            w.active(True)
            try:
                w.disconnect()
            except Exception:
                pass
            w.connect(ssid, pw)   # 待たずに次のtickで確認する
        except Exception as e:
            print('wifi retry:', e)

    def nag(self, what):
        """作業は止めずに、足りないカードを知らせる。低音を2回。"""
        beep(440, 70)
        time.sleep_ms(110)
        beep(440, 70)
        self.say(what + 'カードを', RED)

    # ---- カード種別ごとの処理 ----
    def set_employee(self, eid):
        prev = self.ctx_emp
        self.ctx_emp = eid
        # 社員未設定のまま走っているセッションがあれば、それを引き取る
        s = self.st.get(UNSET)
        if s and not s['emp']:
            self.st.pop(UNSET, None)
            s['emp'] = eid
            self.st[eid] = s
            self.ctx_proj[eid] = self.ctx_proj.get(eid) or self.ctx_proj.get(UNSET) or UNSET
            self.repatch(s)
            self.save_state()
            beep(880); self.say(self.emp_name(eid) + 'に紐づけ', GREEN)
            return
        self.save_state()
        beep(660); self.say('社員: ' + self.emp_name(eid), BLUE)

    def set_project(self, pid):
        emp = self.ctx_emp or UNSET
        s = self.st.get(emp)
        if s and not s['proj']:
            # 案件未設定で走っているセッションを、遡って紐づける
            s['proj'] = pid
            self.ctx_proj[emp] = pid
            self.repatch(s)
            self.save_state()
            beep(880); self.say(self.proj_name(pid) + 'に紐づけ', GREEN)
            return
        if s and s['proj'] != pid:
            # 案件が変わるなら、いまの作業はそこで区切る
            self.emit('process', emp, s['proj'], s['proc'])
            self.st.pop(emp, None)
        self.ctx_proj[emp] = pid
        self.emit('project', emp, pid, None)
        self.save_state()
        beep(660); self.say('案件: ' + self.proj_name(pid), PURPLE)

    def punch(self, uid):
        now = time.time()
        c = self.card(uid)
        if not c:
            return self.on_unknown(uid)

        if uid == self.last_uid and (time.ticks_ms() - self.last_ts) < DEBOUNCE_MS:
            beep(320); self.say('連続読み無視', RED); return
        self.last_uid, self.last_ts = uid, time.ticks_ms()

        kind = c['kind']
        if kind == 'employee':
            return self.set_employee(c['id'])
        if kind == 'project':
            return self.set_project(c['id'])

        # 社員・案件が未設定でも作業時間の記録は始める。
        # 取りこぼすより、あとから紐づけられる形で記録するほうがよい。
        emp = self.ctx_emp or UNSET
        s = self.st.get(emp)

        if kind == 'break':
            if not s:
                beep(320); self.say('作業中でない', RED); return
            if s.get('brkAt'):
                s['brk'] = s.get('brk', 0) + (now - s['brkAt']); s['brkAt'] = None
                self.emit('break', emp, s['proj'], s['proc'])
                beep(880); self.say('休憩おわり', GREEN)
            else:
                s['brkAt'] = now
                self.emit('break', emp, s['proj'], s['proc'])
                beep(660); self.say('休憩はじめ', AMBER)
            self.save_state(); return

        # 工程
        proj = self.ctx_proj.get(emp) or UNSET
        pid = c['id']
        if s and s.get('brkAt'):                   # 休憩明け
            s['brk'] = s.get('brk', 0) + (now - s['brkAt']); s['brkAt'] = None
            self.emit('break', emp, s['proj'], s['proc'])
            if s['proc'] == pid and s['proj'] == proj:
                self.save_state(); beep(880); self.say('休憩おわり', GREEN); return

        if not s:
            ev = self.emit('process', emp, proj, pid)
            self.st[emp] = {'emp': emp, 'proj': proj, 'proc': pid,
                            'start': now, 'brk': 0, 'brkAt': None, 'ev': ev}
            beep(880); self.say(self.proc_name(pid) + ' 開始', GREEN)
        elif s['proc'] == pid and s['proj'] == proj:
            self.emit('process', emp, proj, pid)
            self.st.pop(emp, None)
            beep(880); self.say(self.proc_name(pid) + ' 終了', GREY)
        else:
            self.emit('process', emp, s['proj'], s['proc'])
            ev = self.emit('process', emp, proj, pid)
            self.st[emp] = {'emp': emp, 'proj': proj, 'proc': pid,
                            'start': now, 'brk': 0, 'brkAt': None, 'ev': ev}
            beep(880); self.say('切替 → ' + self.proc_name(pid), GREEN)
        self.save_state()

        # 足りないものがあれば、記録は続けたまま知らせる
        if emp == UNSET:
            self.nag('社員')
        elif proj == UNSET:
            self.nag('案件')

    # ---------------- 未登録カード ----------------
    def on_unknown(self, uid):
        """未登録カードでも作業を止めない。ゲストとして記録し、
        登録したいときだけ直後にボタンを押してもらう。

        本体からは、そのカードが社員用か工程用かを判別できない。
        全部ゲストにすると新しい工程・案件カードを本体で登録できなくなるので、
        既定をゲストにしつつ、猶予時間内のボタン押しで登録メニューに入る。"""
        self.pending_uid = uid
        self.assign_until = time.time() + ASSIGN_WINDOW
        self.set_employee(GUEST_ID)          # 進行中の未設定作業も引き取る
        beep(440, 70)
        time.sleep_ms(110)
        beep(440, 70)
        self.say('ゲスト 押して登録', AMBER)

    def assign(self, kind, ident, name):
        self.cards[self.pending_uid] = {'kind': kind, 'id': ident, 'name': name}
        jsave(CARDS_PATH, self.cards)
        # シート側にも知らせる(送信できなくてもキューに残る)
        queue_append({'id': 'card' + self.pending_uid.replace(':', ''), 'ts': iso(),
                      'type': 'card', 'uid': self.pending_uid, 'kind': kind,
                      'refId': ident or '', 'name': name, 'src': 'dial'})
        self.unsent += 1
        self.pending_uid = None
        self.assign_until = 0
        self.mode = 'run'
        beep(880); self.say('登録: ' + name, GREEN)

    # ---------------- 同期 ----------------
    def sync(self, silent=True):
        url = self.cfg.get('url')
        if not url:
            if not silent:
                self.say('設定なし', RED)
            return
        if not wifi_connect(8):
            self.online = False
            if not silent:
                self.say('Wi-Fi不可', RED)
            return
        self.online = True
        rows = queue_take(25)
        if not rows:
            if not silent:
                self.say('送信なし', GREY)
            self.last_sync = time.time()
            return
        res = gas_post(url, {'token': self.cfg.get('token', ''), 'events': rows,
                             'deleted': [], 'projects': []})
        if res and res.get('ok'):
            queue_drop(len(rows))
            self.unsent = queue_count()
            self.last_sync = time.time()
            if not silent:
                self.say('同期 %d件' % len(rows), GREEN)
        else:
            err = (res or {}).get('error')
            msg = ('トークン不一致' if err == 'bad token'
                   else ('通信できない' if res is None else '同期失敗'))
            if not silent:
                self.say(msg, RED)
            print('sync failed:', err)

    def fetch_master(self):
        url = self.cfg.get('url')
        if not url or not wifi_connect(8):
            return False
        res = gas_post(url, {'token': self.cfg.get('token', ''), 'action': 'masters'})
        if res is None:
            self.say('通信できない', RED)
            return False
        if not res.get('ok'):
            # 黙って失敗すると原因が分からないので画面に出す
            self.say('トークン不一致' if res.get('error') == 'bad token' else 'GASエラー', RED)
            print('master fetch rejected:', res.get('error'))
            return False
        if res.get('master'):
            self.master = res['master']
            jsave('/flash/kosu_master.json', self.master)
            if res.get('cards'):
                # シート側に 0 埋めの古い行が残っていても取り込みで増やさない。
                # 正しい長さに直してから入れるので、両方あっても1件にまとまる。
                for u, v in res['cards'].items():
                    self.cards[trim_uid_key(u)] = v
                jsave(CARDS_PATH, self.cards)
            print('master ok: emp=%d proj=%d proc=%d cards=%d' % (
                len(self.master.get('employees', [])), len(self.master.get('projects', [])),
                len(self.master.get('processes', [])), len(res.get('cards') or {})))
            return True
        return False

    # ---------------- 表示 ----------------
    def say(self, text, col=GREY):
        self.msg = text
        self.msg_col = col
        self.msg_at = time.time()

    # ---------------- 割り当ての選択肢 ----------------
    def kind_choices(self):
        return [('employee', '社員'), ('project', '案件'),
                ('process', '工程'), ('break', '休憩'), (None, 'やめる')]

    def item_choices(self):
        key = {'employee': 'employees', 'project': 'projects', 'process': 'processes'}[self.sel_kind]
        items = [(o.get('id'), (o.get('code', '') + ' ' + o.get('name', '')).strip()
                  if self.sel_kind == 'project' else o.get('name', ''))
                 for o in self.master.get(key, [])]
        items.append((None, 'やめる'))
        return items


# ------------------------------------------------------------ 画面
#
# 丸いディスプレイなので、行ごとに使える横幅が違う。
# 半径 92px の安全域における弦の長さから、各行の左右余白を決めてある。
#   (中心y, 行の高さ, 片側の幅)
BANDS = ((52, 26, 60), (86, 30, 84), (120, 34, 90), (154, 30, 84), (186, 28, 62))

def fit(text, maxw):
    """実測幅で切り詰める。文字数で切ると全角半角が混ざったときに破綻する。"""
    if M5.Display.textWidth(text) <= maxw:
        return text
    while text and M5.Display.textWidth(text + '…') > maxw:
        text = text[:-1]
    return text + '…' if text else ''


class Screen:
    def __init__(self):
        M5.Display.setRotation(0)
        M5.Display.fillScreen(BG)
        self.ring_col = None
        self.cache = {}

    def ring(self, col):
        """外周リング。塗り分けは円2枚で行う(fillArc の 0-360 は挙動が怪しい)。"""
        if col == self.ring_col:
            return
        M5.Display.fillCircle(CX, CY, R_OUT, col)
        M5.Display.fillCircle(CX, CY, R_IN, BG)
        self.ring_col = col
        self.cache.clear()          # 内側を塗り直したので文字も描き直す

    def line(self, idx, text, col=WHITE, font=None, fh=24):
        if self.cache.get(idx) == (text, col):
            return
        font = font or FONT_JA
        cy, h, half = BANDS[idx]
        M5.Display.fillRect(CX - half, cy - h // 2, half * 2, h, BG)
        if text:
            M5.Display.setFont(font)
            M5.Display.setTextColor(col, BG)
            t = fit(str(text), half * 2 - 6)
            M5.Display.drawString(t, CX - M5.Display.textWidth(t) // 2, cy - fh // 2)
        self.cache[idx] = (text, col)

    def wipe(self):
        M5.Display.fillCircle(CX, CY, R_IN, BG)
        self.cache.clear()


def draw_run(app, scr):
    emp = app.ctx_emp
    s = app.st.get(emp or UNSET)
    unsent = app.unsent

    scr.line(0, ('ONLINE' if app.online else 'OFFLINE') + (' +%d' % unsent if unsent else ''),
             GREEN if app.online else GREY, FONT_S, 14)

    # 社員行。作業中なのに未設定なら赤で促す
    if s and not s['emp']:
        scr.line(1, NAME_UNSET, RED)
    elif emp:
        scr.line(1, app.emp_name(emp), BLUE)
    else:
        scr.line(1, '社員カードを', GREY)

    showing_msg = (time.time() - app.msg_at) < 6 and app.msg

    if s:
        on_break = bool(s.get('brkAt'))
        scr.ring(AMBER if on_break else GREEN)
        scr.line(2, app.proc_name(s['proc']), AMBER if on_break else WHITE)
        base = s['brkAt'] if on_break else s['start']
        el = time.time() - base - (0 if on_break else s.get('brk', 0))
        bottom = ('休憩 ' if on_break else '') + dur(el)
        third = app.proj_name(s['proj'])
        third_col = RED if not s['proj'] else GREY
    else:
        scr.ring(RING_BG)
        pj = app.ctx_proj.get(emp or UNSET)
        scr.line(2, '待機中', GREY)
        bottom = ''
        third = app.proj_name(pj) if pj else '案件カードを'
        third_col = GREY

    # メッセージは幅に余裕のある3行目に出す(最下段は狭くて4文字ほどしか入らない)
    if showing_msg:
        scr.line(3, app.msg, app.msg_col)
    else:
        scr.line(3, third, third_col)
    scr.line(4, bottom, WHITE, FONT_N, 24)


def draw_menu(app, scr, title, choices):
    scr.ring(BLUE)
    n = len(choices)
    i = app.sel % n
    scr.line(0, app.pending_uid[-11:] if app.pending_uid else '', GREY, FONT_S, 14)
    scr.line(1, title, GREY)
    scr.line(2, choices[i][1], WHITE)
    scr.line(3, choices[(i + 1) % n][1], GREY)
    scr.line(4, '回して選ぶ', GREY)



def wifi_setup(a, scr):
    """SSID を本体で選ぶ。初めての接続先だけスマホからパスワードを入れる。
    一度繋がった接続先は覚えてあるので、選ぶだけで繋がる。"""
    scr.wipe(); scr.ring(BLUE)
    scr.line(1, 'Wi-Fi設定', GREY)
    scr.line(2, 'さがし中', WHITE)
    nets = wifi_scan()
    if not nets:
        scr.line(2, '見つからない', RED)
        time.sleep(2)
        return False
    known = {}
    for ssid, pw in wifi_known():
        known[ssid] = pw
    # 覚えている接続先を先に出す。選ぶだけで繋がるので迷わせない
    nets = ([x for x in nets if x in known] +
            [x for x in nets if x not in known])
    nets = nets[:20] + ['やめる']

    sel = 0
    rot_last = a.rotary.get_rotary_value() if a.rotary else 0
    while True:
        try:
            M5.update()
        except Exception:
            pass
        n = len(nets)
        i = sel % n
        scr.line(0, '%d件' % (n - 1), GREY, FONT_S, 14)
        scr.line(1, '接続先を選ぶ', GREY)
        scr.line(2, nets[i], GREEN if nets[i] in known else WHITE)
        scr.line(3, nets[(i + 1) % n], GREY)
        scr.line(4, '記憶済' if nets[i] in known else '押して決定', GREY)

        if a.rotary:
            try:
                v = a.rotary.get_rotary_value()
            except Exception:
                v = rot_last
            if v != rot_last:
                sel += 1 if v > rot_last else -1
                rot_last = v
                beep(1800, 6)

        pressed = False
        try:
            pressed = BtnA.wasClicked()
        except Exception:
            pass
        if pressed:
            chosen = nets[sel % n]
            beep(880)
            if chosen == 'やめる':
                scr.wipe()
                return False

            msg = ''
            if chosen in known:
                # 覚えているパスワードでそのまま繋ぐ
                scr.wipe(); scr.ring(BLUE)
                scr.line(1, chosen[:14], GREY)
                scr.line(2, '接続中', WHITE)
                w = network.WLAN(network.STA_IF)
                w.active(True)
                if wifi_try(w, chosen, known[chosen], 15):
                    wifi_store_current(chosen, known[chosen])
                    a.online = True
                    a.wifi_retry_at = 0
                    scr.ring(GREEN)
                    scr.line(2, '接続しました', GREEN)
                    beep(1200, 120)
                    a.fetch_master()
                    time.sleep(2)
                    scr.wipe()
                    return True
                # パスワードが変わったのだろう。入れ直してもらう
                scr.line(2, 'つながらない', RED)
                scr.line(3, '入力し直し', GREY)
                time.sleep(2)
                msg = '保存したパスワードでは繋がりませんでした'

            if wifi_portal(scr, chosen, msg):
                scr.wipe(); scr.ring(GREEN)
                scr.line(2, '保存しました', GREEN)
                scr.line(3, '再起動します', GREY)
                beep(1200, 120)
                time.sleep(2)
                machine.reset()          # 綺麗なヒープで繋ぎ直す
            scr.wipe(); scr.ring(BLUE)
            scr.line(2, '中止しました', GREY)
            time.sleep(2)
            return False
        time.sleep_ms(80)


# ------------------------------------------------------------ 起動
def boot():
    """初期化の順序が性能を決める。
    Wi-Fi は約66KB、Speaker は約29KB、RFID は約10KB の ESP-IDF ヒープを
    確保したまま返さない。TLS は 20KB 前後の連続領域を要求するため、
    ネットワーク処理(Wi-Fi/NTP/マスタ取得)を先に済ませてから
    音とセンサーを初期化する。逆順にすると TLS が ENOMEM で通らない。"""
    hp('start')
    a = App()

    # --- 通信を先に済ませる。画面はまだ立ち上げない ---
    print('connecting wifi ...')
    if wifi_connect(20, True):
        a.online = True
        hp('wifi')
        a.fetch_master()          # ここで HTTP の Date から時計も合う
        hp('master')
        if a._fix_uid_pending:
            a.repush_cards()      # 0 埋め UID を正しい UID で登録し直す
        if not clock_ok():        # GAS に届かなかったときの最後の手段
            ntp_sync()
            hp('ntp')
    print('wifi=%s clock=%s' % (a.online, clock_ok()))

    # --- ここから画面とセンサー ---
    load_ui()
    hp('ui-import')
    M5.begin()
    scr = Screen()
    scr.ring(RING_BG)
    scr.line(2, '起動中', GREY)
    hp('display')

    try:
        a.rotary = Rotary()
    except Exception as e:
        print('rotary:', e)
    try:
        a.rfid = RFID()
    except Exception as e:
        print('rfid:', e)
        scr.line(3, 'RFID 失敗', RED)
    hp('sensors')
    try:
        Speaker.begin(); Speaker.setVolume(70)
    except Exception:
        pass
    hp('speaker')

    if not a.online:
        # ここで設定画面に入れてしまうと、回線が一時的に落ちただけで
        # 打刻端末が止まる。オフラインでも打刻はできるので、案内だけ出す。
        scr.line(3, 'オフライン', AMBER)
        a.say('長押しでWi-Fi設定', AMBER)
    elif not clock_ok():
        scr.line(3, '時刻未設定', RED)
    a.unsent = queue_count()
    beep(1200, 60)
    a.say('カードを')
    scr.wipe()
    return a, scr


def main():
    a, scr = boot()
    rot_last = a.rotary.get_rotary_value() if a.rotary else 0
    tick = 0

    while True:
        M5.update()

        # --- カード読み取り ---
        if a.rfid:
            try:
                if a.rfid.is_new_card_present():
                    raw = a.rfid.read_card_uid()
                    if raw:
                        uid = a.resolve(raw)
                        if a.mode == 'run':
                            a.punch(uid)
                        scr.wipe()
            except Exception as e:
                print('rfid read:', e)

        # --- ロータリー ---
        if a.rotary:
            try:
                v = a.rotary.get_rotary_value()
            except Exception:
                v = rot_last
            if v != rot_last:
                if a.mode != 'run':
                    a.sel += (1 if v > rot_last else -1)
                    beep(1800, 6)
                rot_last = v

        # --- 決定 / 手動同期 ---
        held = False
        try:
            held = BtnA.wasHold()
        except Exception:
            pass
        if held and a.mode == 'run':
            wifi_setup(a, scr)
            scr.wipe()
            continue

        pressed = False
        try:
            pressed = BtnA.wasClicked()
        except Exception:
            pass
        if pressed:
            if a.mode == 'assign_kind':
                kind, _ = a.kind_choices()[a.sel % len(a.kind_choices())]
                if kind is None:
                    a.mode = 'run'; a.pending_uid = None; a.say('やめました')
                elif kind == 'break':
                    a.assign('break', None, '休憩')
                else:
                    a.sel_kind = kind; a.sel = 0; a.mode = 'assign_item'
                scr.wipe()
            elif a.mode == 'assign_item':
                ch = a.item_choices()
                ident, name = ch[a.sel % len(ch)]
                if ident is None:
                    a.mode = 'run'; a.pending_uid = None; a.say('やめました')
                else:
                    a.assign(a.sel_kind, ident, name)
                scr.wipe()
            elif a.pending_uid and time.time() < a.assign_until:
                a.mode = 'assign_kind'   # ゲストで記録済みだが、ちゃんと登録する
                a.sel = 0
                scr.wipe()
            else:
                a.pending_uid = None
                a.say('同期中…'); draw_run(a, scr)
                a.fetch_master()      # スマホ側で登録したカードを取り込む
                a.sync(silent=False)  # こちらの打刻とカードを送る
                scr.wipe()

        # --- 描画 ---
        if a.mode == 'run':
            draw_run(a, scr)
        elif a.mode == 'assign_kind':
            draw_menu(a, scr, '未登録カード', a.kind_choices())
        else:
            draw_menu(a, scr, KIND_JA[a.sel_kind] + 'を選ぶ', a.item_choices())

        # --- 定期同期 ---
        tick += 1
        if a.mode == 'run' and tick % 40 == 0:
            a.wifi_tick()
            if a.online and a.unsent and (time.time() - a.last_sync) > SYNC_EVERY:
                a.sync(silent=True)
                gc.collect()

        time.sleep_ms(POLL_MS)


try:
    main()
except Exception as e:
    try:
        M5.Display.clear(BG)
        M5.Display.setCursor(10, 100)
        M5.Display.setTextColor(RED, BG)
        M5.Display.print('ERROR', RED)
        M5.Display.setCursor(10, 130)
        M5.Display.print(str(e)[:28], RED)
    except Exception:
        pass
    print('fatal:', e)
    raise
