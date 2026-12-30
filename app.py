from flask import Flask, render_template, request, jsonify, Response, session, redirect, g
from flask_cors import CORS
from database import get_db, init_db
from datetime import datetime, date, timedelta
import json, os, sys, shutil, sqlite3, re, csv, io, math, requests as http_req

try:
    import yfinance as yf
    HAS_YFINANCE = True
except ImportError:
    HAS_YFINANCE = False

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger
    HAS_SCHEDULER = True
except ImportError:
    HAS_SCHEDULER = False

try:
    from pykrx import stock as krx_stock
    HAS_PYKRX = True
except ImportError:
    HAS_PYKRX = False

try:
    import openpyxl
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False

try:
    import xlrd
    HAS_XLRD = True
except ImportError:
    HAS_XLRD = False

app = Flask(__name__)
CORS(app)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'richdadtechtree-money-secret-key-1029384756!')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID', '881691238914-testlocalgoogleclientid.apps.googleusercontent.com')

from flask_caching import Cache
cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 120  # 기본 2분
})

# gunicorn 등 production 서버에서도 DB 초기화/마이그레이션 실행
with app.app_context():
    try:
        init_db()
    except Exception as _init_err:
        print(f"[init_db] {_init_err}")

def _fix_recurring_day_of_month():
    """
    recurring_budget.day_of_month=1 인 템플릿의 day_of_month 를 실제 날짜로 수정.

    전략 1: recurring_id 로 직접 연결된 과거 항목 중 1일이 아닌 날짜가 있으면 사용
    전략 2: 이름(trim·소문자) 이 같은 '고정지출' 항목 중 가장 최근 비-1일 날짜를 사용
    이후: auto-generated 항목 날짜도 템플릿 day_of_month 에 맞게 수정
    """
    try:
        db = get_db()
        cur = db.cursor()

        # ── 전략 1: recurring_id 직접 연결 ──
        cur.execute("""
            UPDATE recurring_budget rb
            SET day_of_month = EXTRACT(DAY FROM b.date::date)::INTEGER
            FROM (
                SELECT DISTINCT ON (recurring_id) recurring_id, date
                FROM budget
                WHERE recurring_id IS NOT NULL
                  AND EXTRACT(DAY FROM date::date) <> 1
                ORDER BY recurring_id, date DESC
            ) b
            WHERE rb.id = b.recurring_id
              AND rb.day_of_month = 1
        """)
        updated_rc1 = cur.rowcount

        # ── 전략 2: 이름 매칭 (고정지출 유형, 1일이 아닌 항목) ──
        cur.execute("""
            UPDATE recurring_budget rb
            SET day_of_month = EXTRACT(DAY FROM b.date::date)::INTEGER
            FROM (
                SELECT DISTINCT ON (TRIM(LOWER(name)))
                    TRIM(LOWER(name)) AS norm_name, date
                FROM budget
                WHERE type = '고정지출'
                  AND EXTRACT(DAY FROM date::date) <> 1
                ORDER BY TRIM(LOWER(name)), date DESC
            ) b
            WHERE TRIM(LOWER(rb.name)) = b.norm_name
              AND rb.day_of_month = 1
              AND rb.is_active = TRUE
        """)
        updated_rc2 = cur.rowcount

        # ── auto-generated 항목 날짜 수정 ──
        cur.execute("""
            UPDATE budget b
            SET date = (
                DATE_TRUNC('month', b.date::date) +
                MAKE_INTERVAL(days => LEAST(
                    rb.day_of_month,
                    EXTRACT(DAY FROM (DATE_TRUNC('month', b.date::date)
                                      + INTERVAL '1 month - 1 day'))::INTEGER
                ) - 1)
            )::date
            FROM recurring_budget rb
            WHERE b.recurring_id = rb.id
              AND b.is_auto_generated = TRUE
              AND EXTRACT(DAY FROM b.date::date) <> rb.day_of_month
        """)
        updated_b = cur.rowcount

        db.commit()
        cur.close()
        db.close()
        total_rc = updated_rc1 + updated_rc2
        if total_rc or updated_b:
            print(f"[fix_recurring] 템플릿 {total_rc}건 day_of_month 수정 "
                  f"(직접연결 {updated_rc1}, 이름매칭 {updated_rc2}), "
                  f"항목 {updated_b}건 날짜 수정")
    except Exception as e:
        import traceback
        print(f"[fix_recurring] {e}\n{traceback.format_exc()}")

with app.app_context():
    try:
        _fix_recurring_day_of_month()
    except Exception as _fix_err:
        print(f"[fix_recurring] {_fix_err}")

def _scheduled_recurring_generate():
    """매일 00:10 KST — 이번 달 고정비 내역을 미리 만들어 둔다.
    출금 통장이 연결된 고정비는 결제일이 되면 가계부를 열지 않아도 통장 잔액에서 차감된다."""
    try:
        with app.app_context():
            db = get_db()
            today = date.today()
            _generate_recurring_budget(db, today.year, today.month)
            db.commit()
            db.close()
            print("[scheduler] 고정비 내역 생성 완료")
    except Exception as e:
        print(f"[scheduler] 고정비 내역 생성 실패: {e}")

def _scheduled_snapshot():
    """매일 23:59:30 — 오늘 순자산을 daily_snapshots에 저장"""
    try:
        with app.app_context():
            db = get_db()
            _save_daily_snapshot(db)
            db.commit()
            db.close()
            print("[scheduler] 일일 스냅샷 저장 완료")
    except Exception as e:
        print(f"[scheduler] 스냅샷 저장 실패: {e}")

def _scheduled_year_end_snapshot():
    """매년 12/31 23:58 — 계좌별 평가금액·평가손익·실현손익·예수금을 그 해의 '연말 기록'으로 저장한다.
    직접 입력(수정)한 기록이 있는 해는 건드리지 않는다. (연도별 기록 탭의 자료)"""
    try:
        with app.app_context():
            n = _save_year_snapshot(date.today().year, replace_manual=False)
            print(f"[scheduler] 연말 기록 저장 완료 ({n}행)")
    except Exception as e:
        print(f"[scheduler] 연말 기록 저장 실패: {e}")

def _keep_alive():
    """10분마다 자기 자신에 HTTP 요청 — Render 슬립 방지"""
    try:
        base = os.environ.get('RENDER_EXTERNAL_URL', '')
        if base:
            http_req.get(f"{base}/api/ping", timeout=10)
            print("[scheduler] keep-alive ping 완료")
    except Exception as e:
        print(f"[scheduler] keep-alive 실패: {e}")

def _scheduled_price_update():
    """매일 09:00, 16:00 KST — 주식/ETF/코인/연금(종목) 현재가 자동 업데이트"""
    try:
        with app.app_context():
            _run_price_update_logic()
            print("[scheduler] 가격 업데이트 완료")
    except Exception as e:
        print(f"[scheduler] 가격 업데이트 실패: {e}")

def _scheduled_crypto_auto_buy():
    """매일 09:05 KST — 코인 매일 자동 매수 1건 기록(09:00 가격 업데이트 직후)"""
    try:
        with app.app_context():
            res = _run_crypto_auto_buy()
            print(f"[scheduler] 코인 자동 매수: {res}")
    except Exception as e:
        print(f"[scheduler] 코인 자동 매수 실패: {e}")

if HAS_SCHEDULER:
    _scheduler = BackgroundScheduler(timezone='Asia/Seoul')
    _scheduler.add_job(_scheduled_snapshot, CronTrigger(hour=23, minute=59, second=30))
    _scheduler.add_job(_scheduled_year_end_snapshot, CronTrigger(month=12, day=31, hour=23, minute=58, second=0))
    _scheduler.add_job(_scheduled_recurring_generate, CronTrigger(hour=0, minute=10, second=0))
    _scheduler.add_job(_scheduled_price_update, CronTrigger(hour=9, minute=0, second=0))
    _scheduler.add_job(_scheduled_crypto_auto_buy, CronTrigger(hour=9, minute=5, second=0))
    _scheduler.add_job(_scheduled_price_update, CronTrigger(hour=16, minute=0, second=0))
    _scheduler.add_job(_keep_alive, IntervalTrigger(minutes=10))
    _scheduler.start()
    print("[scheduler] 시작: 매일 09:00/16:00 가격 업데이트 + 09:05 코인 자동 매수 + 23:59:30 스냅샷 + 10분 keep-alive")

def _clear_summary_cache():
    """수입/지출/자산 데이터 변경 시 모든 캐시 삭제"""
    try:
        cache.clear()
    except Exception as e:
        print("Error clearing cache:", e)

@app.after_request
def clear_cache_on_modification(response):
    if request.method in ('POST', 'PUT', 'DELETE'):
        if 200 <= response.status_code < 400:
            _clear_summary_cache()
    return response

@app.teardown_appcontext
def close_db_connection(exception=None):
    from flask import g
    db_conn = getattr(g, 'db_conn', None)
    if db_conn is not None:
        try:
            from database import _pool
            if _pool:
                _pool.putconn(db_conn)
            else:
                db_conn.close()
        except Exception as e:
            print("Error returning connection to pool on teardown:", e)

def _retry_on_db_error(fn):
    """DB 연결 끊김 시 연결 초기화 후 1회 재시도하는 래퍼"""
    import functools, psycopg2
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for attempt in range(2):
            try:
                if attempt > 0 and hasattr(g, 'db_conn'):
                    try:
                        from database import _pool
                        if _pool:
                            _pool.putconn(g.db_conn, close=True)
                    except Exception:
                        pass
                    delattr(g, 'db_conn')
                return fn(*args, **kwargs)
            except (psycopg2.DatabaseError, psycopg2.OperationalError):
                if attempt == 0:
                    continue
                raise
    return wrapper

from flask.json.provider import DefaultJSONProvider
import math as _math
class CustomJSONProvider(DefaultJSONProvider):
    def default(self, obj):
        import decimal
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        if isinstance(obj, decimal.Decimal):
            return float(obj)
        if isinstance(obj, float) and (_math.isnan(obj) or _math.isinf(obj)):
            return None
        return super().default(obj)

    def dumps(self, obj, **kwargs):
        import decimal
        # float NaN/Infinity → null, Decimal → float 치환 후 직렬화
        def _sanitize(o):
            if isinstance(o, decimal.Decimal):
                return float(o)
            if isinstance(o, float) and (_math.isnan(o) or _math.isinf(o)):
                return None
            if isinstance(o, dict):
                return {k: _sanitize(v) for k, v in o.items()}
            if isinstance(o, list):
                return [_sanitize(v) for v in o]
            return o
        return super().dumps(_sanitize(obj), **kwargs)

app.json = CustomJSONProvider(app)

# ── 버전 정보 ────────────────────────────────────────────────
def _auto_increment_version():
    version_file = os.path.join(os.path.dirname(__file__), 'version.json')
    try:
        data = {"version": "1.00", "updated": ""}
        if os.path.exists(version_file):
            with open(version_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        try:
            v_num = float(data.get("version", "1.00"))
            v_num = round(v_num + 0.01, 2)
            data["version"] = f"{v_num:.2f}"
        except ValueError:
            data["version"] = "1.00"
        from datetime import date
        data["updated"] = str(date.today())
        with open(version_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print("Version increment failed:", e)

_auto_increment_version()

def _load_version():
    try:
        with open(os.path.join(os.path.dirname(__file__), 'version.json'), 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {"version": "1.00", "updated": ""}

@app.context_processor
def inject_version():
    v = _load_version()
    return {"APP_VERSION": v.get("version", "1.00"), "APP_UPDATED": v.get("updated", "")}

# ── 인증 미들웨어 및 구글 로그인 라우터 ──────────────────────────────────
@app.before_request
def enforce_auth():
    # 1. 로그인 필요 없는 예외 경로 (로그인 페이지, 구글 로그인 API, 정적 에셋 등)
    if request.path in ['/login', '/api/auth/google'] or request.path.startswith('/static'):
        return None
    
    # 2. 세션에 로그인 사용자 정보가 없으면 로그인 페이지로 리디렉션
    if 'user' not in session:
        return redirect('/login')

@app.route('/login')
def login_page():
    if 'user' in session:
        return redirect('/')
    return render_template('login.html', google_client_id=GOOGLE_CLIENT_ID)

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

ALLOWED_EMAILS = [
    'bbonoyo@gmail.com',
    'mybpilatesmyb@gmail.com'
]

@app.route('/api/auth/google', methods=['POST'])
def api_auth_google():
    d = request.json or {}
    id_token = d.get('credential')
    if not id_token:
        return jsonify({'ok': False, 'error': '인증 토큰이 제공되지 않았습니다.'}), 400
    
    # 구글 서버를 통해 id_token 검증 (Zero dependency)
    try:
        res = http_req.get(f"https://oauth2.googleapis.com/tokeninfo?id_token={id_token}", timeout=5)
        if res.status_code != 200:
            return jsonify({'ok': False, 'error': '유효하지 않은 구글 인증 토큰입니다.'}), 401
        
        payload = res.json()
        email = payload.get('email', '').strip().lower()
        
        if email not in [addr.lower() for addr in ALLOWED_EMAILS]:
            return jsonify({'ok': False, 'error': '승인되지 않은 구글 계정입니다. 접근 권한이 없습니다.'}), 403
        
        session.permanent = True
        session['user'] = {
            'email': payload.get('email'),
            'name': payload.get('name'),
            'picture': payload.get('picture')
        }
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': f'구글 서버 인증 통신 중 오류: {str(e)}'}), 500

# ── 페이지 라우터 ────────────────────────────────────────────
@app.route('/api/ping')
def api_ping():
    return jsonify({'ok': True})

@app.route('/')
def dashboard():
    return render_template('dashboard.html')

@app.route('/income')
def income():
    return render_template('income.html')

@app.route('/budget')
def budget():
    return render_template('budget.html')

@app.route('/quick')
def quick_entry():
    """팝업/사이드바 없이 가계부 입력만 하는 단축 페이지 (홈 화면 바로가기용)"""
    return render_template('quick_entry.html')

@app.route('/cards')
def cards():
    return render_template('cards.html')

@app.route('/investments')
def investments():
    return render_template('investments.html')

@app.route('/realestate')
def realestate():
    return render_template('realestate.html')

@app.route('/loans')
def loans():
    return render_template('loans.html')

@app.route('/pension')
def pension():
    return render_template('pension.html')

@app.route('/cash')
def cash():
    return render_template('cash.html')

@app.route('/goals')
def goals():
    return render_template('goals.html')

@app.route('/monthly')
def monthly():
    return render_template('monthly.html')

@app.route('/tech-tree')
def tech_tree():
    return render_template('tech_tree.html')

@app.route('/analysis/calculator')
def analysis_calculator():
    return render_template('analysis_calculator.html')


# ── 공통 헬퍼 ────────────────────────────────────────────────
def _month_range(year_str, month_str):
    """'YYYY', 'MM' -> ('YYYY-MM-01', 'YYYY-MM-01' (next month))"""
    y, m = int(year_str), int(month_str)
    start = f"{y:04d}-{m:02d}-01"
    if m == 12:
        end = f"{y+1:04d}-01-01"
    else:
        end = f"{y:04d}-{m+1:02d}-01"
    return start, end

def rows_to_list(rows):
    import decimal
    res = []
    for r in rows:
        d = dict(r)
        for k, v in d.items():
            if isinstance(v, (date, datetime)):
                d[k] = v.isoformat()
            elif isinstance(v, decimal.Decimal):
                d[k] = float(v)
        res.append(d)
    return res


# ── API: 수입 ────────────────────────────────────────────────
@app.route('/api/income', methods=['GET', 'POST'])
def api_income():
    db = get_db()
    if request.method == 'GET':
        year  = request.args.get('year')
        month = request.args.get('month')
        query = "SELECT * FROM income"
        params = []
        if year and month:
            query += " WHERE date >= %s AND date < %s"
            start_date, end_date = _month_range(year, month)
            params = [start_date, end_date]
        query += " ORDER BY date DESC"
        cur = db.cursor()
        cur.execute(query, params)
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    base_date_str = data['date']          # 'YYYY-MM-DD'
    is_recurring  = data.get('is_recurring', False)
    repeat_months = int(data.get('repeat_months') or 1)

    currency = data.get('currency', 'KRW')
    exchange_rate = float(data.get('exchange_rate') or 1.0)
    original_amount = float(data.get('original_amount') or 0.0)

    if currency == 'USD':
        amount = int(original_amount * exchange_rate)
    else:
        amount = int(data.get('amount') or 0)
        original_amount = float(amount)
        exchange_rate = 1.0

    if is_recurring and repeat_months > 1:
        # base_date 에서 repeat_months 개월치를 순서대로 INSERT
        from datetime import date as _date
        import calendar as _cal

        base_date = _date.fromisoformat(base_date_str)
        for i in range(repeat_months):
            y = base_date.year + (base_date.month - 1 + i) // 12
            m = (base_date.month - 1 + i) % 12 + 1
            # 말일 초과 보정 (예: 1월31일 → 2월28일)
            d = min(base_date.day, _cal.monthrange(y, m)[1])
            tx_date = _date(y, m, d).isoformat()
            cur = db.cursor()
            cur.execute(
            "INSERT INTO income (date, category, name, memo, amount, currency, exchange_rate, original_amount) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (tx_date, data.get('category'), data.get('name'), data.get('memo'), amount, currency, exchange_rate, original_amount)
            )
            cur.close()
    else:
        cur = db.cursor()
        cur.execute(
        "INSERT INTO income (date, category, name, memo, amount, currency, exchange_rate, original_amount) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (base_date_str, data.get('category'), data.get('name'), data.get('memo'), amount, currency, exchange_rate, original_amount)
        )
        cur.close()

    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/income/<int:rid>', methods=['PUT', 'DELETE'])
def api_income_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        currency = data.get('currency', 'KRW')
        exchange_rate = float(data.get('exchange_rate') or 1.0)
        original_amount = float(data.get('original_amount') or 0.0)

        if currency == 'USD':
            amount = int(original_amount * exchange_rate)
        else:
            amount = int(data.get('amount') or 0)
            original_amount = float(amount)
            exchange_rate = 1.0

        cur = db.cursor()
        cur.execute(
        "UPDATE income SET date=%s, category=%s, name=%s, memo=%s, amount=%s, currency=%s, exchange_rate=%s, original_amount=%s WHERE id=%s",
        (data.get('date'), data.get('category'), data.get('name'),
        data.get('memo'), amount, currency, exchange_rate, original_amount, rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM income WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 가계부 ──────────────────────────────────────────────
import calendar as _cal

def _generate_recurring_budget(db, year: int, month: int):
    """
    지정한 연월에 대해 활성 템플릿을 조회하고,
    아직 생성되지 않은 고정지출 항목을 budget 테이블에 INSERT.

    규칙:
      1. 해당 월이 start_month~end_month 범위 내여야 함
      2. budget에 같은 (recurring_id, 해당월) 조합이 없어야 함 (중복 방지)
      3. day_of_month가 해당 월의 말일을 초과하면 말일로 보정
      4. 생성된 날짜가 오늘 이전인 경우에만 INSERT
         (해당 날짜가 오지 않은 건 생성하지 않음)
    """
    ym_str  = f"{year}-{month:02d}"
    today   = date.today()

    # 이미 생성된 항목 중 날짜가 오늘 이후인 것은 삭제 (잘못 선생성된 경우 정리)
    cur = db.cursor()
    cur.execute("""
        SELECT id FROM budget
        WHERE is_auto_generated = TRUE
          AND to_char(date::date, 'YYYY-MM') = %s
          AND date::date > %s
    """, (ym_str, today))
    for _r in cur.fetchall():
        _budget_deposit_release(db.cursor(), _r['id'])      # 통장에서 이미 뺀 돈이 있으면 먼저 돌려준다
    cur.execute("""
        DELETE FROM budget
        WHERE is_auto_generated = TRUE
          AND to_char(date::date, 'YYYY-MM') = %s
          AND date::date > %s
    """, (ym_str, today))
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT * FROM recurring_budget
        WHERE is_active = TRUE
          AND start_month <= %s
          AND (end_month IS NULL OR end_month >= %s)
    """, (ym_str, ym_str))
    templates = cur.fetchall()
    cur.close()

    inserted = 0
    for t in templates:
        # 실제 날짜 계산 (말일 초과 보정)
        max_day    = _cal.monthrange(year, month)[1]
        actual_day = min(t['day_of_month'], max_day)
        tx_date    = date(year, month, actual_day)

        # ── 핵심 조건: 해당 날짜가 오늘 이후면 생성하지 않음 ──
        if tx_date > today:
            continue

        # 이미 이 템플릿으로 해당 월에 생성된 항목이 있는지 확인
        cur = db.cursor()
        cur.execute("""
            SELECT id, date::date as entry_date FROM budget
            WHERE recurring_id = %s
              AND to_char(date::date, 'YYYY-MM') = %s
        """, (t['id'], ym_str))
        existing = cur.fetchone()
        cur.close()

        if existing:
            # 날짜가 올바른 날짜와 다르면 수정 (예: 1일로 잘못 생성된 경우)
            if existing['entry_date'] != tx_date:
                cur = db.cursor()
                cur.execute("UPDATE budget SET date=%s WHERE id=%s",
                            (tx_date.isoformat(), existing['id']))
                cur.execute("UPDATE card_tx SET date=%s WHERE budget_id=%s",
                            (tx_date.isoformat(), existing['id']))
                cur.close()
                inserted += 1  # 수정도 카운트
            continue  # 이미 생성됨 → 신규 INSERT 스킵

        # 유동 고정비는 금액을 모르므로 0원으로 만들어 두고, 메모가 비어 있으면 입력 안내를 적는다
        is_var = bool(t['is_variable'])
        t_amount = 0 if is_var else t['amount']
        t_memo = t['memo'] or ('유동 고정비 - 이번 달 실제 금액을 입력하세요' if is_var else t['memo'])
        # 새 budget 행 INSERT
        cur = db.cursor()
        cur.execute("""
            INSERT INTO budget
                (date, category, name, type, payment_method,
                 amount, memo, card_id, recurring_id, is_auto_generated)
            VALUES (%s, %s, %s, '지출', %s, %s, %s, %s, %s, TRUE)
            RETURNING id
        """, (tx_date.isoformat(), t['category'], t['name'],
              t['payment_method'], t_amount, t_memo,
              t['card_id'], t['id']))
        budget_id = cur.fetchone()[0]
        cur.close()

        # 통장 연동: 템플릿에 출금 통장이 있고, 연결한 날 이후의 내역이면 통장 잔액에서 차감
        # (연결 이전 날짜의 내역은 이미 통장 잔액에 반영돼 있으므로 건드리지 않는다)
        if t['cash_deposit_id'] and t['deposit_linked_at'] and tx_date >= t['deposit_linked_at']:
            _cur_dep = db.cursor()
            _budget_deposit_apply(_cur_dep, budget_id, t['cash_deposit_id'])
            _cur_dep.close()

        # 카드 연동 처리 (기존 _sync_card_tx 활용)
        if t['card_id']:
            _sync_card_tx(db, budget_id, {
                'card_id':  t['card_id'],
                'date':     tx_date.isoformat(),
                'name':     t['name'],
                'category': t['category'],
                'amount':   t_amount,
                'memo':     t_memo,
            })

        inserted += 1

    if inserted > 0:
        db.commit()
    return inserted


def _sync_card_tx(db, budget_id, data):
    """budget 저장 시 card_tx 자동 동기화"""
    card_id = data.get('card_id') or None
    if card_id:
        cur = db.cursor()
        cur.execute("SELECT id FROM card_tx WHERE budget_id = %s", (budget_id,))
        existing = cur.fetchone()
        cur.close()
        if existing:
            cur = db.cursor()
            cur.execute(
            "UPDATE card_tx SET card_id=%s, date=%s, name=%s, category=%s, amount=%s, memo=%s WHERE budget_id=%s",
            (card_id, data.get('date'), data.get('name'), data.get('category'),
            data.get('amount', 0), data.get('memo'), budget_id)
            )
            cur.close()
        else:
            cur = db.cursor()
            cur.execute(
            "INSERT INTO card_tx (card_id, date, name, category, amount, installment, memo, budget_id) VALUES (%s,%s,%s,%s,%s,1,%s,%s)",
            (card_id, data.get('date'), data.get('name'), data.get('category'),
            data.get('amount', 0), data.get('memo'), budget_id)
            )
            cur.close()
    else:
        cur = db.cursor()
        cur.execute("DELETE FROM card_tx WHERE budget_id = %s", (budget_id,))
        cur.close()


@app.route('/api/budget', methods=['GET', 'POST'])
def api_budget():
    db = get_db()
    if request.method == 'GET':
        year  = request.args.get('year')
        month = request.args.get('month')

        # ── [추가] 해당 연월의 고정지출 자동 생성 ──
        if year and month:
            try:
                _generate_recurring_budget(db, int(year), int(month))
            except Exception as e:
                print("Error in _generate_recurring_budget:", e)

        query = """SELECT b.*, c.card_name
                   FROM budget b
                   LEFT JOIN card_info c ON b.card_id = c.id"""
        params = []
        if year and month:
            query += " WHERE to_char(b.date::date, 'YYYY') = %s AND to_char(b.date::date, 'MM') = %s"
            params = [year, month.zfill(2)]
        query += " ORDER BY b.date DESC"
        cur = db.cursor()
        cur.execute(query, params)
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    type_ = data.get('type', '')

    # 카테고리 미설정 시 규칙 자동 적용
    if not data.get('category'):
        auto_cat = _apply_budget_category_rule(db, data.get('name', ''))
        if auto_cat:
            data['category'] = auto_cat

    # recurring_id 컬럼 존재 여부에 따라 INSERT 분기
    cur = db.cursor()
    cur.execute(
        "INSERT INTO budget (date,category,name,type,payment_method,amount,memo,card_id,is_auto_generated) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,FALSE) RETURNING id",
        (data['date'], data.get('category'), data.get('name'), type_,
         data.get('payment_method'), data['amount'], data.get('memo'),
         data.get('card_id') or None)
    )
    budget_id = cur.fetchone()[0]
    cur.close()
    _sync_card_tx(db, budget_id, data)
    db.commit()
    db.close()
    return jsonify({'ok': True, 'id': budget_id,
                    'type': type_, 'name': data.get('name'),
                    'date': data.get('date'),
                    'amount': data.get('amount'),
                    'category': data.get('category'),
                    'payment_method': data.get('payment_method'),
                    'card_id': data.get('card_id'),
                    'memo': data.get('memo'),
                    'recurring_id': None}), 201


@app.route('/api/budget/receipt', methods=['POST'])
def api_budget_receipt():
    if 'file' not in request.files:
        return jsonify({'error': '파일이 없습니다.'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': '선택된 파일이 없습니다.'}), 400

    filename = file.filename
    img_bytes = file.read()

    tx_date = date.today().isoformat()
    amount = 0
    name = ''
    memo = f'영수증 첨부: {filename}'
    payment_method = '신용카드'
    type_ = '변동지출'
    category = ''

    # 1. 파일명에서 파싱
    date_m = re.search(r'(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})', filename)
    if date_m:
        tx_date = f"{date_m.group(1)}-{date_m.group(2)}-{date_m.group(3)}"

    amount_m = re.findall(r'(\d{1,3}(?:,\d{3})+|\d{3,7})\s*(?:원|KRW)', filename)
    if amount_m:
        amount = int(amount_m[-1].replace(',', ''))
    else:
        nums = re.findall(r'\d+', filename)
        for num in nums:
            val = int(num)
            if val >= 1000 and val != int(tx_date.replace('-', '')):
                amount = val
                break

    common_stores = {
        '스타벅스': '식비', '이마트': '쇼핑', '다이소': '쇼핑', '쿠팡': '쇼핑', 
        '택시': '교통비', 'CU': '식비', 'GS25': '식비', '세븐일레븐': '식비',
        '맥도날드': '식비', '카페': '식비', '식당': '식비', '파리바게뜨': '식비',
        '올리브영': '쇼핑', '주유소': '교통비', '병원': '의료비', '약국': '의료비'
    }
    for store, cat in common_stores.items():
        if store in filename:
            name = store
            category = cat
            break

    # 2. OCR 시도 (설치되어 있는 경우)
    extracted_text = ""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(img_bytes))
        try:
            import pytesseract
            extracted_text = pytesseract.image_to_string(img, lang='kor+eng')
        except Exception:
            pass
    except Exception:
        pass

    if extracted_text:
        if amount == 0:
            amts = re.findall(r'(?:합계|금액|결제금액|총액|승인금액)\s*[:=]?\s*([\d,]+)\s*(?:원)?', extracted_text)
            if amts:
                amount = int(amts[0].replace(',', ''))
            else:
                nums = re.findall(r'\b\d{1,3}(?:,\d{3})+\b', extracted_text)
                if nums:
                    amount = int(nums[-1].replace(',', ''))
        
        if date_m is None:
            dt_m = re.search(r'(20\d{2})[-/.](\d{2})[-/.](\d{2})', extracted_text)
            if dt_m:
                tx_date = f"{dt_m.group(1)}-{dt_m.group(2)}-{dt_m.group(3)}"

        if not name:
            lines = [line.strip() for line in extracted_text.split('\n') if line.strip()]
            for line in lines:
                for store, cat in common_stores.items():
                    if store in line:
                        name = store
                        category = cat
                        break
                if name: break
            if not name and lines:
                cleaned = re.sub(r'[^\w\s]', '', lines[0]).strip()
                if cleaned and not cleaned.isdigit():
                    name = cleaned[:15]

    if not name:
        name = os.path.splitext(filename)[0][:15]
    if amount == 0:
        amount = 10000
    
    db = get_db()
    if not category:
        auto_cat = _apply_budget_category_rule(db, name)
        if auto_cat:
            category = auto_cat
        else:
            category = '식비'

    cur = db.cursor()
    try:
        cur.execute(
            "INSERT INTO budget (date, category, name, type, payment_method, amount, memo) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (tx_date, category, name, type_, payment_method, amount, memo)
        )
        budget_id = cur.fetchone()[0]
        db.commit()
    except Exception as e:
        db.rollback()
        cur.close()
        db.close()
        return jsonify({'error': f'DB 저장 실패: {str(e)}'}), 500
    cur.close()
    db.close()

    return jsonify({
        'ok': True,
        'budget_id': budget_id,
        'parsed': {
            'date': tx_date,
            'category': category,
            'name': name,
            'amount': amount,
            'memo': memo
        }
    }), 201


@app.route('/api/budget/<int:rid>', methods=['PUT', 'DELETE'])
def api_budget_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        type_ = data.get('type', '')

        # 현재 행의 recurring_id, date 조회 (컬럼 없으면 None)
        try:
            cur = db.cursor()
            cur.execute("SELECT recurring_id, date FROM budget WHERE id=%s", (rid,))
            row = cur.fetchone()
            recurring_id = row[0] if row else None
            row_date     = row[1] if row else None
            cur.close()
        except Exception:
            db.rollback()
            recurring_id = None
            row_date     = None

        cur = db.cursor()
        new_recurring_id = data.get('recurring_id') or recurring_id or None
        cur.execute(
            "UPDATE budget SET date=%s,category=%s,name=%s,type=%s,payment_method=%s,amount=%s,memo=%s,card_id=%s,recurring_id=%s WHERE id=%s",
            (data.get('date'), data.get('category'), data.get('name'), type_,
             data.get('payment_method'), data.get('amount', 0), data.get('memo'),
             data.get('card_id') or None, new_recurring_id, rid)
        )
        recurring_id = new_recurring_id
        cur.close()

        # 고정지출: 마스터 + 이후 모든 월 동기화
        if type_ == '고정지출' and recurring_id:
            try:
                cur = db.cursor()
                cur.execute(
                    "UPDATE recurring_budget SET name=%s,category=%s,payment_method=%s,card_id=%s,amount=%s,memo=%s WHERE id=%s",
                    (data.get('name'), data.get('category'), data.get('payment_method'),
                     data.get('card_id') or None, data.get('amount', 0), data.get('memo'), recurring_id)
                )
                cur.close()
                cur = db.cursor()
                cur.execute(
                    "UPDATE budget SET name=%s,category=%s,payment_method=%s,card_id=%s,amount=%s,memo=%s "
                    "WHERE recurring_id=%s AND date > %s",
                    (data.get('name'), data.get('category'), data.get('payment_method'),
                     data.get('card_id') or None, data.get('amount', 0), data.get('memo'),
                     recurring_id, row_date)
                )
                cur.close()
            except Exception:
                db.rollback()

        # 통장과 연결된 고정비 내역이면 금액 변경분을 통장 잔액에 반영 (같은 반복 항목의 이후 달도 함께)
        _cur_dep = db.cursor()
        _cur_dep.execute("SELECT id FROM budget WHERE id=%s OR (recurring_id IS NOT NULL AND recurring_id=%s)", (rid, recurring_id))
        for _r in _cur_dep.fetchall():
            _budget_deposit_resync(db.cursor(), _r['id'])
        _cur_dep.close()

        _sync_card_tx(db, rid, data)

        # 카테고리가 설정된 경우 항목명을 키워드로 학습
        new_category = data.get('category', '')
        new_name     = data.get('name', '')
        rule_id = None
        if new_category and new_name:
            rule_id = _learn_budget_category(db, new_name, new_category)

        db.commit()
        db.close()
        return jsonify({'ok': True, 'id': rid,
                        'type': type_, 'name': new_name,
                        'date': data.get('date'),
                        'amount': data.get('amount'),
                        'category': new_category,
                        'payment_method': data.get('payment_method'),
                        'card_id': data.get('card_id'),
                        'memo': data.get('memo'),
                        'recurring_id': recurring_id,
                        'learned':   rule_id is not None,
                        'rule_id':   rule_id,
                        'keyword':   new_name     if rule_id else None})

    # DELETE
    mode = request.args.get('mode', 'single')  # 'single' | 'forward'
    cur = db.cursor()
    cur.execute("SELECT recurring_id, date FROM budget WHERE id=%s", (rid,))
    row = cur.fetchone()
    recurring_id = row[0] if row else None
    row_date     = row[1] if row else None
    cur.close()

    if mode == 'forward' and recurring_id:
        # 이 날짜 이후 + 이 행 포함 모두 삭제, 반복 비활성화
        cur = db.cursor()
        cur.execute("SELECT id FROM budget WHERE recurring_id=%s AND date >= %s", (recurring_id, row_date))
        for _r in cur.fetchall():
            _budget_deposit_release(db.cursor(), _r['id'])      # 통장에서 뺀 돈 되돌림
        cur.close()
        cur = db.cursor()
        cur.execute(
            "DELETE FROM card_tx WHERE budget_id IN "
            "(SELECT id FROM budget WHERE recurring_id=%s AND date >= %s)",
            (recurring_id, row_date)
        )
        cur.close()
        cur = db.cursor()
        cur.execute("DELETE FROM budget WHERE recurring_id=%s AND date >= %s", (recurring_id, row_date))
        cur.close()
        cur = db.cursor()
        cur.execute("UPDATE recurring_budget SET is_active=FALSE WHERE id=%s", (recurring_id,))
        cur.close()
    else:
        _budget_deposit_release(db.cursor(), rid)               # 통장에서 뺀 돈 되돌림
        cur = db.cursor()
        cur.execute("DELETE FROM card_tx WHERE budget_id=%s", (rid,))
        cur.close()
        cur = db.cursor()
        cur.execute("DELETE FROM budget WHERE id=%s", (rid,))
        cur.close()

    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── 고정지출 템플릿 관리 ──────────────────────────────────────
@app.route('/api/recurring-budget', methods=['GET', 'POST'])
def api_recurring_budget():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("""
            SELECT r.*, c.card_name, d.name AS deposit_name
            FROM recurring_budget r
            LEFT JOIN card_info c ON r.card_id = c.id
            LEFT JOIN cash_deposits d ON r.cash_deposit_id = d.id
            ORDER BY r.day_of_month, r.name
        """)
        rows = cur.fetchall()
        cur.close(); db.close()
        return jsonify(rows_to_list(rows))

    d = request.json or {}
    err = _validate_recurring_payload(d) or _check_recurring_deposit(db, d)
    if err:
        db.close()
        return jsonify({'error': err}), 400
    _dep = None if d.get('card_id') else (d.get('cash_deposit_id') or None)
    cur = db.cursor()
    cur.execute("""
        INSERT INTO recurring_budget
            (name, category, payment_method, amount, card_id,
             day_of_month, start_month, end_month, memo, is_variable, cash_deposit_id, deposit_linked_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """, (d.get('name'), d.get('category'), d.get('payment_method'),
          0 if d.get('is_variable') else d.get('amount', 0), d.get('card_id') or None,
          d.get('day_of_month', 1), d.get('start_month'),
          d.get('end_month') or None, d.get('memo'), bool(d.get('is_variable')),
          _dep, date.today().isoformat() if _dep else None))
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True}), 201


def _validate_recurring_payload(d):
    """고정지출 템플릿 입력값 검사. 문제가 있으면 안내 문구를, 정상이면 None 을 돌려준다."""
    import re as _re
    if not (d.get('name') or '').strip():
        return '지출명을 입력해 주세요.'
    try:
        day = int(d.get('day_of_month', 1))
    except (TypeError, ValueError):
        return '매월 일자는 1~31 사이 숫자로 입력해 주세요.'
    if not 1 <= day <= 31:
        return '매월 일자는 1~31 사이 숫자로 입력해 주세요.'
    if not _re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', str(d.get('start_month') or '')):
        return '시작 월을 YYYY-MM 형식으로 입력해 주세요.'
    end = d.get('end_month')
    if end and not _re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', str(end)):
        return '종료 월을 YYYY-MM 형식으로 입력해 주세요.'
    if end and str(end) < str(d.get('start_month')):
        return '종료 월은 시작 월보다 빠를 수 없습니다.'
    if not d.get('is_variable'):
        try:
            if float(d.get('amount') or 0) <= 0:
                return '금액을 입력하거나, 매달 달라지는 항목이면 \'유동\'으로 체크해 주세요.'
        except (TypeError, ValueError):
            return '금액은 숫자로 입력해 주세요.'
    return None


def _check_recurring_deposit(db, d):
    """출금 통장이 지정됐다면 실제 있는 일반 통장인지 확인한다(예수금 합계 행은 불가). 문제 있으면 안내 문구."""
    dep = d.get('cash_deposit_id')
    if not dep or d.get('card_id'):
        return None
    cur = db.cursor()
    cur.execute("SELECT is_system FROM cash_deposits WHERE id=%s", (dep,))
    r = cur.fetchone()
    cur.close()
    if not r:
        return '선택한 통장을 찾을 수 없습니다.'
    if r['is_system']:
        return '예수금은 출금 통장으로 지정할 수 없습니다. 현금관리의 일반 통장을 선택하세요.'
    return None


@app.route('/api/recurring-budget/<int:rid>', methods=['PUT', 'DELETE'])
def api_recurring_budget_detail(rid):
    db = get_db()
    this_month_start = date.today().replace(day=1).isoformat()
    if request.method == 'DELETE':
        # 템플릿을 완전히 삭제한다 (이전의 '비활성화'가 아니라 목록에서도 사라진다).
        # ?mode=with_entries : 이번 달 이후 이 템플릿으로 만들어진 가계부 내역(과 카드 내역)도 함께 삭제
        # 그 외(기본)        : 이미 만들어진 내역은 그대로 두고 템플릿과의 연결만 끊는다
        mode = request.args.get('mode', 'template_only')
        cur = db.cursor()
        cur.execute("SELECT id FROM recurring_budget WHERE id=%s", (rid,))
        if not cur.fetchone():
            cur.close(); db.close()
            return jsonify({'error': '이미 삭제되었거나 없는 템플릿입니다.'}), 404
        removed = 0
        if mode == 'with_entries':
            cur.execute("SELECT id FROM budget WHERE recurring_id=%s AND date::date >= %s", (rid, this_month_start))
            for _r in cur.fetchall():
                _budget_deposit_release(db.cursor(), _r['id'])      # 통장에서 뺀 돈 되돌림
            cur.execute("DELETE FROM card_tx WHERE budget_id IN "
                        "(SELECT id FROM budget WHERE recurring_id=%s AND date::date >= %s)", (rid, this_month_start))
            cur.execute("DELETE FROM budget WHERE recurring_id=%s AND date::date >= %s", (rid, this_month_start))
            removed = cur.rowcount
        cur.execute("UPDATE budget SET recurring_id=NULL WHERE recurring_id=%s", (rid,))   # 남은 내역은 연결만 해제
        cur.execute("DELETE FROM recurring_budget WHERE id=%s", (rid,))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True, 'removed_entries': removed})

    d = request.json or {}
    err = _validate_recurring_payload(d) or _check_recurring_deposit(db, d)
    if err:
        db.close()
        return jsonify({'error': err}), 400
    new_dep = None if d.get('card_id') else (d.get('cash_deposit_id') or None)
    cur = db.cursor()
    cur.execute("SELECT cash_deposit_id, deposit_linked_at FROM recurring_budget WHERE id=%s", (rid,))
    _old = cur.fetchone()
    # 출금 통장을 새로 지정하거나 바꾼 날부터의 내역이 통장에서 차감된다 (이미 차감 중이던 통장 그대로면 시작일 유지)
    if _old and new_dep and _old['cash_deposit_id'] == new_dep and _old['deposit_linked_at']:
        linked_at = _old['deposit_linked_at'].isoformat()
    else:
        linked_at = date.today().isoformat() if new_dep else None
    cur.execute("""
        UPDATE recurring_budget
        SET name=%s, category=%s, payment_method=%s, amount=%s, card_id=%s,
            day_of_month=%s, start_month=%s, end_month=%s, memo=%s, is_active=%s, is_variable=%s,
            cash_deposit_id=%s, deposit_linked_at=%s
        WHERE id=%s
    """, (d.get('name'), d.get('category'), d.get('payment_method'),
          0 if d.get('is_variable') else d.get('amount', 0), d.get('card_id') or None,
          int(d.get('day_of_month', 1)), d.get('start_month'),
          d.get('end_month') or None, d.get('memo'),
          d.get('is_active', True), bool(d.get('is_variable')),
          new_dep, linked_at, rid))
    if cur.rowcount == 0:
        cur.close(); db.close()
        return jsonify({'error': '없는 템플릿입니다.'}), 404
    # 이번 달 이후에 이미 만들어진 내역에도 이름/금액/카테고리/카드/메모를 반영한다 (지난 달 내역은 그대로).
    # 일자 변경은 가계부 화면을 열 때 _generate_recurring_budget 이 이번 달 내역의 날짜를 바로잡는다.
    is_var = bool(d.get('is_variable'))
    # 유동 고정비는 그달 실제로 입력한 금액을 지키기 위해 금액은 덮어쓰지 않는다 (메모도 사용자가 고친 것을 지키려고 건드리지 않음)
    if is_var:
        cur.execute("""UPDATE budget SET name=%s, category=%s, payment_method=%s, card_id=%s
                       WHERE recurring_id=%s AND date::date >= %s RETURNING id, date::date::text AS d, amount, memo""",
                    (d.get('name'), d.get('category'), d.get('payment_method'),
                     d.get('card_id') or None, rid, this_month_start))
    else:
        cur.execute("""UPDATE budget SET name=%s, category=%s, payment_method=%s, amount=%s, memo=%s, card_id=%s
                       WHERE recurring_id=%s AND date::date >= %s RETURNING id, date::date::text AS d, amount, memo""",
                    (d.get('name'), d.get('category'), d.get('payment_method'), d.get('amount', 0),
                     d.get('memo'), d.get('card_id') or None, rid, this_month_start))
    for r in cur.fetchall():
        _sync_card_tx(db, r['id'], {'card_id': d.get('card_id') or None, 'date': r['d'], 'name': d.get('name'),
                                    'category': d.get('category'), 'amount': r['amount'], 'memo': r['memo']})
        _budget_deposit_resync(db.cursor(), r['id'])      # 금액이 바뀐 내역은 연결된 통장 잔액도 차이만큼 맞춘다
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 가계부 카테고리 ─────────────────────────────────────
@app.route('/api/budget-categories', methods=['GET', 'POST'])
def api_budget_categories():
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        cur.execute("SELECT id, name FROM budget_categories ORDER BY sort_order, id")
        rows = cur.fetchall()
        db.close()
        return jsonify([{'id': r['id'], 'name': r['name']} for r in rows])
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        db.close()
        return jsonify({'error': 'name required'}), 400
    cur.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM budget_categories")
    next_order = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO budget_categories (name, sort_order) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
        (name, next_order)
    )
    db.commit()
    db.close()
    return jsonify({'ok': True})

@app.route('/api/budget-categories/<int:cid>', methods=['DELETE'])
def api_budget_category_delete(cid):
    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM budget_categories WHERE id=%s", (cid,))
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 가계부 자동 분류 규칙 ──────────────────────────────────
@app.route('/api/budget-category-rules', methods=['GET', 'POST'])
def api_budget_category_rules():
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        cur.execute("SELECT id, keyword, category FROM budget_category_rules ORDER BY id DESC")
        rows = cur.fetchall()
        db.close()
        return jsonify(rows_to_list(rows))
    data = request.json or {}
    kw  = (data.get('keyword') or '').strip()
    cat = (data.get('category') or '').strip()
    if not kw or not cat:
        db.close()
        return jsonify({'error': 'keyword and category required'}), 400
    cur.execute(
        "INSERT INTO budget_category_rules (keyword, category) VALUES (%s, %s) "
        "ON CONFLICT (keyword) DO UPDATE SET category = EXCLUDED.category",
        (kw, cat)
    )
    db.commit()
    db.close()
    return jsonify({'ok': True})

@app.route('/api/budget-category-rules/<int:rid>', methods=['DELETE', 'PUT'])
def api_budget_category_rule_detail(rid):
    db = get_db()
    cur = db.cursor()
    if request.method == 'PUT':
        data = request.json or {}
        kw  = (data.get('keyword') or '').strip()
        cat = (data.get('category') or '').strip()
        if kw and cat:
            cur.execute("DELETE FROM budget_category_rules WHERE id=%s", (rid,))
            cur.execute(
                "INSERT INTO budget_category_rules (keyword, category) VALUES (%s, %s) "
                "ON CONFLICT (keyword) DO UPDATE SET category = EXCLUDED.category",
                (kw, cat)
            )
    else:
        cur.execute("DELETE FROM budget_category_rules WHERE id=%s", (rid,))
    db.commit()
    db.close()
    return jsonify({'ok': True})


def _apply_budget_category_rule(db, name):
    """항목명에 매칭되는 규칙이 있으면 카테고리를 반환."""
    if not name:
        return None
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT keyword, category FROM budget_category_rules ORDER BY LENGTH(keyword) DESC"
        )
        rules = cur.fetchall()
        cur.close()
        name_lower = name.lower()
        for r in rules:
            if r['keyword'].lower() in name_lower:
                return r['category']
    except Exception:
        pass
    return None


def _learn_budget_category(db, name, category):
    """항목명을 키워드로 학습. 새로 등록된 경우 rule_id 반환, 아니면 None."""
    if not name or not category:
        return None
    try:
        cur = db.cursor()
        cur.execute("SELECT keyword FROM budget_category_rules")
        rules = cur.fetchall()
        cur.close()
        name_lower = name.lower()
        # 이미 커버되는 규칙이 있으면 등록하지 않음
        if any(r['keyword'].lower() in name_lower for r in rules):
            return None
        cur = db.cursor()
        cur.execute(
            "INSERT INTO budget_category_rules (keyword, category) VALUES (%s, %s) "
            "ON CONFLICT (keyword) DO UPDATE SET category = EXCLUDED.category RETURNING id",
            (name, category)
        )
        row = cur.fetchone()
        cur.close()
        return row[0] if row else None
    except Exception:
        return None


# ── API: 카드 정보 ───────────────────────────────────────────
@app.route('/api/cards', methods=['GET', 'POST'])
def api_cards():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM card_info ORDER BY card_num")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO card_info (card_num, card_name, limit_amount, payment_day, billing_day, benefit) VALUES (%s,%s,%s,%s,%s,%s)",
    (data['card_num'], data.get('card_name'), data.get('limit_amount', 0),
    data.get('payment_day'), data.get('billing_day'), data.get('benefit'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/cards/<int:cid>', methods=['PUT', 'DELETE'])
def api_card_detail(cid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE card_info SET card_num=%s, card_name=%s, limit_amount=%s, payment_day=%s, billing_day=%s, benefit=%s WHERE id=%s",
        (data.get('card_num'), data.get('card_name'), data.get('limit_amount', 0),
        data.get('payment_day'), data.get('billing_day'), data.get('benefit'), cid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM card_info WHERE id = %s", (cid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 카드 거래내역 ───────────────────────────────────────
@app.route('/api/card-tx', methods=['GET', 'POST'])
def api_card_tx():
    db = get_db()
    if request.method == 'GET':
        card_id = request.args.get('card_id')
        year    = request.args.get('year')
        month   = request.args.get('month')
        query   = "SELECT t.*, c.card_name FROM card_tx t LEFT JOIN card_info c ON t.card_id = c.id"
        params  = []
        conds   = []
        if card_id:
            conds.append("t.card_id = %s"); params.append(card_id)
        if year and month:
            conds.append("to_char(t.date::date, 'YYYY') = %s"); params.append(year)
            conds.append("to_char(t.date::date, 'MM') = %s"); params.append(month.zfill(2))
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY t.date DESC"
        cur = db.cursor()
        cur.execute(query, params)
        rows = cur.fetchall()
        cur.close()
        total = sum(r['amount'] for r in rows)
        # 카테고리별 집계 (없는 건 → '미분류')
        cat_map = {}
        for r in rows:
            cat = r['category'] or '미분류'
            cat_map[cat] = cat_map.get(cat, 0) + r['amount']
        by_category = sorted(
            [{'category': c, 'total': t} for c, t in cat_map.items()],
            key=lambda x: x['total'], reverse=True
        )
        # 자금 그룹별 집계
        cur = db.cursor()
        cur.execute("SELECT id, name FROM fund_groups")
        fund_group_names = {r['id']: r['name'] for r in cur.fetchall()}
        cur.close()
        fund_map = {}
        for r in rows:
            gid = r['fund_group_id']
            name = fund_group_names.get(gid, '미지정') if gid else '미지정'
            fund_map[name] = fund_map.get(name, 0) + r['amount']
        by_fund_group = sorted(
            [{'name': n, 'total': t} for n, t in fund_map.items()],
            key=lambda x: x['total'], reverse=True
        )
        db.close()
        return jsonify({'rows': rows_to_list(rows), 'total': total,
                        'by_category': by_category, 'by_fund_group': by_fund_group})

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO card_tx (card_id, date, name, category, amount, installment, memo) VALUES (%s,%s,%s,%s,%s,%s,%s)",
    (data.get('card_id'), data['date'], data.get('name'), data.get('category'),
    data['amount'], data.get('installment', 1), data.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/card-tx/<int:rid>', methods=['PUT', 'DELETE'])
def api_card_tx_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        category = data.get('category') or ''
        locked = 1 if category else 0
        fund_group_id = data.get('fund_group_id')
        fund_group_locked = 1 if fund_group_id else 0
        cur = db.cursor()
        cur.execute(
        "UPDATE card_tx SET card_id=%s, date=%s, name=%s, category=%s, amount=%s, installment=%s, memo=%s,"
        " category_locked=%s, fund_group_id=%s, fund_group_locked=%s WHERE id=%s",
        (data.get('card_id'), data.get('date'), data.get('name'), category,
        data.get('amount', 0), data.get('installment', 1), data.get('memo'),
        locked, fund_group_id, fund_group_locked, rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM card_tx WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/card-tx/bulk', methods=['DELETE'])
def api_card_tx_bulk_delete():
    data = request.json or {}
    ids  = data.get('ids', [])
    if not ids:
        return jsonify({'error': 'ids가 필요합니다'}), 400
    db = get_db()
    placeholders = ','.join('%s' * len(ids))
    cur = db.cursor()
    cur.execute(f"DELETE FROM card_tx WHERE id IN ({placeholders})", ids)
    deleted = cur.rowcount
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True, 'deleted': deleted})


# ── API: 가계부 대조 ──────────────────────────────────────────
@app.route('/api/card-reconcile')
def api_card_reconcile():
    """카드 거래내역 ↔ 가계부 자동 매칭"""
    card_id = request.args.get('card_id', type=int)
    year    = request.args.get('year',    type=int)
    month   = request.args.get('month',   type=int)
    if not all([card_id, year, month]):
        return jsonify({'error': 'card_id, year, month 필요'}), 400

    from datetime import timedelta
    first_day   = date(year, month, 1)
    last_month  = month % 12 + 1
    last_year   = year + (1 if month == 12 else 0)
    last_day    = date(last_year, last_month, 1) - timedelta(days=1)
    range_start = (first_day - timedelta(days=3)).isoformat()
    range_end   = (last_day  + timedelta(days=3)).isoformat()
    ym = f"{year}-{month:02d}"

    db  = get_db()
    cur = db.cursor()

    cur.execute("""
        SELECT id, date, name, category, amount, installment, memo
        FROM card_tx
        WHERE card_id = %s AND to_char(date::date, 'YYYY-MM') = %s
        ORDER BY date, id
    """, (card_id, ym))
    card_txs = rows_to_list(cur.fetchall())

    cur.execute("""
        SELECT id, date, name, category, amount, payment_method, memo
        FROM budget
        WHERE date >= %s AND date <= %s AND amount > 0
        ORDER BY date, id
    """, (range_start, range_end))
    budget_entries = rows_to_list(cur.fetchall())
    cur.close(); db.close()

    used = set()
    result = []
    for tx in card_txs:
        tx_date   = date.fromisoformat(str(tx['date'])[:10])
        tx_amount = int(tx['amount'])
        best = None; best_days = 999
        for b in budget_entries:
            if b['id'] in used or int(b['amount']) != tx_amount:
                continue
            diff = abs((tx_date - date.fromisoformat(str(b['date'])[:10])).days)
            if diff <= 3 and diff < best_days:
                best_days = diff; best = b
        if best:
            used.add(best['id'])
            result.append({**tx, 'status': 'matched',
                           'budget_id': best['id'], 'budget_name': best['name'],
                           'budget_date': str(best['date'])[:10],
                           'budget_cat': best.get('category',''), 'date_diff': best_days})
        else:
            result.append({**tx, 'status': 'unmatched', 'budget_id': None})

    matched   = sum(1 for r in result if r['status'] == 'matched')
    unmatched = len(result) - matched
    return jsonify({'items': result, 'matched': matched,
                    'unmatched': unmatched, 'total': len(result)})


@app.route('/api/card-reconcile/add-budget', methods=['POST'])
def api_card_reconcile_add_budget():
    """미매칭 카드 거래를 가계부에 일괄 추가"""
    data        = request.json or {}
    card_tx_ids = data.get('card_tx_ids', [])
    card_id     = data.get('card_id')
    if not card_tx_ids:
        return jsonify({'ok': True, 'added': 0})

    db  = get_db()
    cur = db.cursor()
    placeholders = ','.join(['%s'] * len(card_tx_ids))
    cur.execute(f"SELECT id, date, name, category, amount, memo FROM card_tx WHERE id IN ({placeholders})",
                card_tx_ids)
    txs = rows_to_list(cur.fetchall())
    added = 0
    for tx in txs:
        cur.execute("""
            INSERT INTO budget (date, category, name, type, payment_method, amount, memo, card_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (str(tx['date'])[:10], tx.get('category') or '', tx.get('name') or '',
              '변동', '카드', int(tx['amount']), tx.get('memo') or '', card_id))
        added += 1
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True, 'added': added})


@app.route('/api/card-tx/auto-categorize', methods=['POST'])
def api_card_tx_auto_categorize():
    data    = request.json or {}
    card_id = data.get('card_id')
    year    = data.get('year')
    month   = data.get('month')

    db = get_db()
    query  = "SELECT id, name FROM card_tx WHERE category_locked = 0"
    params = []
    if card_id:
        query += " AND card_id = %s"; params.append(card_id)
    if year and month:
        query += " AND to_char(date::date, 'YYYY') = %s AND to_char(date::date, 'MM') = %s"
        params += [year, month.zfill(2)]

    cur = db.cursor()
    cur.execute(query, params)
    rows = cur.fetchall()
    cur.close()
    updated = 0
    for row in rows:
        hint = _get_category_hint(db, row['name'])
        if hint:
            cur = db.cursor()
            cur.execute("UPDATE card_tx SET category=%s WHERE id=%s", (hint, row['id']))
            cur.close()
            updated += 1
    db.commit()
    db.close()
    return jsonify({'ok': True, 'updated': updated})


# ── 포지션 계산 헬퍼 ─────────────────────────────────────────
def calc_position(transactions):
    qty = 0.0
    avg_cost = 0.0
    realized = 0.0
    for tx in transactions:
        tq = float(tx['quantity'] or 0)
        tp = float(tx['price'] or 0)
        if tq <= 0:
            continue
        if tx['tx_type'] in ('buy', '매수'):
            new_qty = qty + tq
            avg_cost = (qty * avg_cost + tq * tp) / new_qty if new_qty > 0 else 0.0
            qty = new_qty
        else:  # sell
            realized += (tp - avg_cost) * tq
            qty = max(0.0, qty - tq)
            if qty == 0.0:
                avg_cost = 0.0
    return qty, avg_cost, realized


def _override_seed(row):
    """
    종목 row 에서 (강제수량, 강제평단, 기준점 tx id) 를 뽑는다.
    강제 지정값이 전혀 없으면 None (= 거래내역만으로 계산).
    """
    qty_ov = _override_val(_row_get(row, 'qty_override'))
    avg_ov = _override_val(_row_get(row, 'avg_price_override'))
    if qty_ov is None and avg_ov is None:
        return None
    return (qty_ov, avg_ov, int(_sf(_row_get(row, 'override_anchor_tx_id', 0))))


def _override_seed_map(db, table):
    """강제 지정값이 있는 종목들의 seed 맵 {종목 id: (수량, 평단, 기준점)}."""
    cur = db.cursor()
    cur.execute(f"SELECT id, qty_override, avg_price_override, override_anchor_tx_id FROM {table} "
                f"WHERE qty_override IS NOT NULL OR avg_price_override IS NOT NULL")
    seeds = {}
    for r in cur.fetchall():
        seed = _override_seed(r)
        if seed:
            seeds[r['id']] = seed
    cur.close()
    return seeds


def _walk_positions(txs, seed=None):
    """
    한 종목의 거래를 날짜·id 순으로 훑으며 이동평균 포지션을 굴린다.
    실현손익 계산과 포지션(수량·평단가) 계산을 한 곳에서 처리하는 공용 함수.

    seed = (강제수량, 강제평단, 기준점 tx id) — 수기로 수정한 종목에만 주어진다.
    기준점(anchor)을 지나는 첫 거래 직전에 포지션을 강제값으로 덮어쓰므로,
    그 이후 매도는 '강제 평단가 대비' 수익으로 계산된다.
    (이 seed 가 없으면 원가를 0으로 보고 매도금액 전체가 수익으로 잡혀버린다)

    매수는 평단가를 가중평균으로 갱신하고, 매도는 평단가를 유지한다.

    반환: (tx id -> 매도 실현손익, 최종 수량, 최종 평단가)
    """
    qty_ov = avg_ov = None
    anchor = -1
    if seed:
        qty_ov, avg_ov, anchor = seed

    qty, avg = 0.0, 0.0
    seeded = seed is None          # seed 가 없으면 덮어쓸 것이 없다
    out = {}

    def apply_seed():
        nonlocal qty, avg, seeded
        if qty_ov is not None:
            qty = qty_ov
        if avg_ov is not None:
            avg = avg_ov
        seeded = True

    for tx in txs:
        # 기준점 이전 거래는 이미 강제값에 반영된 것으로 보고 평소대로 굴리다가,
        # 기준점을 넘는 첫 거래 직전에 포지션을 강제값으로 교체한다.
        if not seeded and _sf(tx['id']) > anchor:
            apply_seed()
        tq = _sf(tx['quantity'])
        tp = _sf(tx['price'])
        if tq <= 0:
            out[tx['id']] = 0.0
            continue
        if tx['tx_type'] in ('buy', '매수'):
            new_qty = qty + tq
            avg = (qty * avg + tq * tp) / new_qty if new_qty > 0 else 0.0
            qty = new_qty
            out[tx['id']] = 0.0
        elif tx['tx_type'] in ('sell', '매도'):
            out[tx['id']] = (tp - avg) * tq
            qty = max(0.0, qty - tq)
            if qty == 0.0:
                avg = 0.0
        else:
            out[tx['id']] = 0.0

    if not seeded:      # 기준점 이후 거래가 하나도 없는 경우
        apply_seed()
    return out, qty, avg


def _acct_of(tx):
    """거래 행에서 account_id 를 꺼낸다. 컬럼이 없는 행(구버전 쿼리)은 '계좌 미지정'(None)으로 본다."""
    try:
        return tx['account_id']
    except (KeyError, IndexError):
        return None


def _seed_account(accounts):
    """
    수기 강제값(종목 전체의 수량·평단)을 어느 계좌 묶음에 적용할지 정한다.
    종목의 거래가 전부 한 계좌에만 있으면 '그 계좌의 값'이 곧 전체 값이므로 그 계좌에 적용한다.
    그 밖(거래 없음, 여러 계좌)은 '계좌 미지정'(None) 묶음에 적용한다.
    """
    accounts = set(accounts)
    return next(iter(accounts)) if len(accounts) == 1 else None


def _item_accounts(db, tx_table, col):
    """{종목 id: 거래가 있는 계좌 id 집합}"""
    cur = db.cursor()
    cur.execute(f"SELECT DISTINCT {col} AS item_id, account_id FROM {tx_table}")
    out = {}
    for r in cur.fetchall():
        out.setdefault(r['item_id'], set()).add(r['account_id'])
    cur.close()
    return out


def _walk_positions_by_account(txs, seed=None):
    """
    같은 종목의 거래를 계좌별로 나눠 각각 이동평균 포지션을 굴린 뒤 합친다.
    증권사마다 평단가·실현손익이 따로 계산되므로 '종목 × 계좌' 단위가 맞다.

    - 수기 강제값(seed)을 적용할 묶음은 _seed_account() 가 정한다.
    - 반환: (tx id -> 매도 실현손익, 전체 수량, 전체 평단가(수량 가중평균))
    """
    groups = {}
    for tx in txs:
        groups.setdefault(_acct_of(tx), []).append(tx)
    target = _seed_account(groups)
    if seed is not None and target not in groups:
        groups[target] = []      # 강제값은 거래가 없어도 적용돼야 한다

    out, tot_qty, tot_cost = {}, 0.0, 0.0
    for acct, grp in groups.items():
        pnl_map, qty, avg = _walk_positions(grp, seed if acct == target else None)
        out.update(pnl_map)
        tot_qty += qty
        tot_cost += qty * avg
    return out, tot_qty, (tot_cost / tot_qty if tot_qty > 0 else 0.0)


def recalc_realized_pnl(db, item_id, is_etf=False):
    """해당 종목의 모든 거래를 날짜순으로 다시 훑어 매도 건의 실현손익을 일괄 재계산/저장한다.
    과거 거래 하나를 수정/삭제해도 이후 매도 건들의 실현손익이 항상 정합성을 유지하도록 한다.
    수기로 수량·평단가를 수정한 종목은 그 강제값을 출발점으로 삼아 계산한다."""
    cur = db.cursor()
    table = 'etf_tx' if is_etf else 'stock_tx'
    col = 'etf_id' if is_etf else 'stock_id'
    master = 'etf' if is_etf else 'stocks'

    cur.execute(f"SELECT id, qty_override, avg_price_override, override_anchor_tx_id FROM {master} WHERE id = %s",
                (item_id,))
    seed = _override_seed(cur.fetchone())

    cur.execute(f"SELECT id, tx_date, tx_type, price, quantity, account_id FROM {table} WHERE {col} = %s ORDER BY tx_date, id",
                (item_id,))
    txs = cur.fetchall()

    pnl_map, _qty, _avg = _walk_positions_by_account(txs, seed)
    for tx in txs:
        if tx['tx_type'] in ('sell', '매도'):
            cur.execute(f"UPDATE {table} SET realized_pnl = %s WHERE id = %s",
                        (pnl_map.get(tx['id'], 0.0), tx['id']))
    cur.close()


def compute_realized_pnl_map(rows, key_col, seeds=None):
    """주어진 거래 목록을 종목별로 묶어 날짜순으로 재계산한 매도 건 실현손익 맵(tx id -> 값)을 반환한다.
    저장된 컬럼값에 의존하지 않고 항상 거래내역 자체에서 다시 계산하므로 쓰기 경합/누락에도 안전하다.

    seeds: {종목 id: (강제수량, 강제평단, 기준점)} — 수기로 수정한 종목은 그 평단가를
    출발점으로 삼아야 매도 수익이 '매도금액 전체'로 잡히지 않는다."""
    from collections import defaultdict
    seeds = seeds or {}
    groups = defaultdict(list)
    for r in rows:
        groups[r[key_col]].append(r)
    result = {}
    for item_id, grp in groups.items():
        grp_sorted = sorted(grp, key=lambda r: (r['tx_date'], r['id']))
        pnl_map, _qty, _avg = _walk_positions_by_account(grp_sorted, seeds.get(item_id))
        result.update(pnl_map)
    return result


@app.route('/api/recalc-realized-pnl', methods=['POST'])
def api_recalc_realized_pnl():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT id FROM stocks")
    stock_ids = [r['id'] for r in cur.fetchall()]
    cur.execute("SELECT id FROM etf")
    etf_ids = [r['id'] for r in cur.fetchall()]
    cur.close()
    for sid in stock_ids:
        recalc_realized_pnl(db, sid)
    for eid in etf_ids:
        recalc_realized_pnl(db, eid, is_etf=True)
    db.commit()
    db.close()
    return jsonify({'ok': True})


def _qty_before(db, item_id, tx_date, tx_type, table, col, exclude_id=None):
    """해당 거래 시점(같은 날짜는 id 기준) 이전까지의 보유 수량을 계산한다. 매도 검증용."""
    cur = db.cursor()
    query = f"SELECT tx_type, quantity FROM {table} WHERE {col} = %s AND tx_date <= %s"
    params = [item_id, tx_date]
    if exclude_id is not None:
        query += " AND id != %s"
        params.append(exclude_id)
    cur.execute(query, params)
    rows = cur.fetchall()
    cur.close()
    qty = 0.0
    for r in rows:
        tq = float(r['quantity'] or 0)
        if r['tx_type'] in ('buy', '매수'):
            qty += tq
        elif r['tx_type'] in ('sell', '매도'):
            qty -= tq
    return qty


def _account_filter(arg):
    """account_id 쿼리값 → (SQL 조각, 파라미터, 필터 여부). 거래 테이블 별칭은 t.
    ''/없음 = 전체, '0' = 계좌 미지정, 숫자 = 해당 계좌."""
    if arg in (None, ''):
        return '', [], False
    if str(arg) in ('0', 'none'):
        return ' AND t.account_id IS NULL', [], True
    try:
        return ' AND t.account_id = %s', [int(arg)], True
    except (TypeError, ValueError):
        return ' AND FALSE', [], True


# ── API: 주식 ────────────────────────────────────────────────
@app.route('/api/stocks', methods=['GET', 'POST'])
def api_stocks():
    db = get_db()
    if request.method == 'GET':
        # ?account_id= : 해당 계좌의 거래만으로 수량·평단·손익을 계산하고, 그 계좌에 거래가 없는 종목은 뺀다.
        # (수기 강제값은 종목 전체 값이라 계좌별 보기에서는 적용하지 않는다)
        acct_cond, acct_params, by_acct = _account_filter(request.args.get('account_id'))
        cur = db.cursor()
        cur.execute("SELECT id, name, ticker, current_price, dividend, memo, category, COALESCE(ath,0) as ath, "
                    "realized_pnl_override, qty_override, avg_price_override, override_anchor_tx_id "
                    "FROM stocks ORDER BY name")
        stocks = [dict(r) for r in cur.fetchall()]
        item_accts = _item_accounts(db, 'stock_tx', 'stock_id')
        for s_ in stocks:
            accts = item_accts.get(s_['id'], set())
            # 여러 계좌에 나눠 가진 종목은 '전체 합계' 강제값을 새로 넣을 수 없게 화면에서 잠근다
            has_override = s_.get('qty_override') is not None or s_.get('avg_price_override') is not None
            s_['override_locked'] = len(accts) > 1 and (by_acct or not has_override)
            # 계좌별 보기: 그 계좌에만 있는 종목이면 강제값을 그대로 적용한다
            if by_acct and accts != {acct_params[0] if acct_params else None}:
                s_['realized_pnl_override'] = s_['qty_override'] = s_['avg_price_override'] = None
                s_['override_anchor_tx_id'] = None
        # SQL 기반 qty (대시보드·테크트리와 동일 기준, 음수 0 처리)
        cur.execute("""
            SELECT s.id,
                GREATEST(0, COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0)
                          - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0)) AS qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
            FROM stocks s LEFT JOIN stock_tx t ON t.stock_id = s.id""" + acct_cond + """
            GROUP BY s.id
        """, acct_params)
        # 화면의 '실현손익' 칸은 sell_qty > 0 일 때만 값을 보여주므로 ETF API 와 동일하게 함께 내려준다
        sql_qty = {r['id']: {'qty': float(r['qty'] or 0), 'buy_qty': float(r['buy_qty'] or 0),
                             'sell_qty': float(r['sell_qty'] or 0)} for r in cur.fetchall()}
        # avg_price / realized_pnl 은 calc_position(FIFO) 사용
        cur.execute("SELECT t.id, t.stock_id, t.account_id, t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, "
                    "COALESCE(t.realized_pnl,0) as realized_pnl FROM stock_tx t WHERE TRUE" + acct_cond +
                    " ORDER BY t.stock_id, t.tx_date, t.id", acct_params)
        all_tx = cur.fetchall()
        cur.close()

        from collections import defaultdict
        tx_by_stock = defaultdict(list)
        for tx in all_tx:
            tx_by_stock[tx['stock_id']].append(tx)

        result = []
        try:
            for s in stocks:
                info     = sql_qty.get(s['id'], {'qty': 0.0, 'buy_qty': 0.0, 'sell_qty': 0.0})
                if by_acct and not tx_by_stock.get(s['id']):
                    continue   # 계좌별 보기: 그 계좌에 거래가 없는 종목은 뺀다
                qty_calc = info['qty']
                _, avg_calc, _ = calc_position(tx_by_stock[s['id']])   # 강제값 없는 '원래' 평단가
                avg_calc = avg_calc if (avg_calc is not None and avg_calc == avg_calc) else 0.0  # NaN guard
                # 강제 지정값이 있으면 기준점에서 포지션을 그 값으로 덮어쓰고 이후 거래를 적용.
                # 매수 → 평단가 가중평균 갱신, 매도 → 강제 평단가 대비 실현손익
                qty, avg, realized, qty_forced, avg_forced = _position_with_overrides(
                    s, qty_calc, tx_by_stock[s['id']])
                if by_acct and qty <= 0:
                    continue   # 계좌별 보기: 지금 보유 중인 종목만 (수기 수정한 수량까지 반영해 판단)
                eval_amt = round(qty * _sf(s['current_price']))
                cost_amt = round(qty * avg)
                s['quantity']       = qty
                s['avg_price']      = avg if (qty > 0 or avg_forced) else None
                # 자동 계산값도 함께 내려보내 화면에서 "원래 값"을 안내할 수 있게 한다
                s['auto_quantity']  = qty_calc
                s['auto_avg_price'] = avg_calc if qty_calc > 0 else None
                s['qty_override']       = qty if qty_forced else None
                s['avg_price_override'] = avg if avg_forced else None
                s['buy_qty']        = info['buy_qty']
                s['sell_qty']       = info['sell_qty']
                s['eval_amount']    = eval_amt
                s['unrealized_pnl'] = eval_amt - cost_amt
                s['return_rate']    = round((eval_amt - cost_amt) / cost_amt * 100, 2) if cost_amt else 0
                override = s.pop('realized_pnl_override', None)
                s['realized_pnl']       = round(override) if override is not None else round(realized)
                s['realized_pnl_fixed']  = override is not None
                result.append(s)
        except Exception as e:
            import traceback
            db.close()
            return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
        db.close()
        return jsonify(result)

    data = request.json or {}
    cur = db.cursor()
    # 신규 등록 시에도 보유수량/평단가를 바로 강제 지정할 수 있게 한다 (거래내역 없이 잔고만 반영하는 경우)
    cur.execute(
    "INSERT INTO stocks (name, ticker, current_price, dividend, memo, category, qty_override, avg_price_override)"
    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
    (data.get('name'), data.get('ticker'),
    data.get('current_price', 0), data.get('dividend', 0), data.get('memo'), data.get('category'),
    _override_val(data.get('qty_override')), _override_val(data.get('avg_price_override')))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/stocks/<int:rid>', methods=['PUT', 'DELETE'])
def api_stocks_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json or {}
        cur = db.cursor()
        if not str(data.get('ticker') or '').strip() and _has_dc_tx(cur, 'stock_tx', 'stock_id', rid):
            cur.close(); db.close()
            return jsonify({'error': 'DC 계좌에 거래가 있는 종목은 종목코드를 비울 수 없습니다.'}), 400
        ov_clause, ov_params = _override_set_clause(data, 'stock_tx', 'stock_id', rid)
        cur.execute(
        "UPDATE stocks SET name=%s, ticker=%s, current_price=%s, dividend=COALESCE(%s, dividend), memo=%s, category=%s"
        + ov_clause + " WHERE id=%s",
        [data.get('name'), data.get('ticker'),
        data.get('current_price', 0), data.get('dividend'), data.get('memo'), data.get('category')]
        + ov_params + [rid]
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    # 이 종목의 매수·매도로 기록된 계좌 예수금 원장 줄도 함께 지운다 (예수금은 거래 이전 상태로 돌아간다)
    cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('stock_tx','stock_tx_fx') AND ref_id IN (SELECT id FROM stock_tx WHERE stock_id = %s)", (rid,))
    cur.execute("DELETE FROM stock_tx WHERE stock_id = %s", (rid,))
    cur.close()
    cur = db.cursor()
    cur.execute("DELETE FROM stocks WHERE id = %s", (rid,))
    cur.close()
    _ensure_and_sync_deposit_row(db)
    db.close()
    return jsonify({'ok': True})


# ── API: 주식 구분 카테고리 ──────────────────────────────────
@app.route('/api/stock-categories', methods=['GET', 'POST'])
def api_stock_categories():
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        cur.execute("SELECT id, name FROM stock_categories ORDER BY sort_order, id")
        rows = rows_to_list(cur.fetchall())
        cur.close(); db.close()
        return jsonify(rows)
    data = request.json
    cur.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM stock_categories")
    order = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO stock_categories (name, sort_order) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
        (data.get('name'), order)
    )
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True}), 201

@app.route('/api/stock-categories/<int:cid>', methods=['DELETE'])
def api_stock_category_delete(cid):
    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM stock_categories WHERE id=%s", (cid,))
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True})



# ── 투자 계좌 ─────────────────────────────────────────────────
def _truthy(v):
    """폼에서 오는 '1'/'true'/1/True 등을 bool 로 변환한다."""
    return str(v).strip().lower() in ('1', 'true', 't', 'y', 'yes')


def _parse_tx_account(cur, data, require_account=True):
    """거래 요청 바디에서 (account_id, is_opening, 오류메시지)를 뽑아 검증한다.
    - account_id: 거래는 반드시 계좌를 지정해야 한다(예수금이 계좌별로 움직이므로). 존재하는 계좌여야 한다.
    - is_opening(기초 보유)은 매수 거래에만 허용한다."""
    raw = data.get('account_id')
    account_id = None
    if require_account and raw in (None, ''):
        return None, False, '계좌를 선택해 주세요. (계좌가 없다면 [계좌 관리]에서 먼저 등록하세요)'
    if raw not in (None, ''):
        try:
            account_id = int(raw)
        except (TypeError, ValueError):
            return None, False, '계좌 값이 올바르지 않습니다.'
        cur.execute("SELECT 1 FROM invest_accounts WHERE id=%s", (account_id,))
        if not cur.fetchone():
            return None, False, '존재하지 않는 계좌입니다.'
    is_opening = _truthy(data.get('is_opening'))
    if is_opening and data.get('tx_type') not in ('buy', '매수'):
        return None, False, '기초 보유는 매수 거래로만 입력할 수 있습니다.'
    return account_id, is_opening, None


_DC_TICKER_MSG = 'DC 계좌에는 종목코드가 있는 종목만 입력할 수 있습니다. 종목에 종목코드를 먼저 입력해 주세요.'


def _dc_ticker_error(cur, account_id, ticker):
    """DC 계좌 거래인데 종목코드가 없으면 오류 문구, 아니면 None."""
    if account_id is None or str(ticker or '').strip():
        return None
    cur.execute("SELECT 1 FROM invest_accounts WHERE id=%s AND acct_type='DC'", (account_id,))
    return _DC_TICKER_MSG if cur.fetchone() else None


def _has_dc_tx(cur, tx_table, col, item_id):
    """이 종목에 DC 계좌 거래가 있는가 (tx_table·col 은 코드 안의 고정값만 넘긴다)."""
    cur.execute(f"SELECT 1 FROM {tx_table} t JOIN invest_accounts a ON a.id = t.account_id "
                f"WHERE t.{col}=%s AND a.acct_type='DC' LIMIT 1", (item_id,))
    return bool(cur.fetchone())


def _resolve_settle(ticker, data, is_opening):
    """거래의 결제 통화를 정한다. 반환: (통화 또는 None, 오류메시지)
    - 기초 보유는 예수금을 건드리지 않으므로 None.
    - 비워 두면 국내 종목=KRW, 해외 종목=USD(달러 예수금에서 차감). 해외 종목을 KRW로 결제하면 거래 환율로 환산해 차감.
    - 국내 종목을 USD로 결제할 수는 없다."""
    if is_opening:
        return None, None
    foreign = is_foreign_ticker(ticker)
    raw = str(data.get('settle_currency') or '').strip().upper() or ('USD' if foreign else 'KRW')
    if raw not in ('KRW', 'USD'):
        return None, '결제 통화는 원화(KRW) 또는 달러(USD)여야 합니다.'
    if raw == 'USD' and not foreign:
        return None, '국내 종목은 원화로만 결제할 수 있습니다.'
    return raw, None


def _trade_cash_amount(ticker, tx_type, price, quantity, fee, exchange_rate, settle):
    """매수/매도가 결제 통화 예수금에 주는 영향(부호 포함).
    매수 = -(가격×수량+수수료), 매도 = +(가격×수량-수수료). 가격·수수료는 종목 통화 기준이라,
    해외 종목을 원화(KRW)로 결제하면 거래 환율을 곱해 원화로 바꾼다."""
    gross = float(price or 0) * float(quantity or 0)
    fee = float(fee or 0)
    amt = -(gross + fee) if tx_type in ('buy', '매수') else (gross - fee)
    if settle == 'KRW' and is_foreign_ticker(ticker):
        amt *= float(exchange_rate or 1.0)
    return round(amt) if settle == 'KRW' else round(amt, 4)


def _auto_fx_for_buy(cur, ref_type, ref_id, account_id, need_usd, ex, tx_date, label):
    """해외 종목을 달러로 결제하는 매수인데 그 계좌의 달러 예수금이 모자라고 원화 예수금이 있으면,
    모자란 만큼을 원화에서 달러로 자동 환전해 둔다(환율은 거래 환율). 원화가 모자라 일부만 환전할 수 있으면 가능한 만큼만 한다.
    환전 줄은 ref_type + '_fx' 로 기록해 이 거래를 수정·삭제하면 함께 지워진다. 반환: (환전한 달러, 쓴 원화) 또는 None.
    환차손익은 사용자가 잔액설정으로 직접 보정한다는 전제라, 환율은 거래 환율 그대로 쓴다."""
    if not ex or float(ex) <= 1.0:
        return None
    cur.execute("SELECT currency, COALESCE(SUM(amount),0) AS bal FROM account_cash_tx WHERE account_id=%s GROUP BY currency",
                (account_id,))
    bal = {r['currency']: float(r['bal']) for r in cur.fetchall()}
    usd_bal, krw_bal = bal.get('USD', 0.0), bal.get('KRW', 0.0)
    short = round(need_usd - usd_bal, 4)                   # 이 매수를 하려면 더 필요한 달러
    if short <= 0 or krw_bal <= 0:
        return None
    max_usd = _math.floor(krw_bal / float(ex) * 10000) / 10000     # 원화 예수금으로 살 수 있는 최대 달러(내림)
    conv_usd = round(min(short, max_usd), 4)
    if conv_usd <= 0:
        return None
    conv_krw = min(int(round(conv_usd * float(ex))), int(krw_bal))
    memo = f"{label} 자동 환전 (1달러={float(ex):,.2f}원)"
    for code, amt in (('KRW', -conv_krw), ('USD', conv_usd)):
        cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, ref_type, ref_id, memo)
                       VALUES (%s,%s,%s,'exchange',%s,%s,%s,%s)""",
                    (account_id, tx_date, code, amt, ref_type + '_fx', ref_id, memo))
    return conv_usd, conv_krw


def _record_trade_cash(cur, ref_type, ref_id, account_id, is_opening, tx_type, ticker, price, quantity, fee, ex,
                       settle, tx_date, label):
    """이 거래에 연결된 예수금 원장 줄을 지우고(수정 시 이전 기록 교체) 새로 기록한다.
    기초 보유와 매수·매도가 아닌 거래는 기록하지 않는다. 반환: 기록한 통화(없으면 None).
    해외 종목 매수를 달러로 결제하는데 달러 예수금이 모자라면 원화 예수금에서 자동 환전한다(_auto_fx_for_buy)."""
    cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN (%s, %s) AND ref_id=%s", (ref_type, ref_type + '_fx', ref_id))
    if is_opening or settle is None or tx_type not in ('buy', '매수', 'sell', '매도'):
        return None
    kind = 'buy' if tx_type in ('buy', '매수') else 'sell'
    amt = _trade_cash_amount(ticker, tx_type, price, quantity, fee, ex, settle)
    if kind == 'buy' and settle == 'USD' and amt < 0:
        _auto_fx_for_buy(cur, ref_type, ref_id, account_id, round(-amt, 4), ex, tx_date, label)
    cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, ref_type, ref_id, memo)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (account_id, tx_date, settle, kind, amt, ref_type, ref_id, label))
    return settle


def _trade_fx_notice(db, ref_type, ref_id):
    """이 거래에서 자동 환전이 일어났다면 화면에 보여줄 안내 문구, 없으면 None."""
    cur = db.cursor()
    cur.execute("SELECT currency, amount FROM account_cash_tx WHERE ref_type=%s AND ref_id=%s",
                (ref_type + '_fx', ref_id))
    rows = {r['currency']: float(r['amount']) for r in cur.fetchall()}
    cur.close()
    if 'USD' not in rows or 'KRW' not in rows:
        return None
    return f"달러 예수금이 부족해 원화 {abs(rows['KRW']):,.0f}원을 ${rows['USD']:,.4f}로 자동 환전해 매수했습니다."


def _trade_cash_warning(db, account_id, currency, tx_type):
    """매수 후 그 계좌의 결제 통화 예수금이 마이너스면 경고 문구를 돌려준다. (입력은 막지 않는다)"""
    if currency is None or tx_type not in ('buy', '매수'):
        return None
    bal = get_account_cash_map(db).get(account_id, {'krw': 0.0, 'usd': 0.0})
    left = bal['usd'] if currency == 'USD' else bal['krw']
    if left >= 0:
        return None
    cur = db.cursor()
    cur.execute("SELECT name FROM invest_accounts WHERE id=%s", (account_id,))
    r = cur.fetchone()
    cur.close()
    unit = f"${left:,.2f}" if currency == 'USD' else f"{left:,.0f}원"
    return (f"'{r['name'] if r else '계좌'}' {('달러' if currency == 'USD' else '원화')} 예수금이 부족합니다 (현재 {unit}). "
            f"[잔액설정]으로 현재 예수금을 맞추거나 [이체]로 입금해 주세요.")


@app.route('/api/invest-accounts', methods=['GET', 'POST'])
def api_invest_accounts():
    """투자 계좌 목록/추가. GET ?active=1 이면 사용 중인 계좌만 반환한다."""
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        where = "WHERE a.is_active" if request.args.get('active') == '1' else ""
        cur.execute(f"""
            SELECT a.id, a.name, a.broker, a.acct_type, a.sort_order, a.is_active, a.memo,
                   (SELECT COUNT(*) FROM stock_tx t WHERE t.account_id = a.id)
                 + (SELECT COUNT(*) FROM etf_tx t WHERE t.account_id = a.id)
                 + (SELECT COUNT(*) FROM account_cash_tx c WHERE c.account_id = a.id) AS tx_count
            FROM invest_accounts a {where}
            ORDER BY a.sort_order, a.id
        """)
        rows = [dict(r) for r in cur.fetchall()]
        cash_map = get_account_cash_map(db)
        for r in rows:
            r['is_active'] = 1 if r['is_active'] else 0   # 화면 select 값('1'/'0')과 맞춤
            bal = cash_map.get(r['id'], {'krw': 0.0, 'usd': 0.0})
            r['cash_krw'], r['cash_usd'] = round(bal['krw']), round(bal['usd'], 4)
        cur.close(); db.close()
        return jsonify(rows)

    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        cur.close(); db.close()
        return jsonify({'error': '계좌 이름을 입력해 주세요.'}), 400
    cur.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM invest_accounts")
    order = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO invest_accounts (name, broker, acct_type, sort_order, memo) VALUES (%s,%s,%s,%s,%s) RETURNING id",
        (name, data.get('broker'), data.get('acct_type') or '일반', order, data.get('memo')))
    new_id = cur.fetchone()[0]
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True, 'id': new_id}), 201


@app.route('/api/invest-accounts/reorder', methods=['POST'])
def api_invest_accounts_reorder():
    """계좌 순서 저장. {ids: [계좌 id, ...]} 의 앞에서부터 1, 2, 3… 으로 sort_order 를 매긴다.
    목록에 없는 계좌(중복·없는 id 는 400)는 지금 순서를 유지한 채 뒤에 붙인다.
    계좌 칩·계좌별 손익 표·이체 선택지·연도 기록 입력 창이 모두 이 순서(sort_order, id)를 따른다."""
    body = request.get_json(silent=True) or {}
    ids = body.get('ids')
    if not isinstance(ids, list):
        return jsonify({'error': 'ids 목록이 필요합니다.'}), 400
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify({'error': '계좌 id 가 올바르지 않습니다.'}), 400
    if len(set(ids)) != len(ids):
        return jsonify({'error': '같은 계좌가 두 번 들어 있습니다.'}), 400
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT id FROM invest_accounts ORDER BY sort_order, id")
    current = [r['id'] for r in cur.fetchall()]
    if any(i not in current for i in ids):
        cur.close(); db.close()
        return jsonify({'error': '존재하지 않는 계좌가 포함되어 있습니다.'}), 400
    final = ids + [i for i in current if i not in ids]
    try:
        for pos, aid in enumerate(final, start=1):
            cur.execute("UPDATE invest_accounts SET sort_order=%s WHERE id=%s", (pos, aid))
        db.commit()
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'order': final})


@app.route('/api/invest-accounts/<int:aid>', methods=['PUT', 'DELETE'])
def api_invest_accounts_detail(aid):
    db = get_db()
    cur = db.cursor()
    if request.method == 'PUT':
        data = request.json or {}
        name = (data.get('name') or '').strip()
        if not name:
            cur.close(); db.close()
            return jsonify({'error': '계좌 이름을 입력해 주세요.'}), 400
        if data.get('acct_type') == 'DC':
            cur.execute("""SELECT 1 FROM stock_tx t JOIN stocks m ON m.id = t.stock_id
                            WHERE t.account_id=%s AND TRIM(COALESCE(m.ticker,''))=''
                           UNION ALL
                           SELECT 1 FROM etf_tx t JOIN etf m ON m.id = t.etf_id
                            WHERE t.account_id=%s AND TRIM(COALESCE(m.ticker,''))=''
                           LIMIT 1""", (aid, aid))
            if cur.fetchone():
                cur.close(); db.close()
                return jsonify({'error': '종목코드가 없는 종목의 거래가 있어 DC로 바꿀 수 없습니다. 종목코드를 먼저 입력해 주세요.'}), 400
        cur.execute(
            "UPDATE invest_accounts SET name=%s, broker=%s, acct_type=%s, is_active=%s, memo=%s WHERE id=%s",
            (name, data.get('broker'), data.get('acct_type') or '일반',
             _truthy(data.get('is_active', '1')), data.get('memo'), aid))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True})

    # DELETE: 거래가 연결된 계좌는 지우지 않고 '사용 중지'로만 바꾼다 (거래의 계좌 정보 보존)
    cur.execute("""SELECT (SELECT COUNT(*) FROM stock_tx WHERE account_id=%s)
                        + (SELECT COUNT(*) FROM etf_tx WHERE account_id=%s)
                        + (SELECT COUNT(*) FROM account_cash_tx WHERE account_id=%s)""", (aid, aid, aid))
    used = cur.fetchone()[0]
    if used:
        cur.execute("UPDATE invest_accounts SET is_active=FALSE WHERE id=%s", (aid,))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True, 'deactivated': True,
                        'message': f'거래·예수금 내역 {used}건이 연결된 계좌라 삭제하지 않고 사용 중지로 바꿨습니다.'})
    cur.execute("DELETE FROM invest_accounts WHERE id=%s", (aid,))
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True})


def _compute_account_positions(db, ex_rate):
    """계좌별 보유 평가금액/매입금액/보유 종목 수 {account_id(None=미지정): {'eval','cost','holdings'}}.
    종목 × 계좌 단위 이동평균 포지션이며 해외 종목은 현재 환율로 원화 환산한다.
    수기 강제값(qty/avg override)은 종목 전체 값이라 '계좌 미지정' 거래 묶음에만 적용한다.
    계좌별 손익 요약과 상단 총손익 카드가 같은 값을 쓰도록 한 곳에서 계산한다."""
    out = {}
    cur = db.cursor()
    for master, tx_table, col in (('stocks', 'stock_tx', 'stock_id'), ('etf', 'etf_tx', 'etf_id')):
        cur.execute(f"SELECT id, name, ticker, current_price, qty_override, avg_price_override, override_anchor_tx_id FROM {master}")
        masters = {r['id']: dict(r) for r in cur.fetchall()}
        cur.execute(f"SELECT id, {col} AS item_id, account_id, tx_type, price, quantity FROM {tx_table} "
                    f"ORDER BY {col}, tx_date, id")
        groups = {}
        for tx in cur.fetchall():
            groups.setdefault((tx['item_id'], tx['account_id']), []).append(tx)
        item_accts = {}
        for item_id, acct_id in groups:
            item_accts.setdefault(item_id, set()).add(acct_id)
        targets = {i: _seed_account(item_accts.get(i, ())) for i in masters}
        for item_id, m in masters.items():
            seed = _override_seed(m)
            if seed is not None and (item_id, targets[item_id]) not in groups:
                groups[(item_id, targets[item_id])] = []   # 거래 없이 강제값만 있는 종목
        for (item_id, acct_id), txs in groups.items():
            m = masters.get(item_id)
            if m is None:
                continue
            _pnl, qty, avg = _walk_positions(txs, _override_seed(m) if acct_id == targets.get(item_id) else None)
            if qty <= 0:
                continue
            mul = ex_rate if is_foreign_ticker(m['ticker']) else 1.0
            pos = out.setdefault(acct_id, {'eval': 0.0, 'cost': 0.0, 'holdings': 0, 'items': []})
            item_eval = round(qty * _sf(m['current_price'])) * mul
            item_cost = round(qty * avg) * mul
            pos['eval'] += item_eval
            pos['cost'] += item_cost
            pos['holdings'] += 1
            # 종목별 세부내역 (연금 화면의 '계좌 연동' 행 아래에 보여준다). 평가·매입은 원화 환산, 단가는 종목 통화 그대로
            pos['items'].append({
                'kind': 'stock' if master == 'stocks' else 'etf', 'name': m['name'], 'ticker': m['ticker'],
                'quantity': qty, 'avg_price': avg, 'current_price': _sf(m['current_price']),
                'eval_amount': item_eval, 'cost_amount': item_cost,
                'return_rate': round((item_eval - item_cost) / item_cost * 100, 2) if item_cost else 0,
                'foreign': bool(mul != 1.0),
            })
    cur.close()
    return out


def _has_invest_reset(db):
    """투자 데이터 초기화(/api/invest-reset)를 실행한 적이 있는가. 실행했다면 박제된 이전 실현손익을 합산해야 한다."""
    cur = db.cursor()
    cur.execute("SELECT 1 FROM app_settings WHERE key='invest_reset_at'")
    r = cur.fetchone()
    cur.close()
    return bool(r)


def _load_archive_rows(db):
    """박제(realized_pnl_archive)된 주식·ETF 실현손익. 초기화 후에만 의미가 있다.
    초기화 전에는 같은 거래가 아직 live 거래에서 계산되므로 합산하면 이중 계상이 된다.
    공모주·코인은 초기화 후에도 live 데이터가 그대로 남아 있어 박제분은 쓰지 않는다."""
    if not _has_invest_reset(db):
        return []
    cur = db.cursor()
    cur.execute("SELECT year, account_id, pnl FROM realized_pnl_archive WHERE source IN ('stock','etf')")
    rows = [dict(r) for r in cur.fetchall()]
    cur.close()
    return rows


def _crypto_sell_rows(db):
    """코인 매도 기록 [(날짜 문자열, 손익)]"""
    _ensure_crypto_sell_table(db)
    cur = db.cursor()
    cur.execute("SELECT sell_date::text AS d, pnl FROM crypto_sell")
    rows = [(r['d'], float(r['pnl'] or 0)) for r in cur.fetchall()]
    cur.close()
    return rows


def _realized_by_year(db, records):
    """연도별 실현손익 구성 {year: {'stock','etf','ipo','crypto','archive','total'}} (원화).
    stock/etf/ipo 는 실현손익 원장(_calc_realized_records), crypto 는 코인 매도 기록, archive 는 초기화 전에 박제한 주식·ETF 분."""
    by = {}
    def slot(y):
        return by.setdefault(y, {'stock': 0.0, 'etf': 0.0, 'ipo': 0.0, 'crypto': 0.0, 'archive': 0.0})
    for r in records:
        y = (r['date'] or '')[:4]
        if y.isdigit() and r['source'] in ('stock', 'etf', 'ipo'):
            slot(int(y))[r['source']] += r['pnl']
    for d, pnl in _crypto_sell_rows(db):
        if (d or '')[:4].isdigit():
            slot(int(d[:4]))['crypto'] += pnl
    for r in _load_archive_rows(db):
        slot(int(r['year']))['archive'] += float(r['pnl'] or 0)
    for v in by.values():
        v['total'] = sum(v[k] for k in ('stock', 'etf', 'ipo', 'crypto', 'archive'))
    return by


@app.route('/api/invest-accounts/summary')
def api_invest_accounts_summary():
    return jsonify(_account_summary_data(request.args.get('year')))


def _account_summary_data(year):
    """계좌별 평가금액 / 매입금액 / 평가손익 / 실현손익 요약.
    - 평가·매입: 종목 × 계좌 단위 이동평균 포지션 (해외 종목은 현재 환율로 원화 환산)
    - 실현손익: _calc_realized_records() 와 같은 기준(수수료 반영). ?year=YYYY 를 주면 그 해 매도분만.
    - 수기 강제값(qty/avg override)은 종목 전체 값이라 '계좌 미지정' 거래 묶음에만 적용한다.
    - 공모주 실현손익은 계좌에 속하지 않아 ipo_realized 로 따로 돌려준다.
    year: 'YYYY' 문자열/정수/None(전 기간). 결과는 dict (엔드포인트가 jsonify 한다)."""
    ex_rate = get_current_exchange_rate()
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT id, name, acct_type, is_active FROM invest_accounts ORDER BY sort_order, id")
    accts = {r['id']: {'id': r['id'], 'name': r['name'], 'acct_type': r['acct_type'],
                       'is_active': bool(r['is_active'])} for r in cur.fetchall()}
    accts[None] = {'id': None, 'name': '계좌 미지정', 'acct_type': '', 'is_active': True}
    cash_map = get_account_cash_map(db)
    for a in accts.values():
        bal = cash_map.get(a['id'], {'krw': 0.0, 'usd': 0.0}) if a['id'] is not None else {'krw': 0.0, 'usd': 0.0}
        a.update({'eval_amount': 0.0, 'cost_amount': 0.0, 'realized_pnl': 0.0, 'holdings': 0,
                  'cash_krw': round(bal['krw']), 'cash_usd': round(bal['usd'], 4)})

    for acct_id, pos in _compute_account_positions(db, ex_rate).items():
        a = accts.get(acct_id) or accts[None]
        a['eval_amount'] += pos['eval']
        a['cost_amount'] += pos['cost']
        a['holdings'] += pos['holdings']
    cur.close(); db.close()

    ipo_realized = 0.0
    for r in _calc_realized_records():
        if year and not (r['date'] or '').startswith(f"{int(year)}-"):
            continue
        if r['source'] == 'ipo':
            ipo_realized += r['pnl']
            continue
        a = accts.get(r.get('account_id')) or accts[None]
        a['realized_pnl'] += r['pnl']

    # 초기화 전에 박제한 주식·ETF 실현손익 (계좌가 지정된 박제분은 그 계좌에, 아니면 따로 합산)
    archive_realized = 0.0
    db2 = get_db()
    try:
        for r in _load_archive_rows(db2):
            if year and int(r['year']) != int(year):
                continue
            if r['account_id'] in accts and r['account_id'] is not None:
                accts[r['account_id']]['realized_pnl'] += float(r['pnl'] or 0)
            else:
                archive_realized += float(r['pnl'] or 0)
        crypto_realized = sum(p for d, p in _crypto_sell_rows(db2) if not year or (d or '').startswith(f"{int(year)}-"))
    finally:
        db2.close()

    rows, tot = [], {'eval_amount': 0, 'cost_amount': 0, 'unrealized_pnl': 0, 'realized_pnl': 0}
    for a in accts.values():
        a['eval_amount'] = round(a['eval_amount'])
        a['cost_amount'] = round(a['cost_amount'])
        a['realized_pnl'] = round(a['realized_pnl'])
        a['unrealized_pnl'] = a['eval_amount'] - a['cost_amount']
        a['total_pnl'] = a['unrealized_pnl'] + a['realized_pnl']
        a['return_rate'] = round(a['unrealized_pnl'] / a['cost_amount'] * 100, 2) if a['cost_amount'] else 0
        # 등록한 계좌는 (중지 계좌 포함) 모두 보여준다. 비어 있는 '계좌 미지정'만 뺀다
        if a['id'] is None and not (a['holdings'] or a['realized_pnl']):
            continue
        rows.append(a)
        for k in tot:
            tot[k] += a[k]
    tot['cash_krw'] = sum(a['cash_krw'] for a in rows)
    tot['cash_usd'] = round(sum(a['cash_usd'] for a in rows), 4)
    return {'accounts': rows, 'ipo_realized': round(ipo_realized), 'archive_realized': round(archive_realized),
            'crypto_realized': round(crypto_realized), 'totals': tot, 'year': int(year) if year else None}


# ── 연도별 기록 (대개편 Step 8) ─────────────────────────────────
_SNAP_NUM_FIELDS = ('eval_amount', 'cost_amount', 'unrealized_pnl', 'realized_pnl', 'cash_krw', 'cash_usd')


def _live_year_rows(year):
    """현재 데이터 기준으로 그 해의 '계좌별 기록 행'을 만든다 (연말 스냅샷·편집 창 미리 채우기 공용).
    각 계좌: 평가금액·매입금액·평가손익·실현손익(그 해)·예수금. account_id=None 행은 '계좌 미지정 보유분 +
    계좌에 속하지 않는 실현손익(공모주·코인·초기화 전 박제분)'을 담는다."""
    data = _account_summary_data(year)
    rows, none_row = [], None
    for a in data['accounts']:
        r = {'account_id': a['id'], 'account_name': a['name'], 'eval_amount': a['eval_amount'],
             'cost_amount': a['cost_amount'], 'unrealized_pnl': a['unrealized_pnl'], 'realized_pnl': a['realized_pnl'],
             'cash_krw': a['cash_krw'], 'cash_usd': a['cash_usd']}
        if a['id'] is None:
            none_row = r
        else:
            rows.append(r)
    other = data['ipo_realized'] + data['crypto_realized'] + data['archive_realized']
    if none_row is None and other:
        none_row = {'account_id': None, 'account_name': '', 'eval_amount': 0, 'cost_amount': 0, 'unrealized_pnl': 0,
                    'realized_pnl': 0, 'cash_krw': 0, 'cash_usd': 0}
    if none_row is not None:
        none_row['realized_pnl'] += other
        none_row['account_name'] = '계좌 외 (미지정·공모주·코인 등)'
        rows.append(none_row)
    return rows


def _save_year_snapshot(year, replace_manual=False):
    """live 값을 그 해의 연말 기록으로 저장한다(is_manual=FALSE). 직접 입력한 기록이 있으면 replace_manual=True 일 때만 덮어쓴다.
    반환: 저장한 행 수 (직접 입력 기록 때문에 건너뛰면 0)."""
    rows = _live_year_rows(year)
    db = get_db()
    cur = db.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM account_year_snapshots WHERE year=%s AND is_manual", (year,))
        if cur.fetchone()[0] and not replace_manual:
            return 0
        cur.execute("DELETE FROM account_year_snapshots WHERE year=%s", (year,))
        for r in rows:
            cur.execute("""INSERT INTO account_year_snapshots
                           (year, account_id, eval_amount, cost_amount, unrealized_pnl, realized_pnl, cash_krw, cash_usd, is_manual, memo)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,FALSE,%s)""",
                        (year, r['account_id'], r['eval_amount'], r['cost_amount'], r['unrealized_pnl'], r['realized_pnl'],
                         r['cash_krw'], r['cash_usd'], '연말 자동 저장'))
        db.commit()
        return len(rows)
    except Exception:
        db.rollback()
        raise
    finally:
        cur.close(); db.close()


def _year_flows(db):
    """연도별 외부 입출금 {year: {'krw','usd'}} — 입금(+)/출금(-)과 현금관리 통장 ↔ 투자 계좌 이체.
    계좌 사이 이체·환전·잔액 조정·기초 예수금은 돈이 밖에서 들어오거나 나간 것이 아니므로 제외한다."""
    flows = {}
    def add(y, cur_code, v):
        d = flows.setdefault(int(y), {'krw': 0.0, 'usd': 0.0})
        d['usd' if cur_code == 'USD' else 'krw'] += float(v)
    cur = db.cursor()
    cur.execute("""SELECT EXTRACT(YEAR FROM tx_date)::int AS y, currency, COALESCE(SUM(amount), 0) AS v
                   FROM account_cash_tx WHERE kind IN ('deposit','withdraw') GROUP BY 1, 2""")
    for r in cur.fetchall():
        add(r['y'], r['currency'], r['v'])
    cur.execute("""SELECT EXTRACT(YEAR FROM tx_date)::int AS y, currency, from_type, to_type, COALESCE(SUM(amount), 0) AS v
                   FROM account_transfers GROUP BY 1, 2, 3, 4""")
    for r in cur.fetchall():
        if r['from_type'] == 'bank' and r['to_type'] == 'invest':
            add(r['y'], r['currency'], r['v'])
        elif r['from_type'] == 'invest' and r['to_type'] == 'bank':
            add(r['y'], r['currency'], -float(r['v']))
    cur.close()
    return flows


@app.route('/api/year-records', methods=['GET'])
def api_year_records():
    """연도별 기록 목록. 각 해의 출처(source):
      - live     : 올해. 실시간 계산
      - snapshot : 연말 자동 저장 또는 직접 입력한 기록이 있는 해 (is_manual 로 구분)
      - computed : 기록은 없고 거래·코인·공모주 데이터에서 실현손익만 계산되는 해 (평가손익 없음)"""
    this_year = date.today().year
    db = get_db()
    try:
        records = _calc_realized_records()
        by_year = _realized_by_year(db, records)
        cur = db.cursor()
        cur.execute("""SELECT year, COUNT(*) AS n, BOOL_OR(is_manual) AS manual,
                              COALESCE(SUM(eval_amount),0) AS ev, COALESCE(SUM(cost_amount),0) AS cost,
                              COALESCE(SUM(unrealized_pnl),0) AS u, COALESCE(SUM(realized_pnl),0) AS r,
                              COALESCE(SUM(cash_krw),0) AS ck, COALESCE(SUM(cash_usd),0) AS cu
                       FROM account_year_snapshots GROUP BY year""")
        snaps = {r['year']: dict(r) for r in cur.fetchall()}
        cur.close()
        flows = _year_flows(db)
    finally:
        db.close()
    cur_data = _account_summary_data(this_year)
    years = sorted(set(by_year) | set(snaps) | set(flows) | {this_year})
    out = []
    for y in years:
        f = flows.get(y, {'krw': 0.0, 'usd': 0.0})
        row = {'year': y, 'flow_krw': round(f['krw']), 'flow_usd': round(f['usd'], 4), 'manual': False, 'rows': 0}
        if y == this_year:
            t = cur_data['totals']
            row.update(source='live', realized_pnl=round(by_year.get(y, {}).get('total', 0)), unrealized_pnl=t['unrealized_pnl'],
                       eval_amount=t['eval_amount'], cash_krw=t['cash_krw'], cash_usd=t['cash_usd'])
        elif y in snaps:
            sn = snaps[y]
            row.update(source='snapshot', manual=bool(sn['manual']), rows=sn['n'], realized_pnl=round(float(sn['r'])),
                       unrealized_pnl=round(float(sn['u'])), eval_amount=round(float(sn['ev'])),
                       cash_krw=round(float(sn['ck'])), cash_usd=round(float(sn['cu']), 4))
        else:
            row.update(source='computed', realized_pnl=round(by_year.get(y, {}).get('total', 0)), unrealized_pnl=None,
                       eval_amount=None, cash_krw=None, cash_usd=None)
        row['total_pnl'] = row['realized_pnl'] + (row['unrealized_pnl'] or 0)
        out.append(row)
    return jsonify({'current_year': this_year, 'years': out})


@app.route('/api/year-records/<int:year>', methods=['GET', 'PUT', 'DELETE'])
def api_year_record_detail(year):
    """GET: 그 해의 계좌별 행. 기록이 있으면 기록을, 없으면 현재 데이터로 계산한 값을 미리 채워 돌려준다(편집 창용).
    PUT {rows:[{account_id|null, eval_amount, cost_amount, unrealized_pnl, realized_pnl, cash_krw, cash_usd, memo}]}:
        과거 연도 기록을 통째로 교체(직접 입력). 비어 있는 행은 건너뛴다. 올해/미래 연도는 실시간 계산이라 입력할 수 없다.
    DELETE: 그 해의 기록을 지워 계산값으로 되돌린다."""
    this_year = date.today().year
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        cur.execute("""SELECT s.account_id, a.name AS account_name, s.eval_amount, s.cost_amount, s.unrealized_pnl,
                              s.realized_pnl, s.cash_krw, s.cash_usd::float AS cash_usd, s.is_manual, s.memo
                       FROM account_year_snapshots s LEFT JOIN invest_accounts a ON a.id = s.account_id
                       WHERE s.year=%s ORDER BY (s.account_id IS NULL), a.sort_order, s.account_id""", (year,))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close(); db.close()
        for r in rows:
            if r['account_id'] is None:
                r['account_name'] = '계좌 외 (미지정·공모주·코인 등)'
        if rows:
            return jsonify({'year': year, 'source': 'snapshot', 'editable': year < this_year, 'rows': rows})
        live_rows = _live_year_rows(year)
        if year < this_year:
            # 지난 해의 평가금액·평가손익·예수금은 '지금' 값으로 알 수 없다. 그 해 실현손익(거래·코인·공모주 계산분)만 미리 채우고 나머지는 비워 둔다.
            for r in live_rows:
                for f in ('eval_amount', 'cost_amount', 'unrealized_pnl', 'cash_krw', 'cash_usd'):
                    r[f] = 0
        return jsonify({'year': year, 'source': 'live' if year == this_year else 'computed',
                        'editable': year < this_year, 'rows': live_rows})

    if request.method == 'DELETE':
        if year >= this_year:
            cur.close(); db.close()
            return jsonify({'error': '올해 이후 연도는 실시간 계산이라 삭제할 기록이 없습니다.'}), 400
        cur.execute("DELETE FROM account_year_snapshots WHERE year=%s", (year,))
        db.commit(); cur.close(); db.close()
        return jsonify({'ok': True})

    # PUT
    if year >= this_year or year < 1990:
        cur.close(); db.close()
        return jsonify({'error': '올해 이후 연도는 실시간으로 계산되어 입력할 수 없습니다. (연도는 지난 해만 입력)'}), 400
    body = request.get_json(silent=True) or {}
    rows_in = body.get('rows')
    if not isinstance(rows_in, list):
        cur.close(); db.close()
        return jsonify({'error': 'rows 목록이 필요합니다.'}), 400
    cur.execute("SELECT id FROM invest_accounts")
    valid_accts = {r['id'] for r in cur.fetchall()}
    clean, seen = [], set()
    for r in rows_in:
        aid = r.get('account_id')
        aid = None if aid in (None, '', 'null') else int(aid)
        if aid is not None and aid not in valid_accts:
            cur.close(); db.close()
            return jsonify({'error': '존재하지 않는 계좌가 포함되어 있습니다.'}), 400
        if aid in seen:
            cur.close(); db.close()
            return jsonify({'error': '같은 계좌가 두 번 들어 있습니다.'}), 400
        seen.add(aid)
        vals, any_val = {}, False
        for f in _SNAP_NUM_FIELDS:
            raw = r.get(f)
            if raw in (None, ''):
                vals[f] = 0
                continue
            try:
                v = float(str(raw).replace(',', ''))
            except (TypeError, ValueError):
                cur.close(); db.close()
                return jsonify({'error': f'숫자가 아닌 값이 있습니다. ({f})'}), 400
            vals[f] = round(v, 4) if f == 'cash_usd' else round(v)
            any_val = True
        if any_val or (r.get('memo') or '').strip():
            clean.append((aid, vals, (r.get('memo') or '').strip() or None))
    try:
        cur.execute("DELETE FROM account_year_snapshots WHERE year=%s", (year,))
        for aid, v, memo in clean:
            cur.execute("""INSERT INTO account_year_snapshots
                           (year, account_id, eval_amount, cost_amount, unrealized_pnl, realized_pnl, cash_krw, cash_usd, is_manual, memo)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,TRUE,%s)""",
                        (year, aid, v['eval_amount'], v['cost_amount'], v['unrealized_pnl'], v['realized_pnl'],
                         v['cash_krw'], v['cash_usd'], memo))
        db.commit()
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'rows': len(clean)})


@app.route('/api/year-records/<int:year>/snapshot-now', methods=['POST'])
def api_year_record_snapshot_now(year):
    """올해 현재 값을 연말 기록처럼 지금 저장한다 (연말 자동 저장이 놓쳤을 때 대비 / 미리 확인용).
    직접 입력한 기록이 있으면 {"force": true} 없이는 거부한다. 올해만 가능하다(지난 해는 지금 값으로 만들 수 없다)."""
    if year != date.today().year:
        return jsonify({'error': '올해만 지금 값으로 저장할 수 있습니다.'}), 400
    force = bool((request.get_json(silent=True) or {}).get('force'))
    n = _save_year_snapshot(year, replace_manual=force)
    if n == 0:
        return jsonify({'error': '직접 입력한 기록이 있어 저장하지 않았습니다. 덮어쓰려면 force 를 보내세요.'}), 409
    return jsonify({'ok': True, 'rows': n})


# ── 투자 계좌 예수금 (대개편 Step 4) ───────────────────────────
_CASH_KIND_SIGN = {'init': 1, 'deposit': 1, 'dividend': 1, 'withdraw': -1, 'fee': -1}
_CASH_KIND_LABEL = {'init': '기초 예수금', 'deposit': '입금', 'withdraw': '출금', 'dividend': '배당금', 'fee': '수수료',
                    'exchange': '환전', 'transfer_in': '이체 입금', 'transfer_out': '이체 출금',
                    'buy': '매수', 'sell': '매도', 'adjust': '잔액 조정'}


def get_account_cash_map(db):
    """계좌별 예수금 잔액 {account_id: {'krw': 원, 'usd': 달러}} — 원장(account_cash_tx) 합계."""
    cur = db.cursor()
    cur.execute("SELECT account_id, currency, COALESCE(SUM(amount), 0) AS bal FROM account_cash_tx GROUP BY account_id, currency")
    out = {}
    for r in cur.fetchall():
        d = out.setdefault(r['account_id'], {'krw': 0.0, 'usd': 0.0})
        d['usd' if r['currency'] == 'USD' else 'krw'] += float(r['bal'])
    cur.close()
    return out


def _ensure_and_sync_deposit_row(db):
    """현금관리의 '예수금' 잠금 행이 없으면 만들고, 모든 계좌 예수금 합계로 금액을 맞춘다.
    원장에 쓰는 코드는 같은 트랜잭션에서 호출한 뒤 commit 한다.
    amount(원화 환산) = 원화 합계 + 달러 합계 × 현재 환율 (환율 갱신 시 _refresh_usd_cash_amounts 가 같은 식으로 다시 계산)"""
    cur = db.cursor()
    cur.execute("SELECT id FROM cash_deposits WHERE is_system ORDER BY id LIMIT 1")
    row = cur.fetchone()
    if not row:
        cur.execute("""INSERT INTO cash_deposits (name, amount, memo, updated_date, krw_amount, usd_amount, is_system)
                       VALUES ('예수금', 0, '투자 계좌 예수금 합계 (자동 연동, 수정 불가)', %s, 0, 0, TRUE) RETURNING id""",
                    (date.today().isoformat(),))
        row = cur.fetchone()
    cur.execute("SELECT currency, COALESCE(SUM(amount), 0) AS bal FROM account_cash_tx GROUP BY currency")
    krw = usd = 0.0
    for r in cur.fetchall():
        if r['currency'] == 'USD':
            usd += float(r['bal'])
        else:
            krw += float(r['bal'])
    amount = int(round(krw + (usd * get_current_exchange_rate() if usd else 0)))
    cur.execute("UPDATE cash_deposits SET krw_amount=%s, usd_amount=%s, amount=%s, updated_date=%s WHERE id=%s",
                (krw, usd, amount, date.today().isoformat(), row['id']))
    cur.close()
    db.commit()


def _parse_cash_date(v):
    """YYYY-MM-DD 문자열을 검증해 돌려준다. 비어 있으면 오늘."""
    if not v:
        return date.today().isoformat()
    return date.fromisoformat(str(v)[:10]).isoformat()


def _parse_cash_amount(v):
    """양수 금액만 허용. 잘못된 값이면 None."""
    try:
        x = float(str(v).replace(',', ''))
    except (TypeError, ValueError):
        return None
    return x if x > 0 and x == x and x != float('inf') else None


@app.route('/api/invest-accounts/<int:aid>/cash', methods=['GET', 'POST'])
def api_invest_account_cash(aid):
    """GET: 계좌 예수금 잔액 + 원장 내역(최근 500건). POST: 입금/출금/배당/수수료/기초 예수금 수동 기록.
    POST {kind: init|deposit|withdraw|dividend|fee, currency: KRW|USD, amount(양수), tx_date, memo}"""
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT id, name FROM invest_accounts WHERE id=%s", (aid,))
    acct = cur.fetchone()
    if not acct:
        cur.close(); db.close()
        return jsonify({'error': '존재하지 않는 계좌입니다.'}), 404

    if request.method == 'GET':
        cur.execute("""SELECT id, tx_date::text AS tx_date, kind, currency, amount::float AS amount,
                              ref_type, ref_id, memo
                       FROM account_cash_tx WHERE account_id=%s ORDER BY tx_date DESC, id DESC LIMIT 500""", (aid,))
        entries = [dict(r) for r in cur.fetchall()]
        for e in entries:
            e['kind_label'] = _CASH_KIND_LABEL.get(e['kind'], e['kind'])
            e['deletable'] = e['ref_type'] in (None, 'exchange', 'transfer')   # 매수/매도는 원천 거래에서 지운다 (이체는 이체 삭제로 양쪽 되돌림)
        bal = get_account_cash_map(db).get(aid, {'krw': 0.0, 'usd': 0.0})
        cur.close(); db.close()
        return jsonify({'account': acct['name'], 'cash_krw': round(bal['krw']), 'cash_usd': round(bal['usd'], 4),
                        'entries': entries})

    data = request.json or {}
    kind = data.get('kind')
    currency = (data.get('currency') or 'KRW').upper()
    amount = _parse_cash_amount(data.get('amount'))
    if kind not in _CASH_KIND_SIGN:
        cur.close(); db.close()
        return jsonify({'error': '구분(kind)이 올바르지 않습니다.'}), 400
    if currency not in ('KRW', 'USD'):
        cur.close(); db.close()
        return jsonify({'error': '통화는 KRW 또는 USD 여야 합니다.'}), 400
    if amount is None:
        cur.close(); db.close()
        return jsonify({'error': '금액은 0보다 큰 숫자여야 합니다.'}), 400
    try:
        tx_date = _parse_cash_date(data.get('tx_date'))
    except ValueError:
        cur.close(); db.close()
        return jsonify({'error': '날짜 형식이 올바르지 않습니다. (YYYY-MM-DD)'}), 400
    signed = _CASH_KIND_SIGN[kind] * (round(amount) if currency == 'KRW' else round(amount, 4))
    try:
        cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, memo)
                       VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (aid, tx_date, currency, kind, signed, data.get('memo')))
        new_id = cur.fetchone()[0]
        _ensure_and_sync_deposit_row(db)       # 같은 트랜잭션 안에서 예수금 행도 갱신 후 commit
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'id': new_id}), 201


@app.route('/api/invest-accounts/<int:aid>/cash-balance', methods=['PUT'])
def api_invest_account_cash_balance(aid):
    """예수금 잔액을 '현재 이 금액'으로 직접 맞춘다. (처음 입력하거나 증권사 잔액과 어긋났을 때)
    {krw?, usd?, tx_date?, memo?} — 보낸 통화만 처리하고, 목표 금액과 현재 원장 합계의 차이를
    '잔액 조정'(kind=adjust) 한 줄로 기록한다. 차이가 없으면 아무것도 기록하지 않는다."""
    data = request.json or {}
    targets = {}
    for key, cur_code in (('krw', 'KRW'), ('usd', 'USD')):
        raw = data.get(key)
        if raw in (None, ''):
            continue
        try:
            v = float(str(raw).replace(',', ''))
        except (TypeError, ValueError):
            return jsonify({'error': '금액이 올바르지 않습니다.'}), 400
        if v != v or v in (float('inf'), float('-inf')):
            return jsonify({'error': '금액이 올바르지 않습니다.'}), 400
        targets[cur_code] = round(v) if cur_code == 'KRW' else round(v, 4)
    if not targets:
        return jsonify({'error': '맞출 금액(krw 또는 usd)을 입력해 주세요.'}), 400
    try:
        tx_date = _parse_cash_date(data.get('tx_date'))
    except ValueError:
        return jsonify({'error': '날짜 형식이 올바르지 않습니다. (YYYY-MM-DD)'}), 400
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT 1 FROM invest_accounts WHERE id=%s", (aid,))
    if not cur.fetchone():
        cur.close(); db.close()
        return jsonify({'error': '존재하지 않는 계좌입니다.'}), 404
    bal = get_account_cash_map(db).get(aid, {'krw': 0.0, 'usd': 0.0})
    changed = {}
    try:
        for cur_code, target in targets.items():
            now = bal['krw'] if cur_code == 'KRW' else bal['usd']
            delta = round(target - now) if cur_code == 'KRW' else round(target - now, 4)
            if delta == 0:
                continue
            cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, memo)
                           VALUES (%s,%s,%s,'adjust',%s,%s)""",
                        (aid, tx_date, cur_code, delta, data.get('memo') or '잔액 직접 설정'))
            changed[cur_code.lower()] = delta
        _ensure_and_sync_deposit_row(db)
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'changed': changed})


@app.route('/api/invest-accounts/<int:aid>/exchange', methods=['POST'])
def api_invest_account_exchange(aid):
    """같은 계좌 안에서 원화 ↔ 달러 환전. 원장에 KRW 줄과 USD 줄 2개를 한 트랜잭션으로 기록한다.
    {from_currency: KRW|USD, amount(출발 통화 기준 금액), rate(1달러=원, 생략 시 현재 환율), tx_date, memo}"""
    data = request.json or {}
    frm = (data.get('from_currency') or 'KRW').upper()
    amount = _parse_cash_amount(data.get('amount'))
    rate = _parse_cash_amount(data.get('rate')) if data.get('rate') not in (None, '') else get_current_exchange_rate()
    if frm not in ('KRW', 'USD'):
        return jsonify({'error': 'from_currency 는 KRW 또는 USD 여야 합니다.'}), 400
    if amount is None or not rate:
        return jsonify({'error': '금액과 환율은 0보다 큰 숫자여야 합니다.'}), 400
    try:
        tx_date = _parse_cash_date(data.get('tx_date'))
    except ValueError:
        return jsonify({'error': '날짜 형식이 올바르지 않습니다. (YYYY-MM-DD)'}), 400
    if frm == 'KRW':
        krw, usd = -round(amount), round(amount / rate, 4)
    else:
        usd, krw = -round(amount, 4), round(amount * rate)
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT 1 FROM invest_accounts WHERE id=%s", (aid,))
    if not cur.fetchone():
        cur.close(); db.close()
        return jsonify({'error': '존재하지 않는 계좌입니다.'}), 404
    memo = data.get('memo') or f"환전 (1달러={rate:,.2f}원)"
    try:
        cur.execute("SELECT nextval('account_cash_ref_seq')")
        ref = cur.fetchone()[0]
        for cur_code, amt in (('KRW', krw), ('USD', usd)):
            cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, ref_type, ref_id, memo)
                           VALUES (%s,%s,%s,'exchange',%s,'exchange',%s,%s)""", (aid, tx_date, cur_code, amt, ref, memo))
        _ensure_and_sync_deposit_row(db)
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'krw': krw, 'usd': usd, 'rate': rate}), 201


@app.route('/api/account-cash/<int:tid>', methods=['DELETE'])
def api_account_cash_delete(tid):
    """예수금 원장 한 건 삭제. 수동 입력과 환전(양쪽 줄)만 지울 수 있다.
    매수/매도/이체로 생긴 줄은 원천 거래를 지워야 하므로 거부한다."""
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT ref_type, ref_id FROM account_cash_tx WHERE id=%s", (tid,))
    row = cur.fetchone()
    if not row:
        cur.close(); db.close()
        return jsonify({'error': '내역을 찾을 수 없습니다.'}), 404
    if row['ref_type'] == 'transfer':
        cur.close()
        res = _delete_transfer(db, row['ref_id'])      # 이체는 양쪽(통장/계좌)을 함께 되돌린다
        db.close()
        return res
    if row['ref_type'] not in (None, 'exchange'):
        cur.close(); db.close()
        return jsonify({'error': '거래로 생긴 내역은 원래 거래를 수정/삭제해야 합니다.'}), 400
    try:
        if row['ref_type'] == 'exchange':
            cur.execute("DELETE FROM account_cash_tx WHERE ref_type='exchange' AND ref_id=%s", (row['ref_id'],))
        else:
            cur.execute("DELETE FROM account_cash_tx WHERE id=%s", (tid,))
        _ensure_and_sync_deposit_row(db)
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True})


# ── 계좌 간 이체 (대개편 Step 6) ─────────────────────────────
def _bank_adjust(cur, bank_id, currency, delta, allow_negative=False):
    """현금관리 통장 한 줄의 원화/달러 잔액을 delta 만큼 늘리거나(+) 줄인다(-).
    amount(원화 환산) 는 원화 + 달러×현재환율 로 다시 계산한다. 예수금 잠금 행은 건드릴 수 없다.
    반환: 통장 이름. 통장이 없으면 None(이체 삭제 시 이미 지운 통장은 건너뛴다)."""
    cur.execute("SELECT name, krw_amount, usd_amount, is_system FROM cash_deposits WHERE id=%s FOR UPDATE", (bank_id,))
    row = cur.fetchone()
    if not row:
        return None
    if row['is_system']:
        raise ValueError('예수금 행은 이체 대상이 될 수 없습니다. 투자 계좌를 선택하세요.')
    krw, usd = float(row['krw_amount'] or 0), float(row['usd_amount'] or 0)
    if currency == 'USD':
        usd = round(usd + delta, 4)
    else:
        krw = round(krw + delta)
    if not allow_negative and ((currency == 'USD' and usd < 0) or (currency != 'USD' and krw < 0)):
        have = float(row['usd_amount'] or 0) if currency == 'USD' else float(row['krw_amount'] or 0)
        unit = f"${have:,.2f}" if currency == 'USD' else f"{have:,.0f}원"
        raise ValueError(f"'{row['name']}' 통장 잔액({unit})이 부족합니다.")
    amount = int(round(krw + (usd * get_current_exchange_rate() if usd else 0)))
    cur.execute("UPDATE cash_deposits SET krw_amount=%s, usd_amount=%s, amount=%s, updated_date=%s WHERE id=%s",
                (krw, usd, amount, date.today().isoformat(), bank_id))
    return row['name']


def _budget_deposit_release(cur, budget_id):
    """가계부 내역이 통장에서 차감했던 금액을 통장에 되돌린다 (차감 기록은 0으로)."""
    cur.execute("SELECT deposit_id, deposit_applied FROM budget WHERE id=%s", (budget_id,))
    r = cur.fetchone()
    if r and r['deposit_id'] and r['deposit_applied']:
        _bank_adjust(cur, r['deposit_id'], 'KRW', float(r['deposit_applied']), allow_negative=True)
    cur.execute("UPDATE budget SET deposit_applied=0 WHERE id=%s", (budget_id,))


def _budget_deposit_apply(cur, budget_id, deposit_id):
    """가계부 내역을 통장과 연결하고 내역 금액만큼 통장 잔액에서 뺀다.
    이미 차감한 금액이 있으면 먼저 되돌린다. 잔액이 모자라도 막지 않는다(실제로 나간 돈이므로 마이너스로 표시)."""
    _budget_deposit_release(cur, budget_id)
    cur.execute("SELECT amount FROM budget WHERE id=%s", (budget_id,))
    r = cur.fetchone()
    amt = int(r['amount'] or 0) if r else 0
    if amt:
        _bank_adjust(cur, deposit_id, 'KRW', -amt, allow_negative=True)
    cur.execute("UPDATE budget SET deposit_id=%s, deposit_applied=%s WHERE id=%s", (deposit_id, amt, budget_id))


def _budget_deposit_resync(cur, budget_id):
    """통장과 연결된 가계부 내역의 금액이 바뀌었으면 차이만큼만 통장 잔액을 다시 맞춘다."""
    cur.execute("SELECT amount, deposit_id, deposit_applied FROM budget WHERE id=%s", (budget_id,))
    r = cur.fetchone()
    if not r or not r['deposit_id']:
        return
    amt = int(r['amount'] or 0)
    delta = amt - int(r['deposit_applied'] or 0)
    if delta:
        _bank_adjust(cur, r['deposit_id'], 'KRW', -delta, allow_negative=True)
        cur.execute("UPDATE budget SET deposit_applied=%s WHERE id=%s", (amt, budget_id))


def _transfer_side_name(cur, side_type, side_id):
    """이체 대상(통장/투자 계좌)의 이름. 없거나 이체 불가면 None."""
    if side_type == 'bank':
        cur.execute("SELECT name, is_system FROM cash_deposits WHERE id=%s", (side_id,))
        r = cur.fetchone()
        return None if (not r or r['is_system']) else r['name']
    cur.execute("SELECT name FROM invest_accounts WHERE id=%s", (side_id,))
    r = cur.fetchone()
    return r['name'] if r else None


def _delete_transfer(db, tid):
    """이체 한 건을 지우고 통장 잔액·예수금 원장을 되돌린다. Flask 응답을 반환한다."""
    cur = db.cursor()
    cur.execute("SELECT * FROM account_transfers WHERE id=%s", (tid,))
    t = cur.fetchone()
    if not t:
        cur.close()
        return jsonify({'error': '이체 내역을 찾을 수 없습니다.'}), 404
    amt = float(t['amount'])
    try:
        # 통장 쪽 되돌리기: 출금이었으면 +, 입금이었으면 -  (이미 지운 통장은 건너뜀, 되돌림은 마이너스가 돼도 허용)
        if t['from_type'] == 'bank':
            _bank_adjust(cur, t['from_id'], t['currency'], +amt, allow_negative=True)
        if t['to_type'] == 'bank':
            _bank_adjust(cur, t['to_id'], t['currency'], -amt, allow_negative=True)
        cur.execute("DELETE FROM account_cash_tx WHERE ref_type='transfer' AND ref_id=%s", (tid,))
        cur.execute("DELETE FROM account_transfers WHERE id=%s", (tid,))
        _ensure_and_sync_deposit_row(db)       # commit 포함
    except Exception as e:
        db.rollback()
        cur.close()
        return jsonify({'error': str(e)}), 500
    cur.close()
    return jsonify({'ok': True})


@app.route('/api/account-transfers', methods=['GET', 'POST'])
def api_account_transfers():
    """GET: 이체 내역(최근 200건). POST: 이체 실행 — 한 트랜잭션으로 양쪽을 함께 반영한다.
    {from_type, from_id, to_type, to_id: 'bank'(현금관리 통장) | 'invest'(투자 계좌), currency: KRW|USD, amount, tx_date, memo}
      · 통장 → 투자 계좌 : 통장 잔액 감소, 계좌 예수금 증가   · 투자 계좌 → 통장 : 반대
      · 투자 계좌 → 투자 계좌 : 한쪽 예수금 감소, 다른 쪽 증가  · 통장 ↔ 통장은 지원하지 않는다
      · 통장 잔액이 모자라면 거부하고, 투자 계좌 예수금이 마이너스가 되면 이체는 하되 warning 을 돌려준다"""
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("""SELECT id, tx_date::text AS tx_date, from_type, from_id, from_name, to_type, to_id, to_name,
                              currency, amount::float AS amount, memo
                       FROM account_transfers ORDER BY tx_date DESC, id DESC LIMIT 200""")
        rows = [dict(r) for r in cur.fetchall()]
        cur.close(); db.close()
        return jsonify(rows)

    data = request.json or {}
    ft, tt = data.get('from_type'), data.get('to_type')
    currency = (data.get('currency') or 'KRW').upper()
    amount = _parse_cash_amount(data.get('amount'))
    err = None
    try:
        fid, tid_ = int(data.get('from_id')), int(data.get('to_id'))
    except (TypeError, ValueError):
        fid = tid_ = None
        err = '출금/입금 대상을 선택해 주세요.'
    if not err and (ft not in ('bank', 'invest') or tt not in ('bank', 'invest')):
        err = '출금/입금 대상 종류가 올바르지 않습니다.'
    if not err and ft == tt == 'bank':
        err = '통장끼리의 이체는 지원하지 않습니다. 투자 계좌가 한쪽에 있어야 합니다.'
    if not err and (ft, fid) == (tt, tid_):
        err = '출금과 입금 대상이 같습니다.'
    if not err and currency not in ('KRW', 'USD'):
        err = '통화는 KRW 또는 USD 여야 합니다.'
    if not err and amount is None:
        err = '금액은 0보다 큰 숫자여야 합니다.'
    tx_date = None
    if not err:
        try:
            tx_date = _parse_cash_date(data.get('tx_date'))
        except ValueError:
            err = '날짜 형식이 올바르지 않습니다. (YYYY-MM-DD)'
    if err:
        db.close()
        return jsonify({'error': err}), 400

    amount = round(amount) if currency == 'KRW' else round(amount, 4)
    cur = db.cursor()
    from_name = _transfer_side_name(cur, ft, fid)
    to_name = _transfer_side_name(cur, tt, tid_)
    if from_name is None or to_name is None:
        cur.close(); db.close()
        return jsonify({'error': '존재하지 않는 통장/계좌이거나 이체할 수 없는 대상입니다.'}), 400
    memo = data.get('memo') or f"{from_name} → {to_name}"
    warning = None
    try:
        cur.execute("""INSERT INTO account_transfers (tx_date, from_type, from_id, from_name, to_type, to_id, to_name, currency, amount, memo)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (tx_date, ft, fid, from_name, tt, tid_, to_name, currency, amount, data.get('memo')))
        new_id = cur.fetchone()[0]
        for side, sid, signed, kind in ((ft, fid, -amount, 'transfer_out'), (tt, tid_, amount, 'transfer_in')):
            if side == 'bank':
                _bank_adjust(cur, sid, currency, signed)          # 잔액 부족이면 ValueError → 전체 롤백
            else:
                cur.execute("""INSERT INTO account_cash_tx (account_id, tx_date, currency, kind, amount, ref_type, ref_id, memo)
                               VALUES (%s,%s,%s,%s,%s,'transfer',%s,%s)""", (sid, tx_date, currency, kind, signed, new_id, memo))
        if ft == 'invest':
            bal = get_account_cash_map(db).get(fid, {'krw': 0.0, 'usd': 0.0})
            left = bal['usd'] if currency == 'USD' else bal['krw']
            if left < 0:
                unit = f"${left:,.2f}" if currency == 'USD' else f"{left:,.0f}원"
                warning = f"'{from_name}' 예수금이 부족합니다 (현재 {unit}). 잔액 설정에서 현재 예수금을 맞춰 주세요."
        _ensure_and_sync_deposit_row(db)     # 예수금 행 갱신 + commit
    except ValueError as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    out = {'ok': True, 'id': new_id}
    if warning:
        out['warning'] = warning
    return jsonify(out), 201


@app.route('/api/account-transfers/<int:tid>', methods=['DELETE'])
def api_account_transfers_delete(tid):
    """이체 삭제 = 통장 잔액과 투자 계좌 예수금을 이체 전으로 되돌린다."""
    db = get_db()
    res = _delete_transfer(db, tid)
    db.close()
    return res


# ── 투자 데이터 초기화 (대개편 Step 2) ─────────────────────────
def _invest_reset_counts(cur):
    """초기화 대상 행 수를 센다."""
    def one(sql):
        cur.execute(sql)
        return int(cur.fetchone()[0])
    return {
        'stock_tx': one("SELECT COUNT(*) FROM stock_tx"),
        'etf_tx': one("SELECT COUNT(*) FROM etf_tx"),
        'cash_auto_adjustments(주식/ETF)': one(
            "SELECT COUNT(*) FROM cash_auto_adjustments WHERE source_type IN ('stock_tx','etf_tx')"),
        'account_cash_tx(매수·매도 연동분)': one(
            "SELECT COUNT(*) FROM account_cash_tx WHERE ref_type IN ('stock_tx','etf_tx')"),
        'stocks(종목)': one("SELECT COUNT(*) FROM stocks"),
        'etf(종목)': one("SELECT COUNT(*) FROM etf"),
    }


@app.route('/api/invest-reset', methods=['GET', 'POST'])
def api_invest_reset():
    """주식/ETF 거래 데이터 초기화.
    GET : 지워질 행 수와 안전 조건(올해 실현손익 아카이브 존재 여부)만 보여준다. (아무것도 바꾸지 않음)
    POST {"confirm": "초기화", "delete_masters": false} : 실제 초기화.
      - 안전 조건: 올해 realized_pnl_archive 가 저장돼 있어야 한다. (없으면 거부)
      - 기본은 종목 목록(stocks/etf)은 남기고 거래·수량/평단 강제값만 지운다.
        delete_masters=true 면 종목 목록까지 지운다.
      - 남기는 것: realized_pnl_archive, 코인/공모주, 부동산 납부 현금조정(re_payment), 투자계획 자체
    주의: 과거 매수/매도로 이미 변한 현금관리 통장 잔액은 되돌리지 않는다. (직접 확인 필요)"""
    year = date.today().year
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT COUNT(*) AS n, COALESCE(SUM(pnl),0) AS t FROM realized_pnl_archive WHERE year=%s", (year,))
    a = cur.fetchone()
    archive = {'year': year, 'count': int(a['n']), 'total': int(a['t'])}

    if request.method == 'GET':
        counts = _invest_reset_counts(cur)
        cur.close(); db.close()
        return jsonify({'will_delete': counts, 'archive': archive,
                        'can_reset': archive['count'] > 0,
                        'note': '종목 목록(stocks/etf)은 기본적으로 남기고 거래만 지웁니다.'})

    body = request.get_json(silent=True) or {}
    if body.get('confirm') != '초기화':
        cur.close(); db.close()
        return jsonify({'error': 'confirm 값에 "초기화"를 정확히 입력해야 실행됩니다.'}), 400
    if archive['count'] == 0:
        cur.close(); db.close()
        return jsonify({'error': f'{year}년 실현손익 아카이브가 없어 초기화를 거부했습니다. '
                                 f'먼저 /api/realized-archive 로 저장하세요.'}), 409
    delete_masters = bool(body.get('delete_masters'))
    before = _invest_reset_counts(cur)
    try:
        cur.execute("DELETE FROM cash_auto_adjustments WHERE source_type IN ('stock_tx','etf_tx')")
        # 거래로 생긴 예수금 줄은 거래와 함께 지운다. 입금·출금·환전·이체·잔액 조정은 그대로 남는다.
        cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('stock_tx','etf_tx')")
        cur.execute("DELETE FROM stock_tx")
        cur.execute("DELETE FROM etf_tx")
        if delete_masters:
            cur.execute("DELETE FROM rebalance_assignments WHERE source_type IN ('stock','etf')")
            cur.execute("DELETE FROM stocks")
            cur.execute("DELETE FROM etf")
        else:
            # 종목 목록은 남기되 수량/평단 흔적을 지운다. (quantity>0 인 종목은 init_db 의
            # '기존 데이터 → 거래 이전' 마이그레이션이 재시작 때 매수 거래를 다시 만들어 버리므로 0으로 만든다)
            # 운영 DB는 오래 전에 만든 테이블이라 컬럼 구성이 개발 DB와 다를 수 있다(예: quantity 컬럼이 없는 경우).
            # 그래서 실제로 존재하는 컬럼만 골라서 초기화한다. (없는 컬럼을 지정하면 전체가 롤백되어 초기화가 실패한다)
            reset_values = {'quantity': '0', 'buy_price': '0', 'qty_override': 'NULL', 'avg_price_override': 'NULL',
                            'realized_pnl_override': 'NULL', 'override_anchor_tx_id': 'NULL'}
            for table in ('stocks', 'etf'):
                cur.execute("SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = current_schema() AND table_name = %s", (table,))
                have = {r[0] for r in cur.fetchall()}
                sets = [f"{col} = {val}" for col, val in reset_values.items() if col in have]
                if sets:
                    cur.execute(f"UPDATE {table} SET " + ", ".join(sets))
        # 초기화를 했다는 표시: 이후부터 박제한 주식·ETF 실현손익을 연 실현손익에 합산한다 (_load_archive_rows)
        cur.execute("INSERT INTO app_settings (key, value) VALUES ('invest_reset_at', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (date.today().isoformat(),))
        db.commit()
        _ensure_and_sync_deposit_row(db)       # 현금관리 '예수금' 행을 남은 원장 합계에 맞춘다
    except Exception as e:
        db.rollback()
        cur.close(); db.close()
        return jsonify({'error': str(e)}), 500
    cur.close(); db.close()
    return jsonify({'ok': True, 'deleted': before, 'delete_masters': delete_masters})


# ── API: 주식 거래내역 ────────────────────────────────────────
@app.route('/api/stock-tx', methods=['GET', 'POST'])
def api_stock_tx():
    db = get_db()
    if request.method == 'GET':
        stock_id = request.args.get('stock_id')
        query  = ("SELECT t.*, s.name, s.ticker, a.name AS account_name FROM stock_tx t "
                  "LEFT JOIN stocks s ON t.stock_id = s.id LEFT JOIN invest_accounts a ON t.account_id = a.id")
        params = []
        if stock_id:
            query += " WHERE t.stock_id = %s"
            params.append(stock_id)
        a_cond, a_params, _by = _account_filter(request.args.get('account_id'))
        if a_cond:
            query += (" AND" if params else " WHERE") + a_cond[len(" AND"):]
            params += a_params
        query += " ORDER BY t.tx_date DESC, t.id DESC"
        cur = db.cursor()
        cur.execute(query, params)
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        db.close()
        pnl_map = compute_realized_pnl_map(rows, 'stock_id', _override_seed_map(db, 'stocks'))
        for r in rows:
            r['realized_pnl'] = pnl_map.get(r['id'], 0.0)
            r['is_opening'] = 1 if r.get('is_opening') else 0   # 화면 select 값('0'/'1')과 맞추기 위해 정수로
            r['settle_currency'] = r.get('settle_currency') or ''
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute("SELECT name, ticker FROM stocks WHERE id=%s", (data.get('stock_id'),))
    s = cur.fetchone()
    ticker = s['ticker'] if s else ''
    ex = get_current_exchange_rate() if is_foreign_ticker(ticker) else 1.0

    if data.get('tx_type') in ('sell', '매도'):
        held = _held_qty_for_sell(db, data.get('stock_id'), data.get('tx_date'), 'stocks', 'stock_tx', 'stock_id', account_id=_raw_account_id(data))
        if float(data.get('quantity', 0)) > held + 1e-9:
            cur.close()
            db.close()
            return jsonify({'error': f'보유 수량({held:g})보다 많은 수량을 매도할 수 없습니다.' + (' (선택한 계좌 기준)' if _raw_account_id(data) is not None else '')}), 400

    account_id, is_opening, err = _parse_tx_account(cur, data)
    err = err or _dc_ticker_error(cur, account_id, ticker)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    settle, err = _resolve_settle(ticker, data, is_opening)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    cur.execute(
    "INSERT INTO stock_tx (stock_id, tx_date, tx_type, price, quantity, fee, memo, exchange_rate, realized_pnl, account_id, is_opening, settle_currency) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
    (data.get('stock_id'), data.get('tx_date'), data.get('tx_type'),
    data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), data.get('memo'), ex, 0.0, account_id, is_opening, settle)
    )
    new_id = cur.fetchone()[0]
    tx_type = data.get('tx_type')
    sname = f"{s['name']}({s['ticker']})" if s and s.get('ticker') else (s['name'] if s else '주식')
    # 매수·매도는 그 계좌의 예수금 원장에 기록한다. (기초 보유는 이미 갖고 있던 수량이라 예수금을 건드리지 않는다)
    used = _record_trade_cash(cur, 'stock_tx', new_id, account_id, is_opening, tx_type, ticker,
                              data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), ex, settle,
                              data.get('tx_date'), f"{sname} {'매수' if tx_type in ('buy', '매수') else '매도'}")
    recalc_realized_pnl(db, data.get('stock_id'))
    cur.close()
    _ensure_and_sync_deposit_row(db)          # 현금관리 '예수금' 행 갱신 + commit
    out = {'ok': True}
    warn = _trade_cash_warning(db, account_id, used, tx_type)
    if warn:
        out['warning'] = warn
    notice = _trade_fx_notice(db, 'stock_tx', new_id)
    if notice:
        out['notice'] = notice
    db.close()
    return jsonify(out), 201


@app.route('/api/stock-tx/<int:rid>', methods=['PUT', 'DELETE'])
def api_stock_tx_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute("SELECT stock_id FROM stock_tx WHERE id=%s", (rid,))
        old_row = cur.fetchone()
        old_stock_id = old_row['stock_id'] if old_row else None
        cur.execute("SELECT name, ticker FROM stocks WHERE id=%s", (data.get('stock_id'),))
        s = cur.fetchone()
        ticker = s['ticker'] if s else ''
        ex = get_current_exchange_rate() if is_foreign_ticker(ticker) else 1.0

        if data.get('tx_type') in ('sell', '매도'):
            held = _held_qty_for_sell(db, data.get('stock_id'), data.get('tx_date'), 'stocks', 'stock_tx', 'stock_id', exclude_id=rid, account_id=_raw_account_id(data))
            if float(data.get('quantity', 0)) > held + 1e-9:
                cur.close()
                db.close()
                return jsonify({'error': f'보유 수량({held:g})보다 많은 수량을 매도할 수 없습니다.' + (' (선택한 계좌 기준)' if _raw_account_id(data) is not None else '')}), 400

        account_id, is_opening, err = _parse_tx_account(cur, data)
        err = err or _dc_ticker_error(cur, account_id, ticker)
        if err:
            cur.close(); db.close()
            return jsonify({'error': err}), 400

        settle, err = _resolve_settle(ticker, data, is_opening)
        if err:
            cur.close(); db.close()
            return jsonify({'error': err}), 400

        cur.execute(
        "UPDATE stock_tx SET stock_id=%s, tx_date=%s, tx_type=%s, price=%s, quantity=%s, fee=%s, memo=%s, exchange_rate=%s, account_id=%s, is_opening=%s, settle_currency=%s WHERE id=%s",
        (data.get('stock_id'), data.get('tx_date'), data.get('tx_type'),
        data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), data.get('memo'), ex, account_id, is_opening, settle, rid)
        )
        tx_type = data.get('tx_type')
        sname = f"{s['name']}({s['ticker']})" if s and s.get('ticker') else (s['name'] if s else '주식')
        # 예전 방식(은행 통장 차감)으로 기록돼 있던 거래라면 그 차감을 먼저 되돌리고, 새 방식(계좌 예수금)으로 다시 기록한다
        _remove_cash_adj(cur, 'stock_tx', rid)
        used = _record_trade_cash(cur, 'stock_tx', rid, account_id, is_opening, tx_type, ticker,
                                  data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), ex, settle,
                                  data.get('tx_date'), f"{sname} {'매수' if tx_type in ('buy', '매수') else '매도'}")
        if old_stock_id is not None and old_stock_id != data.get('stock_id'):
            recalc_realized_pnl(db, old_stock_id)
        recalc_realized_pnl(db, data.get('stock_id'))
        cur.close()
        _ensure_and_sync_deposit_row(db)
        out = {'ok': True}
        warn = _trade_cash_warning(db, account_id, used, tx_type)
        if warn:
            out['warning'] = warn
        notice = _trade_fx_notice(db, 'stock_tx', rid)
        if notice:
            out['notice'] = notice
        db.close()
        return jsonify(out)
    cur = db.cursor()
    cur.execute("SELECT stock_id FROM stock_tx WHERE id=%s", (rid,))
    old_row = cur.fetchone()
    old_stock_id = old_row['stock_id'] if old_row else None
    _remove_cash_adj(cur, 'stock_tx', rid)       # 예전 방식으로 기록된 거래의 통장 차감 되돌림
    cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('stock_tx','stock_tx_fx') AND ref_id=%s", (rid,))   # 계좌 예수금 반영 되돌림
    cur.execute("DELETE FROM stock_tx WHERE id = %s", (rid,))
    if old_stock_id is not None:
        recalc_realized_pnl(db, old_stock_id)
    cur.close()
    _ensure_and_sync_deposit_row(db)
    db.close()
    return jsonify({'ok': True})


# ── API: ETF ─────────────────────────────────────────────────
@app.route('/api/etf', methods=['GET', 'POST'])
def api_etf():
    db = get_db()
    if request.method == 'GET':
        acct_cond, acct_params, by_acct = _account_filter(request.args.get('account_id'))   # 주식 API 와 동일 규칙
        cur = db.cursor()
        cur.execute("SELECT id, name, ticker, current_price, etf_type, category, memo, COALESCE(ath,0) as ath, "
                    "qty_override, avg_price_override, override_anchor_tx_id FROM etf ORDER BY name")
        etfs = [dict(r) for r in cur.fetchall()]
        item_accts = _item_accounts(db, 'etf_tx', 'etf_id')
        for e_ in etfs:
            accts = item_accts.get(e_['id'], set())
            has_override = e_.get('qty_override') is not None or e_.get('avg_price_override') is not None
            e_['override_locked'] = len(accts) > 1 and (by_acct or not has_override)
            if by_acct and accts != {acct_params[0] if acct_params else None}:
                e_['qty_override'] = e_['avg_price_override'] = e_['override_anchor_tx_id'] = None
        # SQL 기반 qty (대시보드·테크트리와 동일 기준, 음수 0 처리)
        cur.execute("""
            SELECT e.id,
                GREATEST(0, COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0)
                          - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0)) AS qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
            FROM etf e LEFT JOIN etf_tx t ON t.etf_id = e.id""" + acct_cond + """
            GROUP BY e.id
        """, acct_params)
        sql_etf = {r['id']: {'qty': float(r['qty'] or 0), 'buy_qty': float(r['buy_qty'] or 0), 'sell_qty': float(r['sell_qty'] or 0)}
                   for r in cur.fetchall()}
        cur.execute("SELECT t.id, t.etf_id, t.account_id, t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, "
                    "COALESCE(t.realized_pnl,0) as realized_pnl FROM etf_tx t WHERE TRUE" + acct_cond +
                    " ORDER BY t.etf_id, t.tx_date, t.id", acct_params)
        all_tx = cur.fetchall()
        cur.close()

        from collections import defaultdict
        tx_by_etf = defaultdict(list)
        for tx in all_tx:
            tx_by_etf[tx['etf_id']].append(tx)

        result = []
        try:
            for e in etfs:
                info     = sql_etf.get(e['id'], {'qty': 0.0, 'buy_qty': 0.0, 'sell_qty': 0.0})
                if by_acct and not tx_by_etf.get(e['id']):
                    continue   # 계좌별 보기: 그 계좌에 거래가 없는 종목은 뺀다
                qty_calc = info['qty']
                _, avg_calc, _ = calc_position(tx_by_etf[e['id']])     # 강제값 없는 '원래' 평단가
                avg_calc = avg_calc if (avg_calc is not None and avg_calc == avg_calc) else 0.0  # NaN guard
                # 강제 지정값이 있으면 기준점에서 포지션을 그 값으로 덮어쓰고 이후 거래를 적용.
                # 매수 → 평단가 가중평균 갱신, 매도 → 강제 평단가 대비 실현손익
                qty, avg, realized, qty_forced, avg_forced = _position_with_overrides(
                    e, qty_calc, tx_by_etf[e['id']])
                if by_acct and qty <= 0:
                    continue   # 계좌별 보기: 지금 보유 중인 종목만 (수기 수정한 수량까지 반영해 판단)
                eval_amt = round(qty * _sf(e['current_price']))
                cost_amt = round(qty * avg)
                e['quantity']       = qty
                e['avg_price']      = avg if (qty > 0 or avg_forced) else None
                e['auto_quantity']  = qty_calc
                e['auto_avg_price'] = avg_calc if qty_calc > 0 else None
                e['qty_override']       = qty if qty_forced else None
                e['avg_price_override'] = avg if avg_forced else None
                e['eval_amount']    = eval_amt
                e['unrealized_pnl'] = eval_amt - cost_amt
                e['return_rate']    = round((eval_amt - cost_amt) / cost_amt * 100, 2) if cost_amt else 0
                e['realized_pnl']   = round(realized)
                e['buy_qty']        = info['buy_qty']
                e['sell_qty']       = info['sell_qty']
                result.append(e)
        except Exception as ex:
            import traceback
            db.close()
            return jsonify({'error': str(ex), 'trace': traceback.format_exc()}), 500
        db.close()
        return jsonify(result)

    data = request.json or {}
    cur = db.cursor()
    # 신규 등록 시에도 보유수량/평단가를 바로 강제 지정할 수 있게 한다 (거래내역 없이 잔고만 반영하는 경우)
    cur.execute(
    "INSERT INTO etf (name, ticker, current_price, etf_type, category, memo, qty_override, avg_price_override)"
    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
    (data.get('name'), data.get('ticker'),
    data.get('current_price', 0), data.get('etf_type'), data.get('category'), data.get('memo'),
    _override_val(data.get('qty_override')), _override_val(data.get('avg_price_override')))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/etf/<int:rid>', methods=['PUT', 'DELETE'])
def api_etf_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json or {}
        cur = db.cursor()
        if not str(data.get('ticker') or '').strip() and _has_dc_tx(cur, 'etf_tx', 'etf_id', rid):
            cur.close(); db.close()
            return jsonify({'error': 'DC 계좌에 거래가 있는 종목은 종목코드를 비울 수 없습니다.'}), 400
        ov_clause, ov_params = _override_set_clause(data, 'etf_tx', 'etf_id', rid)
        cur.execute(
        "UPDATE etf SET name=%s, ticker=%s, current_price=%s, etf_type=%s, category=%s, memo=%s"
        + ov_clause + " WHERE id=%s",
        [data.get('name'), data.get('ticker'),
        data.get('current_price', 0), data.get('etf_type'), data.get('category'), data.get('memo')]
        + ov_params + [rid]
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('etf_tx','etf_tx_fx') AND ref_id IN (SELECT id FROM etf_tx WHERE etf_id = %s)", (rid,))
    cur.execute("DELETE FROM etf_tx WHERE etf_id = %s", (rid,))
    cur.execute("DELETE FROM etf WHERE id = %s", (rid,))
    cur.close()
    _ensure_and_sync_deposit_row(db)
    db.close()
    return jsonify({'ok': True})


# ── API: ETF 거래내역 ──────────────────────────────────────────
@app.route('/api/etf-tx', methods=['GET', 'POST'])
def api_etf_tx():
    db = get_db()
    if request.method == 'GET':
        etf_id = request.args.get('etf_id')
        query  = ("SELECT t.*, e.name, e.ticker, a.name AS account_name FROM etf_tx t "
                  "LEFT JOIN etf e ON t.etf_id = e.id LEFT JOIN invest_accounts a ON t.account_id = a.id")
        params = []
        if etf_id:
            query += " WHERE t.etf_id = %s"
            params.append(etf_id)
        a_cond, a_params, _by = _account_filter(request.args.get('account_id'))
        if a_cond:
            query += (" AND" if params else " WHERE") + a_cond[len(" AND"):]
            params += a_params
        query += " ORDER BY t.tx_date DESC, t.id DESC"
        cur = db.cursor()
        cur.execute(query, params)
        rows = [dict(r) for r in cur.fetchall()]
        cur.close(); db.close()
        pnl_map = compute_realized_pnl_map(rows, 'etf_id', _override_seed_map(db, 'etf'))
        for r in rows:
            r['realized_pnl'] = pnl_map.get(r['id'], 0.0)
            r['is_opening'] = 1 if r.get('is_opening') else 0
            r['settle_currency'] = r.get('settle_currency') or ''
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute("SELECT name, ticker FROM etf WHERE id=%s", (data.get('etf_id'),))
    e = cur.fetchone()
    ticker = e['ticker'] if e else ''
    ex = get_current_exchange_rate() if is_foreign_ticker(ticker) else 1.0

    if data.get('tx_type') in ('sell', '매도'):
        held = _held_qty_for_sell(db, data.get('etf_id'), data.get('tx_date'), 'etf', 'etf_tx', 'etf_id', account_id=_raw_account_id(data))
        if float(data.get('quantity', 0)) > held + 1e-9:
            cur.close()
            db.close()
            return jsonify({'error': f'보유 수량({held:g})보다 많은 수량을 매도할 수 없습니다.' + (' (선택한 계좌 기준)' if _raw_account_id(data) is not None else '')}), 400

    account_id, is_opening, err = _parse_tx_account(cur, data)
    err = err or _dc_ticker_error(cur, account_id, ticker)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    settle, err = _resolve_settle(ticker, data, is_opening)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    cur.execute(
    "INSERT INTO etf_tx (etf_id, tx_date, tx_type, price, quantity, fee, memo, exchange_rate, realized_pnl, account_id, is_opening, settle_currency) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
    (data.get('etf_id'), data.get('tx_date'), data.get('tx_type'),
    data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), data.get('memo'), ex, 0.0, account_id, is_opening, settle)
    )
    new_id = cur.fetchone()[0]
    tx_type = data.get('tx_type')
    ename = f"{e['name']}({e['ticker']})" if e and e.get('ticker') else (e['name'] if e else 'ETF')
    used = _record_trade_cash(cur, 'etf_tx', new_id, account_id, is_opening, tx_type, ticker,
                              data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), ex, settle,
                              data.get('tx_date'), f"{ename} ETF {'매수' if tx_type in ('buy', '매수') else '매도'}")
    recalc_realized_pnl(db, data.get('etf_id'), is_etf=True)
    cur.close()
    _ensure_and_sync_deposit_row(db)
    out = {'ok': True}
    warn = _trade_cash_warning(db, account_id, used, tx_type)
    if warn:
        out['warning'] = warn
    notice = _trade_fx_notice(db, 'etf_tx', new_id)
    if notice:
        out['notice'] = notice
    db.close()
    return jsonify(out), 201


@app.route('/api/etf-tx/<int:rid>', methods=['PUT', 'DELETE'])
def api_etf_tx_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("SELECT etf_id FROM etf_tx WHERE id=%s", (rid,))
        old_row = cur.fetchone()
        old_etf_id = old_row['etf_id'] if old_row else None
        _remove_cash_adj(cur, 'etf_tx', rid)       # 예전 방식으로 기록된 거래의 통장 차감 되돌림
        cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('etf_tx','etf_tx_fx') AND ref_id=%s", (rid,))   # 계좌 예수금 반영 되돌림
        cur.execute("DELETE FROM etf_tx WHERE id = %s", (rid,))
        if old_etf_id is not None:
            recalc_realized_pnl(db, old_etf_id, is_etf=True)
        cur.close()
        _ensure_and_sync_deposit_row(db)
        db.close()
        return jsonify({'ok': True})
    data = request.json
    cur = db.cursor()
    cur.execute("SELECT etf_id FROM etf_tx WHERE id=%s", (rid,))
    old_row = cur.fetchone()
    old_etf_id = old_row['etf_id'] if old_row else None
    cur.execute("SELECT name, ticker FROM etf WHERE id=%s", (data.get('etf_id'),))
    e = cur.fetchone()
    ticker = e['ticker'] if e else ''
    ex = get_current_exchange_rate() if is_foreign_ticker(ticker) else 1.0

    if data.get('tx_type') in ('sell', '매도'):
        held = _held_qty_for_sell(db, data.get('etf_id'), data.get('tx_date'), 'etf', 'etf_tx', 'etf_id', exclude_id=rid, account_id=_raw_account_id(data))
        if float(data.get('quantity', 0)) > held + 1e-9:
            cur.close()
            db.close()
            return jsonify({'error': f'보유 수량({held:g})보다 많은 수량을 매도할 수 없습니다.' + (' (선택한 계좌 기준)' if _raw_account_id(data) is not None else '')}), 400

    account_id, is_opening, err = _parse_tx_account(cur, data)
    err = err or _dc_ticker_error(cur, account_id, ticker)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    settle, err = _resolve_settle(ticker, data, is_opening)
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400

    cur.execute(
    "UPDATE etf_tx SET etf_id=%s, tx_date=%s, tx_type=%s, price=%s, quantity=%s, fee=%s, memo=%s, exchange_rate=%s, account_id=%s, is_opening=%s, settle_currency=%s WHERE id=%s",
    (data.get('etf_id'), data.get('tx_date'), data.get('tx_type'),
    data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), data.get('memo'), ex, account_id, is_opening, settle, rid)
    )
    tx_type = data.get('tx_type')
    ename = f"{e['name']}({e['ticker']})" if e and e.get('ticker') else (e['name'] if e else 'ETF')
    _remove_cash_adj(cur, 'etf_tx', rid)       # 예전 방식(통장 차감)으로 기록돼 있었다면 먼저 되돌리고 새 방식으로 다시 기록
    used = _record_trade_cash(cur, 'etf_tx', rid, account_id, is_opening, tx_type, ticker,
                              data.get('price', 0), data.get('quantity', 0), data.get('fee', 0), ex, settle,
                              data.get('tx_date'), f"{ename} ETF {'매수' if tx_type in ('buy', '매수') else '매도'}")
    if old_etf_id is not None and old_etf_id != data.get('etf_id'):
        recalc_realized_pnl(db, old_etf_id, is_etf=True)
    recalc_realized_pnl(db, data.get('etf_id'), is_etf=True)
    cur.close()
    _ensure_and_sync_deposit_row(db)
    out = {'ok': True}
    warn = _trade_cash_warning(db, account_id, used, tx_type)
    if warn:
        out['warning'] = warn
    notice = _trade_fx_notice(db, 'etf_tx', rid)
    if notice:
        out['notice'] = notice
    db.close()
    return jsonify(out)


# ── API: 코인 ────────────────────────────────────────────────
@app.route('/api/crypto', methods=['GET', 'POST'])
def api_crypto():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM crypto ORDER BY name")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO crypto (name, symbol, exchange, buy_date, buy_price, quantity, current_price, memo) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
    (data.get('name'), data.get('symbol'), data.get('exchange'), data.get('buy_date'),
    data.get('buy_price', 0), data.get('quantity', 0),
    data.get('current_price', 0), data.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/crypto/<int:rid>', methods=['PUT', 'DELETE'])
def api_crypto_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE crypto SET name=%s, symbol=%s, exchange=%s, buy_date=%s, buy_price=%s, quantity=%s, current_price=%s, memo=%s WHERE id=%s",
        (data.get('name'), data.get('symbol'), data.get('exchange'), data.get('buy_date'),
        data.get('buy_price', 0), data.get('quantity', 0),
        data.get('current_price', 0), data.get('memo'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM crypto WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 코인 매도기록 ───────────────────────────────────────
def _ensure_crypto_sell_table(db):
    cur = db.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crypto_sell (
            id SERIAL PRIMARY KEY, sell_date DATE NOT NULL,
            name TEXT NOT NULL, pnl INTEGER DEFAULT 0,
            memo TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.commit()
    cur.close()

@app.route('/api/crypto-sell', methods=['GET', 'POST'])
def api_crypto_sell():
    db = get_db()
    _ensure_crypto_sell_table(db)
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM crypto_sell ORDER BY sell_date DESC, id DESC")
        rows = rows_to_list(cur.fetchall())
        cur.close()
        db.close()
        return jsonify(rows)
    data = request.json
    cur = db.cursor()
    cur.execute(
        "INSERT INTO crypto_sell (sell_date, name, pnl, memo) VALUES (%s, %s, %s, %s)",
        (data.get('sell_date'), data.get('name'), data.get('pnl', 0), data.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201

@app.route('/api/crypto-sell/<int:rid>', methods=['PUT', 'DELETE'])
def api_crypto_sell_detail(rid):
    db = get_db()
    _ensure_crypto_sell_table(db)
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
            "UPDATE crypto_sell SET sell_date=%s, name=%s, pnl=%s, memo=%s WHERE id=%s",
            (data.get('sell_date'), data.get('name'), data.get('pnl', 0), data.get('memo'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM crypto_sell WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 코인 매수기록 ───────────────────────────────────────
def _ensure_crypto_buy_table(db):
    cur = db.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crypto_buy (
            id SERIAL PRIMARY KEY, buy_date DATE NOT NULL,
            name TEXT NOT NULL, symbol TEXT, exchange TEXT,
            buy_price REAL DEFAULT 0, quantity REAL DEFAULT 0,
            memo TEXT, amount REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 기존 테이블에 amount 컬럼이 없으면 추가하고, 비어 있는 행은 단가×수량으로 채운다
    cur.execute("ALTER TABLE crypto_buy ADD COLUMN IF NOT EXISTS amount REAL DEFAULT 0")
    cur.execute("UPDATE crypto_buy SET amount = buy_price * quantity WHERE amount IS NULL OR amount = 0")
    # 워커 2개가 09:05에 동시에 돌 때 같은 날 2건이 생기지 않게 하루 1건으로 묶는다
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS crypto_buy_auto_daily_uidx
        ON crypto_buy (buy_date, symbol) WHERE memo = '매일 자동 매수'
    """)
    db.commit()
    cur.close()

@app.route('/api/crypto-buy', methods=['GET', 'POST'])
def api_crypto_buy():
    db = get_db()
    _ensure_crypto_buy_table(db)
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM crypto_buy ORDER BY buy_date DESC, id DESC")
        rows = rows_to_list(cur.fetchall())
        cur.close()
        db.close()
        return jsonify(rows)
    data = request.json
    _bp = float(data.get('buy_price') or 0)
    _qt = float(data.get('quantity') or 0)
    _am = float(data.get('amount') or 0) or _bp * _qt
    cur = db.cursor()
    cur.execute(
        "INSERT INTO crypto_buy (buy_date, name, symbol, exchange, buy_price, quantity, memo, amount) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (data.get('buy_date'), data.get('name'), data.get('symbol'), data.get('exchange'),
         _bp, _qt, data.get('memo'), _am)
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201

@app.route('/api/crypto-buy/<int:rid>', methods=['PUT', 'DELETE'])
def api_crypto_buy_detail(rid):
    db = get_db()
    _ensure_crypto_buy_table(db)
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        _bp = float(data.get('buy_price') or 0)
        _qt = float(data.get('quantity') or 0)
        _am = float(data.get('amount') or 0) or _bp * _qt
        cur.execute(
            "UPDATE crypto_buy SET buy_date=%s, name=%s, symbol=%s, exchange=%s, buy_price=%s, quantity=%s, memo=%s, amount=%s WHERE id=%s",
            (data.get('buy_date'), data.get('name'), data.get('symbol'), data.get('exchange'),
             _bp, _qt, data.get('memo'), _am, rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM crypto_buy WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── 코인 매일 자동 매수 ──────────────────────────────────────────
AUTO_BUY_MEMO = '매일 자동 매수'
AUTO_BUY_SETTINGS_KEY = 'crypto_auto_buy'

def _get_crypto_auto_buy_settings(db):
    """매일 자동 매수 설정. 기본값: 비트코인(BTC) 업비트, 매일 1만원, 켜짐."""
    defaults = {'enabled': True, 'name': '비트코인', 'symbol': 'BTC',
                'exchange': '업비트', 'amount': 10000}
    try:
        cur = db.cursor()
        cur.execute("SELECT value FROM app_settings WHERE key=%s", (AUTO_BUY_SETTINGS_KEY,))
        row = cur.fetchone()
        cur.close()
        if row and row['value']:
            import json as _json
            saved = _json.loads(row['value'])
            if isinstance(saved, dict):
                defaults.update(saved)
    except Exception as e:
        print(f"[auto-buy] 설정 읽기 실패, 기본값 사용: {e}")
    return defaults

def _run_crypto_auto_buy(force=False):
    """오늘자 자동 매수 1건을 매수 기록에 남기고 보유 수량·평단가를 갱신한다.
    이미 오늘 자동 기록이 있으면 건너뛴다(중복 방지).
    실제 거래소에서 사는 게 아니라 앱 기록만 남긴다."""
    db = get_db()
    try:
        _ensure_crypto_buy_table(db)
        cfg = _get_crypto_auto_buy_settings(db)
        if not cfg.get('enabled') and not force:
            return {'ok': False, 'skipped': 'disabled'}
        symbol = (cfg.get('symbol') or 'BTC').upper()
        name = cfg.get('name') or symbol
        exchange = cfg.get('exchange') or '업비트'
        amount = float(cfg.get('amount') or 10000)
        today = _today_kst()
        cur = db.cursor()
        cur.execute(
            "SELECT COUNT(*) AS n FROM crypto_buy WHERE buy_date=%s AND symbol=%s AND memo=%s",
            (today, symbol, AUTO_BUY_MEMO))
        if ((cur.fetchone() or {}).get('n', 0) > 0) and not force:
            cur.close()
            return {'ok': False, 'skipped': 'already_recorded', 'date': str(today)}
        prices = _fetch_crypto_prices([symbol])
        price = prices.get(symbol)
        if not price:
            cur.close()
            return {'ok': False, 'skipped': 'price_fetch_failed'}
        qty = amount / price
        cur.execute(
            "INSERT INTO crypto_buy (buy_date, name, symbol, exchange, buy_price, quantity, memo, amount) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (buy_date, symbol) WHERE memo = '매일 자동 매수' DO NOTHING",
            (today, name, symbol, exchange, price, qty, AUTO_BUY_MEMO, amount))
        if cur.rowcount == 0:
            # 다른 워커가 같은 날 먼저 기록함 (09:05 동시 실행 대비)
            cur.close()
            db.rollback()
            return {'ok': False, 'skipped': 'already_recorded', 'date': str(today)}
        # 보유 수량·평단가 갱신 (없으면 새로 만듦)
        cur.execute("SELECT id, buy_price, quantity FROM crypto WHERE symbol=%s AND exchange=%s ORDER BY id LIMIT 1",
                    (symbol, exchange))
        row = cur.fetchone()
        if row:
            old_qty = float(row['quantity'] or 0)
            old_avg = float(row['buy_price'] or 0)
            new_qty = old_qty + qty
            new_avg = (old_qty * old_avg + amount) / new_qty if new_qty else price
            cur.execute("UPDATE crypto SET buy_price=%s, quantity=%s, current_price=%s WHERE id=%s",
                        (new_avg, new_qty, price, row['id']))
        else:
            cur.execute(
                "INSERT INTO crypto (name, symbol, exchange, buy_date, buy_price, quantity, current_price, memo) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (name, symbol, exchange, str(today), price, qty, price, AUTO_BUY_MEMO))
        cur.close()
        db.commit()
        _clear_summary_cache()
        return {'ok': True, 'date': str(today), 'name': name, 'symbol': symbol,
                'price': price, 'quantity': qty, 'amount': amount}
    finally:
        db.close()

@app.route('/api/crypto-auto-buy/run', methods=['POST'])
def api_crypto_auto_buy_run():
    """오늘 자동 매수를 지금 바로 1건 기록한다. 이미 오늘 기록이 있으면 건너뛴다."""
    try:
        res = _run_crypto_auto_buy()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify(res)


# ── API: 공모주 ──────────────────────────────────────────────
@cache.cached(timeout=180)
def _get_ipo_cached():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM ipo ORDER BY listing_date DESC, id DESC")
    rows = cur.fetchall()
    cur.close()
    db.close()
    return rows_to_list(rows)

@app.route('/api/ipo', methods=['GET', 'POST'])
def api_ipo():
    if request.method == 'GET':
        return jsonify(_get_ipo_cached())

    db = get_db()
    data = request.json
    cur = db.cursor()
    cur.execute(
        "INSERT INTO ipo (name, listing_date, ipo_price, quantity, realized_pnl, fee, memo, lockup_ratio, floating_ratio) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (data.get('name'), data.get('listing_date'), data.get('ipo_price', 0),
         data.get('quantity', 0), data.get('realized_pnl', 0), data.get('fee', 0), data.get('memo'),
         data.get('lockup_ratio', 0), data.get('floating_ratio', 0))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/ipo/<int:rid>', methods=['PUT', 'DELETE'])
def api_ipo_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
            "UPDATE ipo SET name=%s, listing_date=%s, ipo_price=%s, quantity=%s, realized_pnl=%s, fee=%s, memo=%s, lockup_ratio=%s, floating_ratio=%s WHERE id=%s",
            (data.get('name'), data.get('listing_date'), data.get('ipo_price', 0),
             data.get('quantity', 0), data.get('realized_pnl', 0), data.get('fee', 0), data.get('memo'),
             data.get('lockup_ratio', 0), data.get('floating_ratio', 0), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM ipo WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 종목별 투자계획 ──────────────────────────────────────
@cache.cached(timeout=180)
def _get_split_buy_plans_cached():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM split_buy_plans ORDER BY id ASC")
    rows = cur.fetchall()
    cur.close()
    db.close()
    return rows_to_list(rows)

def _lev_etf_price(index_val, idx_ref):
    """지수 -> 레버리지(2x) ETF 가격 근사. 0 이하이면 None(매수 불가 구간)."""
    p = idx_ref['price0'] * (1 + 2 * (index_val / idx_ref['index0'] - 1))
    return p if p > 0 else None


def _parse_index_ref(d):
    """요청 JSON의 index_ref({index0, price0}) 검증. 없으면 None."""
    ref = d.get('index_ref')
    if not ref:
        return None
    try:
        i0, p0 = float(ref['index0']), float(ref['price0'])
    except (KeyError, TypeError, ValueError):
        return None
    return {'index0': i0, 'price0': p0} if i0 > 0 and p0 > 0 else None


def _calc_invest_plan_steps(target_price, upper_pct, lower_pct,
                             split_count, total_budget, strategy, usd_krw=None, idx_ref=None):
    """
    상단 매수가 기준으로 분할매수 차수를 계산.

    예: target=60,000 / upper=0% / lower=20% / 5차
      1차: 60,000원 (0%)
      2차: 57,000원 (-5%)
      3차: 54,000원 (-10%)
      4차: 51,000원 (-15%)
      5차: 48,000원 (-20%)

    전략별 배분:
      equal:           [20%, 20%, 20%, 20%, 20%]
      inverse_pyramid: 하락할수록 비중↑ (역피라미딩)
      pyramid:         하락할수록 비중↓ (정피라미딩 / 추세추종)
    """
    total_range = upper_pct + lower_pct   # 전체 범위 %
    step_pct    = total_range / (split_count - 1) if split_count > 1 else 0

    # 각 차수의 기준가 대비 하락률
    pct_points = [upper_pct - step_pct * i for i in range(split_count)]

    # 배분 가중치 결정
    if strategy == 'equal':
        weights = [1.0 / split_count] * split_count

    elif strategy == 'inverse_pyramid':
        # 1.0, 1.5, 2.25, 3.375, 5.0625 ... (1.5배씩 증가)
        raw = [1.0 * (1.5 ** i) for i in range(split_count)]
        total_w = sum(raw)
        weights = [w / total_w for w in raw]

    elif strategy == 'pyramid':
        raw = [1.0 * (1.5 ** i) for i in range(split_count - 1, -1, -1)]
        total_w = sum(raw)
        weights = [w / total_w for w in raw]

    else:
        weights = [1.0 / split_count] * split_count

    is_foreign = usd_krw and usd_krw > 1
    steps = []
    cumulative = 0
    for i, (pct, weight) in enumerate(zip(pct_points, weights)):
        raw_trigger   = target_price * (1 + pct / 100)
        trigger_price = round(raw_trigger, 2) if (is_foreign or idx_ref) else round(raw_trigger)
        amount        = round(total_budget * weight)
        etf_price     = None
        if idx_ref:
            # 지수 모드: trigger_price는 지수 값. 주수는 환산 ETF 가격으로 계산
            etf_price = _lev_etf_price(trigger_price, idx_ref)
            shares = round(amount / etf_price, 4) if etf_price else 0
        elif is_foreign:
            shares = round(amount / (trigger_price * usd_krw), 4) if trigger_price > 0 else 0
        else:
            shares = round(amount / trigger_price, 4) if trigger_price > 0 else 0
        cumulative   += amount

        steps.append({
            'step_no':       i + 1,
            'pct_from_target': round(pct, 1),
            'trigger_price': trigger_price,
            'etf_price':     round(etf_price) if etf_price else None,
            'weight_pct':    round(weight * 100, 1),
            'amount':        amount,
            'shares':        shares,
            'cumulative':    cumulative,
            'label':         (f"+{pct:.1f}%" if pct > 0
                              else f"{pct:.1f}%" if pct < 0
                              else "상단 매수가"),
        })

    return steps


@app.route('/api/rebalance', methods=['GET'])
def api_rebalance_get():
    """올웨더 자산 배분 현황 조회"""
    db = get_db()
    cur = db.cursor()

    # 저장된 배분 설정 조회
    cur.execute("SELECT * FROM rebalance_assignments")
    assignments = {(r['source_type'], r['source_id']): dict(r) for r in cur.fetchall()}

    # 올웨더 ETF 조회 (현재 평가액 포함)
    cur.execute("""
        SELECT e.id, e.name, e.ticker, e.current_price, e.category,
               e.qty_override, e.avg_price_override,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0)
                   AND t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS post_anchor_buy_qty,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0)
                   AND t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS post_anchor_buy_amt,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0) THEN
                   (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                         WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                   ELSE 0 END), 0) AS post_anchor_qty,
               GREATEST(0,
                 COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END),0)
               - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END),0)
               ) AS qty
        FROM etf e
        LEFT JOIN etf_tx t ON t.etf_id = e.id
        WHERE LOWER(e.category) LIKE '%올웨더%'
        GROUP BY e.id
    """)
    etfs = rows_to_list(cur.fetchall())

    # 올웨더 주식 조회
    cur.execute("""
        SELECT s.id, s.name, s.ticker, s.current_price, s.category,
               s.qty_override, s.avg_price_override,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0)
                   AND t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS post_anchor_buy_qty,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0)
                   AND t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS post_anchor_buy_amt,
               COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0) THEN
                   (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                         WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                   ELSE 0 END), 0) AS post_anchor_qty,
               GREATEST(0,
                 COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END),0)
               - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END),0)
               ) AS qty
        FROM stocks s
        LEFT JOIN stock_tx t ON t.stock_id = s.id
        WHERE LOWER(s.category) LIKE '%올웨더%'
        GROUP BY s.id
    """)
    stocks = rows_to_list(cur.fetchall())

    # 올웨더 ETF/주식 거래내역 조회 (평단가·매입원가 계산용)
    cur.execute("""
        SELECT t.etf_id, t.tx_type, t.price, t.quantity
        FROM etf_tx t
        JOIN etf e ON e.id = t.etf_id
        WHERE LOWER(e.category) LIKE '%올웨더%'
        ORDER BY t.etf_id, t.tx_date, t.id
    """)
    etf_tx_rows = cur.fetchall()
    cur.execute("""
        SELECT t.stock_id, t.tx_type, t.price, t.quantity
        FROM stock_tx t
        JOIN stocks s ON s.id = t.stock_id
        WHERE LOWER(s.category) LIKE '%올웨더%'
        ORDER BY t.stock_id, t.tx_date, t.id
    """)
    stock_tx_rows = cur.fetchall()
    cur.close()
    db.close()

    from collections import defaultdict
    etf_tx_by_id = defaultdict(list)
    for r in etf_tx_rows:
        etf_tx_by_id[r['etf_id']].append(r)
    stock_tx_by_id = defaultdict(list)
    for r in stock_tx_rows:
        stock_tx_by_id[r['stock_id']].append(r)

    # 현재가 × 수량 = 평가액, calc_position()으로 평단가·매입원가 계산
    result_items = []
    for item in etfs:
        key = ('etf', item['id'])
        asgn = assignments.get(key, {})
        _, avg_calc, _ = calc_position(etf_tx_by_id[item['id']])
        avg_calc = avg_calc if (avg_calc is not None and avg_calc == avg_calc) else 0.0  # NaN guard
        qty, avg, _qf, _af = _eff_position(float(item['qty'] or 0), avg_calc, item)
        eval_amt = round(qty * float(item['current_price'] or 0))
        cost_amt = round(qty * avg)
        result_items.append({
            'source_type': 'etf', 'source_id': item['id'],
            'name': item['name'], 'ticker': item['ticker'],
            'eval_amount': eval_amt,
            'cost_amount': cost_amt,
            'avg_price': avg if qty > 0 else None,
            'return_rate': round((eval_amt - cost_amt) / cost_amt * 100, 2) if cost_amt else None,
            'asset_class': asgn.get('asset_class', ''),
        })
    for item in stocks:
        key = ('stock', item['id'])
        asgn = assignments.get(key, {})
        _, avg_calc, _ = calc_position(stock_tx_by_id[item['id']])
        avg_calc = avg_calc if (avg_calc is not None and avg_calc == avg_calc) else 0.0  # NaN guard
        qty, avg, _qf, _af = _eff_position(float(item['qty'] or 0), avg_calc, item)
        eval_amt = round(qty * float(item['current_price'] or 0))
        cost_amt = round(qty * avg)
        result_items.append({
            'source_type': 'stock', 'source_id': item['id'],
            'name': item['name'], 'ticker': item['ticker'],
            'eval_amount': eval_amt,
            'cost_amount': cost_amt,
            'avg_price': avg if qty > 0 else None,
            'return_rate': round((eval_amt - cost_amt) / cost_amt * 100, 2) if cost_amt else None,
            'asset_class': asgn.get('asset_class', ''),
        })

    # 현금 항목
    cash_row = assignments.get(('cash', 0), {})
    cash_amount = int(cash_row.get('cash_amount', 0) or 0)

    return jsonify({'items': result_items, 'cash': cash_amount})


@app.route('/api/rebalance', methods=['POST'])
def api_rebalance_save():
    """올웨더 자산 배분 설정 저장"""
    db = get_db()
    d = request.json or {}
    assignments = d.get('assignments', [])  # [{source_type, source_id, asset_class}]
    cash = int(d.get('cash', 0) or 0)
    cur = db.cursor()
    for a in assignments:
        cur.execute("""
            INSERT INTO rebalance_assignments (source_type, source_id, asset_class)
            VALUES (%s, %s, %s)
            ON CONFLICT (source_type, source_id)
            DO UPDATE SET asset_class = EXCLUDED.asset_class
        """, (a['source_type'], a['source_id'], a['asset_class']))
    # 현금 저장
    cur.execute("""
        INSERT INTO rebalance_assignments (source_type, source_id, asset_class, cash_amount)
        VALUES ('cash', 0, 'cash', %s)
        ON CONFLICT (source_type, source_id)
        DO UPDATE SET asset_class='cash', cash_amount=EXCLUDED.cash_amount
    """, (cash,))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


AWC_DEFAULT_TARGETS = {
    'long_bond': 43.24, 'equity': 32.43, 'short_bond': 16.22, 'gold': 8.11,
}


@app.route('/api/awc-calculator', methods=['GET'])
def api_awc_calculator_get():
    """올웨더 비중 계산기 - 저장된 목표비중/입력금액 조회 (실제 보유 종목과 무관, 별도 저장)"""
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT asset_class, target_pct, amount FROM awc_calculator")
    saved = {r['asset_class']: dict(r) for r in cur.fetchall()}
    cur.close()
    db.close()

    items = []
    for cls, default_pct in AWC_DEFAULT_TARGETS.items():
        row = saved.get(cls)
        items.append({
            'asset_class': cls,
            'target_pct': float(row['target_pct']) if row else default_pct,
            'amount': int(row['amount']) if row else 0,
        })
    return jsonify({'items': items})


@app.route('/api/awc-calculator', methods=['POST'])
def api_awc_calculator_save():
    """올웨더 비중 계산기 - 목표비중/입력금액 저장"""
    db = get_db()
    d = request.json or {}
    items = d.get('items', [])  # [{asset_class, target_pct, amount}]
    cur = db.cursor()
    for it in items:
        cls = it.get('asset_class')
        if cls not in AWC_DEFAULT_TARGETS:
            continue
        target_pct = float(it.get('target_pct') or 0)
        amount = int(it.get('amount') or 0)
        cur.execute("""
            INSERT INTO awc_calculator (asset_class, target_pct, amount, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (asset_class)
            DO UPDATE SET target_pct = EXCLUDED.target_pct, amount = EXCLUDED.amount, updated_at = NOW()
        """, (cls, target_pct, amount))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/invest-plans', methods=['GET', 'POST'])
def api_invest_plans():
    db = get_db()
    if request.method == 'GET':
        stock_id = request.args.get('stock_id')
        etf_id   = request.args.get('etf_id')
        cur = db.cursor()
        where = ""
        params = []
        if stock_id:
            where = "WHERE p.stock_id = %s"
            params = [stock_id]
        elif etf_id:
            where = "WHERE p.etf_id = %s"
            params = [etf_id]
        cur.execute(f"""
            SELECT p.*,
                   s.name AS stock_name, s.ticker AS stock_ticker,
                   e.name AS etf_name,   e.ticker AS etf_ticker,
                   s.current_price AS stock_current_price,
                   e.current_price AS etf_current_price
            FROM invest_plans p
            LEFT JOIN stocks s ON p.stock_id = s.id
            LEFT JOIN etf    e ON p.etf_id   = e.id
            {where}
            ORDER BY p.created_at DESC
        """, params)
        rows = cur.fetchall(); cur.close()

        result = []
        for row in rows:
            r = dict(row)
            cur = db.cursor()
            cur.execute("""
                SELECT * FROM invest_plan_steps
                WHERE plan_id = %s ORDER BY step_no
            """, (row['id'],))
            r['steps'] = rows_to_list(cur.fetchall())
            cur.close()

            # 체결된 차수 수 / 총 차수
            r['executed_count']  = sum(1 for s in r['steps'] if s['is_executed'])
            r['total_steps']     = len(r['steps'])
            r['executed_amount'] = sum(s['executed_amount'] or 0
                                       for s in r['steps'] if s['is_executed'])
            # 현재가
            r['current_price'] = _sf(row['stock_current_price'] or row['etf_current_price'])
            result.append(r)

        db.close()
        return jsonify(result)

    # ── POST: 계획 생성 + steps 자동 계산 ──
    d = request.json or {}
    target_price = float(d.get('target_price', 0))
    upper_pct    = float(d.get('upper_pct',  0))
    lower_pct    = float(d.get('lower_pct',  20))
    split_count  = int(d.get('split_count',  5))
    total_budget = int(d.get('total_budget', 0))
    strategy     = d.get('strategy', 'inverse_pyramid')
    usd_krw      = float(d['usd_krw']) if d.get('usd_krw') else None
    _preview_only = d.get('_preview_only', False)

    if not target_price or not total_budget:
        db.close()
        return jsonify({'error': '상단 매수가와 총 예산은 필수입니다.'}), 400

    steps_data = _calc_invest_plan_steps(
        target_price, upper_pct, lower_pct,
        split_count, total_budget, strategy, usd_krw, _parse_index_ref(d)
    )

    if _preview_only:
        db.close()
        return jsonify({'ok': True, 'steps': steps_data}), 200

    cur = db.cursor()
    cur.execute("""
        INSERT INTO invest_plans
            (stock_id, etf_id, plan_name, target_price, upper_pct, lower_pct,
             split_count, total_budget, strategy, memo)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (d.get('stock_id') or None, d.get('etf_id') or None,
          d.get('plan_name', ''), target_price, upper_pct, lower_pct,
          split_count, total_budget, strategy, d.get('memo', '')))
    plan_id = cur.fetchone()[0]
    cur.close()

    for step in steps_data:
        cur = db.cursor()
        cur.execute("""
            INSERT INTO invest_plan_steps
                (plan_id, step_no, trigger_price, target_amount, target_shares, weight_pct)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, (plan_id, step['step_no'], step['trigger_price'],
              step['amount'], step['shares'], step['weight_pct']))
        cur.close()

    db.commit(); db.close()
    return jsonify({'ok': True, 'plan_id': plan_id, 'steps': steps_data}), 201


@app.route('/api/invest-plans/<int:plan_id>', methods=['PUT', 'DELETE'])
def api_invest_plan_detail(plan_id):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM invest_plans WHERE id=%s", (plan_id,))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True})

    # PUT: 계획 수정 (steps 재계산)
    d = request.json or {}
    target_price = float(d.get('target_price', 0))
    upper_pct    = float(d.get('upper_pct',  0))
    lower_pct    = float(d.get('lower_pct',  20))
    split_count  = int(d.get('split_count',  5))
    total_budget = int(d.get('total_budget', 0))
    strategy     = d.get('strategy', 'inverse_pyramid')
    usd_krw      = float(d['usd_krw']) if d.get('usd_krw') else None

    if not target_price or not total_budget:
        db.close()
        return jsonify({'error': '상단 매수가와 총 예산은 필수입니다.'}), 400

    steps_data = _calc_invest_plan_steps(
        target_price, upper_pct, lower_pct, split_count, total_budget, strategy, usd_krw,
        _parse_index_ref(d)
    )

    cur = db.cursor()
    cur.execute("""
        UPDATE invest_plans
        SET stock_id=%s, etf_id=%s, plan_name=%s, target_price=%s,
            upper_pct=%s, lower_pct=%s, split_count=%s,
            total_budget=%s, strategy=%s, memo=%s, updated_at=CURRENT_TIMESTAMP
        WHERE id=%s
    """, (d.get('stock_id') or None, d.get('etf_id') or None,
          d.get('plan_name', ''), target_price, upper_pct, lower_pct,
          split_count, total_budget, strategy, d.get('memo', ''), plan_id))
    cur.close()

    # 기존 steps 삭제 후 재생성
    cur = db.cursor()
    cur.execute("DELETE FROM invest_plan_steps WHERE plan_id=%s", (plan_id,))
    cur.close()

    for step in steps_data:
        cur = db.cursor()
        cur.execute("""
            INSERT INTO invest_plan_steps
                (plan_id, step_no, trigger_price, target_amount, target_shares, weight_pct)
            VALUES (%s,%s,%s,%s,%s,%s)
        """, (plan_id, step['step_no'], step['trigger_price'],
              step['amount'], step['shares'], step['weight_pct']))
        cur.close()

    db.commit(); db.close()
    return jsonify({'ok': True, 'steps': steps_data})


@app.route('/api/invest-plans/<int:plan_id>/steps', methods=['GET'])
def api_invest_plan_steps(plan_id):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM invest_plan_steps WHERE plan_id=%s ORDER BY step_no", (plan_id,))
    rows = rows_to_list(cur.fetchall())
    cur.close(); db.close()
    return jsonify(rows)


@app.route('/api/invest-plan-steps/<int:step_id>/trigger', methods=['PATCH'])
def api_invest_plan_step_trigger(step_id):
    """차수별 트리거 가격 수기 수정 (예정 주수는 투자금/새 가격으로 재계산)"""
    d = request.json or {}
    try:
        new_price = float(d.get('trigger_price'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '트리거 가격이 올바르지 않습니다.'}), 400
    if new_price <= 0:
        return jsonify({'ok': False, 'error': '트리거 가격은 0보다 커야 합니다.'}), 400
    usd_krw = float(d['usd_krw']) if d.get('usd_krw') else None  # 해외 종목: 투자금(원)->USD 환산용

    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT target_amount FROM invest_plan_steps WHERE id=%s", (step_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); db.close()
        return jsonify({'ok': False, 'error': '차수를 찾을 수 없습니다.'}), 404
    amount = float(row['target_amount'] or 0)
    idx_ref = _parse_index_ref(d)
    if idx_ref:   # 지수 모드: 지수 -> ETF 가격 환산
        etf_price = _lev_etf_price(new_price, idx_ref)
        shares = round(amount / etf_price, 4) if etf_price else 0
    else:
        krw_price = new_price * usd_krw if usd_krw and usd_krw > 1 else new_price
        shares = round(amount / krw_price, 4)
    cur.execute("UPDATE invest_plan_steps SET trigger_price=%s, target_shares=%s WHERE id=%s",
                (new_price, shares, step_id))
    cur.close(); db.commit(); db.close()
    return jsonify({'ok': True, 'trigger_price': new_price, 'target_shares': shares})


@app.route('/api/index-levels', methods=['GET'])
def api_index_levels():
    """레버리지 ETF 표시용 기초지수 현재값 (KOSPI, KOSDAQ150). 조회 실패 시 해당 값은 null."""
    out = {'KOSPI': None, 'KOSDAQ150': None}
    if not HAS_YFINANCE:
        return jsonify(out)
    for key, sym in (('KOSPI', '^KS11'), ('KOSDAQ150', '^KQ150')):
        try:
            h = yf.Ticker(sym).history(period='5d')
            out[key] = round(float(h['Close'].dropna().iloc[-1]), 2) if len(h) else None
        except Exception as e:
            print(f'[index] {sym} error: {e}', file=sys.stderr)
            out[key] = None
    return jsonify(out)


@app.route('/api/invest-plan-steps/<int:step_id>/execute', methods=['POST'])
def api_invest_plan_step_execute(step_id):
    """특정 차수 매수 체결 기록"""
    try:
        d = request.json or {}
        db = get_db()
        cur = db.cursor()
        cur.execute("""
            UPDATE invest_plan_steps
            SET is_executed=TRUE,
                executed_at=%s, executed_price=%s,
                executed_shares=%s, executed_amount=%s
            WHERE id=%s
        """, (d.get('executed_at', date.today().isoformat()),
              d.get('executed_price'), d.get('executed_shares'),
              d.get('executed_amount'), step_id))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        print(f"[execute step] {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/invest-plan-steps/<int:step_id>/execute', methods=['DELETE'])
def api_invest_plan_step_unexecute(step_id):
    """체결 기록 취소"""
    try:
        db = get_db()
        cur = db.cursor()
        cur.execute("""
            UPDATE invest_plan_steps
            SET is_executed=FALSE, executed_at=NULL,
                executed_price=NULL, executed_shares=NULL, executed_amount=NULL
            WHERE id=%s
        """, (step_id,))
        cur.close(); db.commit(); db.close()
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        print(f"[unexecute step] {e}\n{traceback.format_exc()}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/split-buy-plans', methods=['GET', 'POST'])
def api_split_buy_plans():
    if request.method == 'GET':
        return jsonify(_get_split_buy_plans_cached())

    db = get_db()

    # POST
    data = request.json
    name = data.get('name')
    ticker = data.get('ticker')
    total_budget = int(data.get('total_budget', 0))
    ath = float(data.get('ath', 0))
    current_price = data.get('current_price')
    if current_price is not None and current_price != '':
        current_price = float(current_price)
    else:
        current_price = None
    drop_from  = float(data.get('drop_from', 30))
    drop_to    = float(data.get('drop_to', 70))
    step_count = int(data.get('step_count', 5))

    if current_price and current_price > 0 and ath <= 0:
        ath = current_price
    if not name or ath <= 0:
        db.close()
        return jsonify({'error': '종목명과 현재가(또는 ATH) 중 하나는 필수입니다.'}), 400

    cur = db.cursor()
    cur.execute(
        "INSERT INTO split_buy_plans (name, ticker, total_budget, ath, current_price, drop_from, drop_to, step_count) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (name, ticker, total_budget, ath, current_price, drop_from, drop_to, step_count)
    )
    plan_id = cur.fetchone()['id']

    # steps가 요청에 있으면 저장, 없으면 범위 기반 균등 분배
    steps = data.get('steps')
    if steps:
        for s in steps:
            cur.execute(
                "INSERT INTO split_buy_plan_steps (plan_id, step_number, drawdown_pct, ratio) VALUES (%s, %s, %s, %s)",
                (plan_id, int(s.get('step_number')), float(s.get('drawdown_pct')), float(s.get('ratio')))
            )
    else:
        n = max(1, step_count)
        ratio = round(100.0 / n, 6)
        for i in range(n):
            if n == 1:
                drop = drop_from
            else:
                drop = drop_from + (drop_to - drop_from) * i / (n - 1)
            cur.execute(
                "INSERT INTO split_buy_plan_steps (plan_id, step_number, drawdown_pct, ratio) VALUES (%s, %s, %s, %s)",
                (plan_id, i + 1, round(drop, 2), ratio)
            )

    db.commit()
    cur.close()
    db.close()
    return jsonify({'ok': True, 'id': plan_id}), 201


@app.route('/api/split-buy-plans/<int:rid>', methods=['PUT', 'DELETE'])
def api_split_buy_plan_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        name = data.get('name')
        ticker = data.get('ticker')
        total_budget = int(data.get('total_budget', 0))
        ath = float(data.get('ath', 0))
        current_price = data.get('current_price')
        if current_price is not None and current_price != '':
            current_price = float(current_price)
        else:
            current_price = None

        drop_from  = float(data.get('drop_from', 30))
        drop_to    = float(data.get('drop_to', 70))
        step_count = int(data.get('step_count', 5))

        if not name or ath <= 0:
            db.close()
            return jsonify({'error': '종목명과 최고가(ATH)는 필수 입력 사항입니다.'}), 400

        cur = db.cursor()
        cur.execute(
            "UPDATE split_buy_plans SET name=%s, ticker=%s, total_budget=%s, ath=%s, current_price=%s, drop_from=%s, drop_to=%s, step_count=%s WHERE id=%s",
            (name, ticker, total_budget, ath, current_price, drop_from, drop_to, step_count, rid)
        )
        db.commit()
        cur.close()
        db.close()
        return jsonify({'ok': True})

    # DELETE
    cur = db.cursor()
    cur.execute("DELETE FROM split_buy_plans WHERE id = %s", (rid,))
    db.commit()
    cur.close()
    db.close()
    return jsonify({'ok': True})


@cache.memoize(timeout=180)
def _get_split_buy_plan_steps_cached(pid):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM split_buy_plan_steps WHERE plan_id = %s ORDER BY step_number ASC", (pid,))
    rows = cur.fetchall()
    cur.close()
    db.close()
    return rows_to_list(rows)

@app.route('/api/split-buy-plans/<int:pid>/steps', methods=['GET', 'POST'])
def api_split_buy_plan_steps(pid):
    if request.method == 'GET':
        return jsonify(_get_split_buy_plan_steps_cached(pid))

    db = get_db()

    # POST
    steps = request.json
    if not isinstance(steps, list):
        db.close()
        return jsonify({'error': '데이터가 리스트 형식이 아닙니다.'}), 400

    cur = db.cursor()
    # 기존 steps 삭제 후 재생성
    cur.execute("DELETE FROM split_buy_plan_steps WHERE plan_id = %s", (pid,))
    for s in steps:
        cur.execute(
            "INSERT INTO split_buy_plan_steps (plan_id, step_number, drawdown_pct, ratio) VALUES (%s, %s, %s, %s)",
            (pid, int(s.get('step_number')), float(s.get('drawdown_pct')), float(s.get('ratio')))
        )
    db.commit()
    cur.close()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/split-buy-plans/<int:pid>/tx', methods=['GET', 'POST'])
def api_split_buy_plan_tx(pid):
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM split_buy_transactions WHERE plan_id = %s ORDER BY tx_date ASC, id ASC", (pid,))
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    # POST
    data = request.json
    tx_type = data.get('tx_type')
    step_number = data.get('step_number')
    if step_number is not None and step_number != '':
        step_number = int(step_number)
    else:
        step_number = None
    price = float(data.get('price', 0))
    quantity = float(data.get('quantity', 0))
    tx_date = data.get('tx_date')
    memo = data.get('memo')

    if tx_type not in ['buy', 'sell'] or price <= 0 or quantity <= 0 or not tx_date:
        db.close()
        return jsonify({'error': '올바르지 않은 거래 데이터입니다.'}), 400

    cur = db.cursor()
    cur.execute(
        "INSERT INTO split_buy_transactions (plan_id, tx_type, step_number, price, quantity, tx_date, memo) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (pid, tx_type, step_number, price, quantity, tx_date, memo)
    )
    tx_id = cur.fetchone()['id']
    db.commit()
    cur.close()
    db.close()
    return jsonify({'ok': True, 'id': tx_id}), 201


@app.route('/api/split-buy-plans/<int:pid>/tx/<int:tx_id>', methods=['DELETE'])
def api_split_buy_plan_tx_delete(pid, tx_id):
    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM split_buy_transactions WHERE plan_id = %s AND id = %s", (pid, tx_id))
    db.commit()
    cur.close()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/split-buy-plans/<int:pid>/refresh', methods=['POST'])
def api_split_buy_plan_refresh(pid):
    """현재가 및 역대 최고가(ATH)를 자동으로 조회하여 업데이트"""
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT ticker, name FROM split_buy_plans WHERE id = %s", (pid,))
    plan = cur.fetchone()
    if not plan:
        cur.close(); db.close()
        return jsonify({'error': '계획을 찾을 수 없습니다.'}), 404

    ticker = (plan['ticker'] or '').strip()
    if not ticker:
        cur.close(); db.close()
        return jsonify({'error': '티커가 없어 가격을 조회할 수 없습니다.'}), 400

    # ── 현재가 조회 (기존 price-update와 동일한 소스) ──
    current_price = None
    try:
        current_price = _fetch_stock_price(ticker)
    except Exception as e:
        print(f'[refresh] price error {ticker}: {e}', file=sys.stderr)

    # ── 역사상 최고가(ATH) 조회 — Yahoo Finance 전체 이력 월봉 최대 고가 ──
    ath = _fetch_all_time_high(ticker)

    # ── DB 업데이트 ──
    if current_price or ath:
        fields, vals = [], []
        if current_price:
            fields.append("current_price=%s"); vals.append(current_price)
        if ath:
            fields.append("ath=%s"); vals.append(ath)
        vals.append(pid)
        cur.execute(f"UPDATE split_buy_plans SET {', '.join(fields)} WHERE id=%s", vals)
        db.commit()

    cur.close(); db.close()
    return jsonify({
        'ok': True,
        'current_price': current_price,
        'ath': ath,
        'price_ok': current_price is not None,
        'ath_ok': ath is not None,
    })


@app.route('/api/split-buy-plans/<int:pid>/linked-tx', methods=['GET', 'POST'])
def api_split_buy_plan_linked_tx(pid):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT ticker FROM split_buy_plans WHERE id = %s", (pid,))
    plan = cur.fetchone()
    if not plan:
        cur.close(); db.close()
        return jsonify({'error': 'Plan not found'}), 404
    ticker = (plan['ticker'] or '').strip()

    if request.method == 'GET':
        if not ticker:
            cur.close(); db.close()
            return jsonify([])
        cur.execute("""
            SELECT t.id, t.tx_date::text AS tx_date, t.tx_type,
                   CAST(t.price AS float) AS price,
                   CAST(t.quantity AS float) AS quantity,
                   CAST(COALESCE(t.fee, 0) AS float) AS fee,
                   t.memo, 'stock' AS source, s.id AS source_id
            FROM stock_tx t
            JOIN stocks s ON t.stock_id = s.id
            WHERE UPPER(s.ticker) = UPPER(%s)
        """, (ticker,))
        stock_txs = rows_to_list(cur.fetchall())
        cur.execute("""
            SELECT t.id, t.tx_date::text AS tx_date, t.tx_type,
                   CAST(t.price AS float) AS price,
                   CAST(t.quantity AS float) AS quantity,
                   CAST(COALESCE(t.fee, 0) AS float) AS fee,
                   t.memo, 'etf' AS source, e.id AS source_id
            FROM etf_tx t
            JOIN etf e ON t.etf_id = e.id
            WHERE UPPER(e.ticker) = UPPER(%s)
        """, (ticker,))
        etf_txs = rows_to_list(cur.fetchall())
        cur.close(); db.close()
        all_txs = sorted(stock_txs + etf_txs, key=lambda x: (x.get('tx_date') or '', x.get('id', 0)))
        return jsonify(all_txs)

    # POST — add transaction directly to stock_tx or etf_tx
    data = request.json
    tx_type  = data.get('tx_type')
    price    = float(data.get('price', 0))
    quantity = float(data.get('quantity', 0))
    tx_date  = data.get('tx_date')
    memo     = data.get('memo')
    fee      = float(data.get('fee', 0))

    if tx_type not in ['buy', 'sell'] or price <= 0 or quantity <= 0 or not tx_date:
        cur.close(); db.close()
        return jsonify({'error': '올바르지 않은 거래 데이터입니다.'}), 400
    if not ticker:
        cur.close(); db.close()
        return jsonify({'error': '이 계획에 티커가 설정되지 않았습니다.'}), 400

    # 계좌는 필수: 예수금이 계좌별로 움직인다
    account_id, _op, aerr = _parse_tx_account(cur, data)
    if aerr:
        cur.close(); db.close()
        return jsonify({'error': aerr}), 400

    # stocks 테이블 먼저 확인
    cur.execute("SELECT id, name, ticker FROM stocks WHERE UPPER(ticker) = UPPER(%s) LIMIT 1", (ticker,))
    stock = cur.fetchone()
    if stock:
        ex = get_current_exchange_rate() if is_foreign_ticker(stock['ticker']) else 1.0
        settle, serr = _resolve_settle(stock['ticker'], data, False)
        if serr:
            cur.close(); db.close()
            return jsonify({'error': serr}), 400
        cur.execute(
            "INSERT INTO stock_tx (stock_id, tx_date, tx_type, price, quantity, fee, memo, exchange_rate, account_id, settle_currency) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (stock['id'], tx_date, tx_type, price, quantity, fee, memo, ex, account_id, settle)
        )
        new_id = cur.fetchone()['id']
        sname = f"{stock['name']}({stock['ticker']})" if stock.get('ticker') else stock['name']
        used = _record_trade_cash(cur, 'stock_tx', new_id, account_id, False, tx_type, stock['ticker'],
                                  price, quantity, fee, ex, settle, tx_date, f"{sname} {'매수' if tx_type == 'buy' else '매도'}")
        cur.close()
        _ensure_and_sync_deposit_row(db)
        out = {'ok': True, 'id': new_id, 'source': 'stock'}
        warn = _trade_cash_warning(db, account_id, used, tx_type)
        if warn:
            out['warning'] = warn
        notice = _trade_fx_notice(db, 'stock_tx', new_id)
        if notice:
            out['notice'] = notice
        db.close()
        return jsonify(out), 201

    # ETF 테이블 확인
    cur.execute("SELECT id, name, ticker FROM etf WHERE UPPER(ticker) = UPPER(%s) LIMIT 1", (ticker,))
    etf = cur.fetchone()
    if etf:
        ex = get_current_exchange_rate() if is_foreign_ticker(etf['ticker']) else 1.0
        settle, serr = _resolve_settle(etf['ticker'], data, False)
        if serr:
            cur.close(); db.close()
            return jsonify({'error': serr}), 400
        cur.execute(
            "INSERT INTO etf_tx (etf_id, tx_date, tx_type, price, quantity, fee, memo, exchange_rate, account_id, settle_currency) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (etf['id'], tx_date, tx_type, price, quantity, fee, memo, ex, account_id, settle)
        )
        new_id = cur.fetchone()['id']
        ename = f"{etf['name']}({etf['ticker']})" if etf.get('ticker') else etf['name']
        used = _record_trade_cash(cur, 'etf_tx', new_id, account_id, False, tx_type, etf['ticker'],
                                  price, quantity, fee, ex, settle, tx_date, f"{ename} ETF {'매수' if tx_type == 'buy' else '매도'}")
        cur.close()
        _ensure_and_sync_deposit_row(db)
        out = {'ok': True, 'id': new_id, 'source': 'etf'}
        warn = _trade_cash_warning(db, account_id, used, tx_type)
        if warn:
            out['warning'] = warn
        notice = _trade_fx_notice(db, 'etf_tx', new_id)
        if notice:
            out['notice'] = notice
        db.close()
        return jsonify(out), 201

    cur.close(); db.close()
    return jsonify({'error': f'티커 {ticker}에 해당하는 종목이 없습니다. 주식 또는 ETF 탭에서 먼저 종목을 추가해주세요.'}), 400


@app.route('/api/split-buy-plans/<int:pid>/linked-tx/<string:source>/<int:tx_id>', methods=['DELETE'])
def api_split_buy_plan_linked_tx_delete(pid, source, tx_id):
    db = get_db()
    cur = db.cursor()
    if source == 'stock':
        _remove_cash_adj(cur, 'stock_tx', tx_id)
        cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('stock_tx','stock_tx_fx') AND ref_id=%s", (tx_id,))
        cur.execute("DELETE FROM stock_tx WHERE id = %s", (tx_id,))
    elif source == 'etf':
        _remove_cash_adj(cur, 'etf_tx', tx_id)
        cur.execute("DELETE FROM account_cash_tx WHERE ref_type IN ('etf_tx','etf_tx_fx') AND ref_id=%s", (tx_id,))
        cur.execute("DELETE FROM etf_tx WHERE id = %s", (tx_id,))
    else:
        cur.close(); db.close()
        return jsonify({'error': 'Invalid source'}), 400
    cur.close()
    _ensure_and_sync_deposit_row(db)
    db.close()
    return jsonify({'ok': True})



# ── API: 현재가 업데이트 ─────────────────────────────────────
import time

def _is_krx_ticker(ticker: str) -> bool:
    """KRX 종목으로 판단: 앞 4자리 숫자 + 뒤 2자리 숫자/영문 (6자리).
    신규 ETF 코드(0085P0, 0064K0 등 영문 포함)도 국내 종목이다."""
    return bool(re.match(r'^[0-9]{4}[0-9A-Z]{2}$', (ticker or '').upper()))


def _fetch_price_and_52w_high(ticker: str) -> tuple:
    """Yahoo Finance API 한 번 호출로 현재가 + 52주 최고가 동시 조회.
    국내 종목은 .KS → .KQ 순으로 시도. 반환: (current_price, high_52w) — 실패 시 None"""
    ticker = (ticker or '').strip()
    if not ticker:
        return None, None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    syms = ([ticker + s for s in ['.KS', '.KQ']] if _is_krx_ticker(ticker) else [ticker])
    for sym in syms:
        try:
            res = http_req.get(
                f'https://query2.finance.yahoo.com/v8/finance/chart/{sym}',
                params={'interval': '1d', 'range': '5d'},
                headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', 'Accept': 'application/json'},
                timeout=8
            )
            if not res.ok:
                continue
            result = res.json().get('chart', {}).get('result', [])
            if not result:
                continue
            meta = result[0].get('meta', {})
            price = meta.get('regularMarketPrice')
            high52 = meta.get('fiftyTwoWeekHigh')
            if price:
                return float(price), (float(high52) if high52 else None)
        except Exception as e:
            print(f'[price_high] yf error {sym}: {e}', file=sys.stderr)
    return None, None


import sys

def _fetch_all_time_high(ticker: str) -> float | None:
    """Yahoo Finance 전체 이력 월봉으로 역사상 최고가(ATH) 조회."""
    ticker = (ticker or '').strip()
    if not ticker:
        return None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    time.sleep(0.5)  # rate limit 방지
    syms = ([ticker + s for s in ['.KS', '.KQ']] if _is_krx_ticker(ticker) else [ticker])
    for sym in syms:
        try:
            res = http_req.get(
                f'https://query2.finance.yahoo.com/v8/finance/chart/{sym}',
                params={'interval': '1mo', 'range': 'max'},
                headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', 'Accept': 'application/json'},
                timeout=15
            )
            if not res.ok:
                continue
            result = res.json().get('chart', {}).get('result', [])
            if not result:
                continue
            highs = result[0].get('indicators', {}).get('quote', [{}])[0].get('high', [])
            highs = [h for h in highs if h is not None and not (isinstance(h, float) and math.isnan(h))]
            if highs:
                return float(max(highs))
        except Exception as e:
            print(f'[ath] yf error {sym}: {e}', file=sys.stderr)
    return None


def _fetch_alphavantage_price(ticker: str) -> float | None:
    """Alpha Vantage API로 현재가 조회 (env: ALPHAVANTAGE_API_KEY 필요)"""
    ticker = (ticker or '').strip()
    if not ticker:
        return None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    api_key = os.environ.get('ALPHAVANTAGE_API_KEY', '').strip()
    if not api_key:
        return None
    # 국내 6자리 → .KS 접미사
    av_sym = (ticker + '.KSC') if _is_krx_ticker(ticker) else ticker
    try:
        res = http_req.get(
            'https://www.alphavantage.co/query',
            params={'function': 'GLOBAL_QUOTE', 'symbol': av_sym, 'apikey': api_key},
            timeout=10
        )
        if not res.ok:
            print(f'[price] alphavantage HTTP {res.status_code} for {av_sym}', file=sys.stderr)
            return None
        data = res.json().get('Global Quote', {})
        price_str = data.get('05. price', '')
        if price_str:
            return float(price_str)
        print(f'[price] alphavantage no price for {av_sym}: {res.text[:200]}', file=sys.stderr)
    except Exception as e:
        print(f'[price] alphavantage error {ticker}: {e}', file=sys.stderr)
    return None


def _fetch_stooq_price(ticker: str, diag=None) -> float | None:
    """Stooq CSV 피드로 주식 현재가(종가) 조회. 미국 종목은 'spcx.us' 처럼 .us 를 붙여야 조회된다."""
    ticker = (ticker or '').strip()
    if not ticker:
        return None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    try:
        stooq_sym = (ticker + '.kr') if _is_krx_ticker(ticker) else (ticker.lower() + '.us')   # 미국 종목은 spcx.us 형식
        res = http_req.get(
            f'https://stooq.com/q/l/?s={stooq_sym}&f=sd2t2ohlcv&h&e=csv',
            timeout=8,
            headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
        )
        print(f'[price] stooq {stooq_sym}: status={res.status_code} body={res.text[:100]}', file=sys.stderr)
        if not res.ok:
            _diag_add(diag, f'HTTP {res.status_code}')
            return None
        lines = [line.strip() for line in res.text.strip().split('\n') if line.strip()]
        if len(lines) < 2:
            _diag_add(diag, '응답이 비어 있음')
            return None
        headers = [h.strip().lower() for h in lines[0].split(',')]
        parts = [p.strip() for p in lines[1].split(',')]
        if 'close' in headers:
            idx = headers.index('close')
            if idx < len(parts):
                close = parts[idx]
                if close and close not in ('N/D', '0', ''):
                    _diag_add(diag, f'성공 {close}')
                    return float(close)
        _diag_add(diag, f'{stooq_sym}: 가격 없음(N/D)')
    except Exception as e:
        print(f'[price] stooq error {ticker}: {e}', file=sys.stderr)
        _diag_add(diag, f'오류 {type(e).__name__}: {e}')
    return None


_PRICE_UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'


def _diag_add(diag, msg):
    """진단용 기록(리스트)이 주어졌을 때만 한 줄 추가한다."""
    if diag is not None:
        diag.append(msg)


def _fetch_yf_direct_price(ticker: str, diag=None) -> float | None:
    """Yahoo Finance v8 API 직접 호출 (regularMarketPrice 또는 Close 종가 반영).
    query2 → query1 두 호스트를 번갈아 시도하고, 클라우드 서버에서 흔한 429(요청 과다)/5xx 는 잠깐 쉬었다가 재시도한다."""
    ticker = (ticker or '').strip()
    if not ticker:
        return None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    yf_sym = (ticker + '.KS') if _is_krx_ticker(ticker) else ticker
    time.sleep(0.5)  # rate limit 방지
    for attempt in range(2):
        for host in ('query2', 'query1'):
            try:
                res = http_req.get(
                    f'https://{host}.finance.yahoo.com/v8/finance/chart/{yf_sym}',
                    params={'interval': '1d', 'range': '5d'},
                    headers={'User-Agent': _PRICE_UA, 'Accept': 'application/json'},
                    timeout=8
                )
            except Exception as e:
                print(f'[price] yf_direct error {yf_sym} ({host}): {e}', file=sys.stderr)
                _diag_add(diag, f'{host}: 연결 오류 {type(e).__name__}')
                continue
            print(f'[price] yf_direct {yf_sym} ({host}): status={res.status_code} body={res.text[:100]}', file=sys.stderr)
            if res.status_code == 429 or res.status_code >= 500:
                _diag_add(diag, f'{host}: HTTP {res.status_code} (요청 과다/서버 오류)')
                continue
            if not res.ok:
                _diag_add(diag, f'{host}: HTTP {res.status_code} {res.text[:80]}')
                continue
            try:
                result = res.json().get('chart', {}).get('result', [])
            except Exception:
                _diag_add(diag, f'{host}: 응답을 해석하지 못함')
                continue
            if result:
                market_price = result[0].get('meta', {}).get('regularMarketPrice')
                if market_price is not None:
                    _diag_add(diag, f'{host}: 성공 {market_price}')
                    return float(market_price)
                closes = result[0].get('indicators', {}).get('quote', [{}])[0].get('close', [])
                closes = [c for c in closes if c is not None and not (isinstance(c, float) and math.isnan(c))]
                if closes:
                    _diag_add(diag, f'{host}: 성공(종가) {closes[-1]}')
                    return float(closes[-1])
            _diag_add(diag, f'{host}: 응답은 왔지만 가격이 없음 (티커가 없거나 거래 이력이 없음)')
        if attempt == 0:
            time.sleep(1.5)
    return None


def _fetch_nasdaq_price(ticker: str, diag=None) -> float | None:
    """나스닥 공식 시세 API (api.nasdaq.com). 최근 상장한 종목(예: SPCX)처럼 다른 곳에서 안 잡힐 때의 보조 조회처.
    주식(stocks) → ETF(etf) 순으로 시도하고, 응답의 primaryData.lastSalePrice(예: '$135.00')를 숫자로 바꾼다."""
    ticker = (ticker or '').strip().upper()
    if not ticker or _is_krx_ticker(ticker):
        return None
    for assetclass in ('stocks', 'etf'):
        try:
            res = http_req.get(
                f'https://api.nasdaq.com/api/quote/{ticker}/info',
                params={'assetclass': assetclass},
                headers={'User-Agent': _PRICE_UA, 'Accept': 'application/json, text/plain, */*',
                         'Origin': 'https://www.nasdaq.com', 'Referer': 'https://www.nasdaq.com/'},
                timeout=8
            )
            print(f'[price] nasdaq {ticker} ({assetclass}): status={res.status_code}', file=sys.stderr)
            if not res.ok:
                _diag_add(diag, f'{assetclass}: HTTP {res.status_code}')
                continue
            data = (res.json() or {}).get('data') or {}
            raw = (data.get('primaryData') or {}).get('lastSalePrice') or ''
            num = re.sub(r'[^0-9.\-]', '', str(raw))
            if num:
                val = float(num)
                if val > 0:
                    _diag_add(diag, f'{assetclass}: 성공 {val}')
                    return val
            _diag_add(diag, f'{assetclass}: 가격 없음')
        except Exception as e:
            print(f'[price] nasdaq error {ticker}: {e}', file=sys.stderr)
            _diag_add(diag, f'{assetclass}: 오류 {type(e).__name__}')
    return None


def _fetch_yfinance_lib_price(ticker: str, diag=None) -> float | None:
    """yfinance 라이브러리로 최근 5일 종가 조회 (설치돼 있을 때만)"""
    if not HAS_YFINANCE:
        _diag_add(diag, 'yfinance 라이브러리 없음')
        return None
    try:
        hist = yf.Ticker(ticker).history(period="5d")
        if not hist.empty and 'Close' in hist.columns:
            val = float(hist['Close'].iloc[-1])
            if not math.isnan(val):
                _diag_add(diag, f'성공 {val}')
                return val
        _diag_add(diag, '시세 이력이 비어 있음')
    except Exception as e:
        print(f'[price] yfinance error {ticker}: {e}', file=sys.stderr)
        _diag_add(diag, f'오류 {type(e).__name__}: {str(e)[:80]}')
    return None


def _fetch_stock_price(ticker: str) -> float | None:
    """pykrx (국내) / Yahoo·yfinance (해외) 우선 시도 후 Stooq → Alpha Vantage → 나스닥 API 순차 시도"""
    price = None
    ticker = (ticker or '').strip()
    if not ticker:
        return None
    if not _is_krx_ticker(ticker):
        ticker = ticker.upper()
    if _is_krx_ticker(ticker):
        # 1순위: pykrx
        if HAS_PYKRX:
            try:
                import datetime
                today_str = datetime.date.today().strftime("%Y%m%d")
                prev_str = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y%m%d")
                df = krx_stock.get_market_ohlcv_by_date(prev_str, today_str, ticker)
                if not df.empty and '종가' in df.columns:
                    return float(df['종가'].iloc[-1])
            except Exception as e:
                print(f'[price] pykrx error {ticker}: {e}', file=sys.stderr)

        # 2순위: 네이버 모바일 주식 API (HTML 스크래핑보다 안정적)
        try:
            res = http_req.get(
                f"https://m.stock.naver.com/api/stock/{ticker}/basic",
                headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', 'Referer': 'https://m.stock.naver.com/'},
                timeout=5
            )
            if res.ok:
                data = res.json()
                price = data.get('closePrice') or data.get('currentPrice')
                if price:
                    return float(str(price).replace(',', ''))
        except Exception as e:
            print(f'[price] naver mobile API error {ticker}: {e}', file=sys.stderr)

        # 3순위: 네이버 금융 시세 API
        try:
            res = http_req.get(
                f"https://polling.finance.naver.com/api/realtime/domestic/stock/{ticker}",
                headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', 'Referer': 'https://finance.naver.com/'},
                timeout=5
            )
            if res.ok:
                data = res.json()
                price = (data.get('datas') or [{}])[0].get('closePrice') or \
                        (data.get('datas') or [{}])[0].get('currentPrice')
                if price:
                    return float(str(price).replace(',', ''))
        except Exception as e:
            print(f'[price] naver polling API error {ticker}: {e}', file=sys.stderr)

        # 4순위: Yahoo Finance KS/KQ 심볼
        try:
            for suffix in ['.KS', '.KQ']:
                sym = ticker + suffix
                res = http_req.get(
                    f'https://query2.finance.yahoo.com/v8/finance/chart/{sym}',
                    params={'interval': '1d', 'range': '5d'},
                    headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'},
                    timeout=5
                )
                if res.ok:
                    result = res.json().get('chart', {}).get('result', [])
                    if result:
                        closes = result[0].get('indicators', {}).get('quote', [{}])[0].get('close', [])
                        closes = [c for c in closes if c is not None]
                        if closes:
                            return float(closes[-1])
        except Exception as e:
            print(f'[price] yahoo KS/KQ error {ticker}: {e}', file=sys.stderr)

    else:
        # 해외 주식/ETF는 대문자로 변환하여 조회 시도
        ticker = ticker.upper()
        price = _fetch_yf_direct_price(ticker)
        if price is not None and not (isinstance(price, float) and math.isnan(price)):
            return price
        price = _fetch_yfinance_lib_price(ticker)
        if price is not None:
            return price

    if price is None or (isinstance(price, float) and math.isnan(price)):
        price = _fetch_stooq_price(ticker)
    if price is None or (isinstance(price, float) and math.isnan(price)):
        price = _fetch_alphavantage_price(ticker)
    if (price is None or (isinstance(price, float) and math.isnan(price))) and not _is_krx_ticker(ticker):
        price = _fetch_nasdaq_price(ticker)       # 최근 상장 종목 등 마지막 보조 조회처
    if price is not None and isinstance(price, float) and (math.isnan(price) or math.isinf(price)):
        return None
    return price



def _fetch_crypto_prices(symbols: list[str]) -> dict[str, float]:
    """업비트(Upbit) API 우선 조회 후, 실패 시 CoinGecko로 KRW 현재가 조회. {symbol_upper: price}"""
    if not symbols:
        return {}
    result = {}

    # 1. 업비트 API 시도 (예: BTC -> KRW-BTC)
    for sym in symbols:
        sym_upper = sym.upper()
        try:
            market = f"KRW-{sym_upper}"
            res = http_req.get(f"https://api.upbit.com/v1/ticker?markets={market}", timeout=5, headers={'User-Agent': 'Mozilla/5.0'})
            if res.ok:
                data = res.json()
                if data and isinstance(data, list) and len(data) > 0:
                    trade_price = data[0].get('trade_price')
                    if trade_price:
                        result[sym_upper] = float(trade_price)
                        continue
        except Exception as e:
            print(f'[price] upbit error {sym}: {e}', file=sys.stderr)

    # 2. 업비트에서 조회 실패한 심볼에 대해 CoinGecko 시도
    remaining = [sym for sym in symbols if sym.upper() not in result]
    for sym in remaining:
        sym_upper = sym.upper()
        try:
            # /search 로 심볼 → coin id 획득 (전체 목록 다운로드 대신)
            search_res = http_req.get(
                'https://api.coingecko.com/api/v3/search',
                params={'query': sym},
                timeout=8
            )
            if not search_res.ok:
                continue
            coins = search_res.json().get('coins', [])
            coin_id = None
            for coin in coins:
                if coin.get('symbol', '').upper() == sym_upper:
                    coin_id = coin['id']
                    break
            if not coin_id:
                continue

            price_res = http_req.get(
                'https://api.coingecko.com/api/v3/simple/price',
                params={'ids': coin_id, 'vs_currencies': 'krw'},
                timeout=8
            )
            if not price_res.ok:
                continue
            p = price_res.json().get(coin_id, {}).get('krw')
            if p:
                result[sym_upper] = float(p)
        except Exception:
            continue
    return result


import threading

_price_update_status = {"is_updating": False, "last_result": None, "progress": {"done": 0, "total": 0, "current": ""}}
_price_update_lock = threading.Lock()


def _set_price_progress(total=None, current=None, done_inc=0):
    """가격 갱신 진행 상황(전체/완료/현재 종목)을 갱신한다. /api/price-update/status 가 그대로 돌려준다."""
    with _price_update_lock:
        p = _price_update_status.setdefault('progress', {'done': 0, 'total': 0, 'current': ''})
        if total is not None:
            p['total'] = total
        if current is not None:
            p['current'] = current
        p['done'] += done_inc

def _bg_price_update():
    global _price_update_status
    with _price_update_lock:
        _price_update_status["is_updating"] = True
        _price_update_status["progress"] = {"done": 0, "total": 0, "current": ""}

    try:
        results = _run_price_update_logic()
        with _price_update_lock:
            _price_update_status["last_result"] = results
            # 가격 업데이트가 완료되었으므로 캐시를 무효화합니다.
            _clear_summary_cache()
    except Exception as e:
        import traceback
        with _price_update_lock:
            _price_update_status["last_result"] = {
                "stocks": [], "etf": [], "crypto": [], "split_plans": [],
                "errors": [f"백그라운드 스레드 예외: {str(e)}", traceback.format_exc()]
            }
    finally:
        with _price_update_lock:
            _price_update_status["is_updating"] = False

def _run_price_update_logic():
    import traceback
    db = get_db()
    results = {'stocks': [], 'etf': [], 'crypto': [], 'errors': []}

    try:
        # ── 주식 ──
        cur = db.cursor()
        cur.execute("SELECT id, name, ticker, COALESCE(ath,0) as ath FROM stocks WHERE ticker IS NOT NULL AND ticker != ''")
        stock_rows = cur.fetchall()
        cur.close()

        # 화면이 "12/30 업데이트 중"처럼 진행 상황을 보여줄 수 있게 전체 종목 수를 먼저 센다
        cur = db.cursor()
        cur.execute("SELECT COUNT(*) AS n FROM etf WHERE ticker IS NOT NULL AND ticker != ''")
        etf_total = cur.fetchone()['n']
        cur.close()
        _set_price_progress(total=len(stock_rows) + etf_total)

        for row in stock_rows:
            sid, name, ticker, existing_ath = row['id'], row['name'], row['ticker'], row['ath']
            _set_price_progress(current=f"{name}({ticker})")
            try:
                price = _fetch_stock_price(ticker)
            except Exception as e:
                price = None
                results['errors'].append(f"주식 [{name}({ticker})]: {e}")
            if price:
                new_ath = max(existing_ath or 0, price)
                if not existing_ath:
                    fetched = _fetch_all_time_high(ticker)
                    if fetched:
                        new_ath = fetched
                cur = db.cursor()
                cur.execute("UPDATE stocks SET current_price=%s, ath=%s WHERE id=%s", (price, new_ath, sid))
                cur.close()
                results['stocks'].append({'id': sid, 'name': name, 'ticker': ticker, 'price': price, 'ok': True})
                _set_price_progress(done_inc=1)
            else:
                if not any(f"주식 [{name}({ticker})]" in e for e in results['errors']):
                    results['errors'].append(f"주식 [{name}({ticker})]: 가격 조회 실패")
                results['stocks'].append({'id': sid, 'name': name, 'ticker': ticker, 'price': None, 'ok': False})
                _set_price_progress(done_inc=1)

        # ── ETF ──
        cur = db.cursor()
        cur.execute("SELECT id, name, ticker, COALESCE(ath,0) as ath FROM etf WHERE ticker IS NOT NULL AND ticker != ''")
        etf_rows = cur.fetchall()
        cur.close()

        for row in etf_rows:
            eid, name, ticker, existing_ath = row['id'], row['name'], row['ticker'], row['ath']
            _set_price_progress(current=f"{name}({ticker})")
            try:
                price = _fetch_stock_price(ticker)
            except Exception as e:
                price = None
                results['errors'].append(f"ETF [{name}({ticker})]: {e}")
            if price:
                new_ath = max(existing_ath or 0, price)
                if not existing_ath:
                    fetched = _fetch_all_time_high(ticker)
                    if fetched:
                        new_ath = fetched
                cur = db.cursor()
                cur.execute("UPDATE etf SET current_price=%s, ath=%s WHERE id=%s", (price, new_ath, eid))
                cur.close()
                results['etf'].append({'id': eid, 'name': name, 'ticker': ticker, 'price': price, 'ok': True})
                _set_price_progress(done_inc=1)
            else:
                if not any(f"ETF [{name}({ticker})]" in e for e in results['errors']):
                    results['errors'].append(f"ETF [{name}({ticker})]: 가격 조회 실패")
                results['etf'].append({'id': eid, 'name': name, 'ticker': ticker, 'price': None, 'ok': False})
                _set_price_progress(done_inc=1)

        # ── 코인 ──
        cur = db.cursor()
        cur.execute("SELECT id, name, symbol FROM crypto WHERE symbol IS NOT NULL AND symbol != ''")
        crypto_rows = cur.fetchall()
        cur.close()

        if crypto_rows:
            symbols = [row['symbol'] for row in crypto_rows]
            try:
                cg_prices = _fetch_crypto_prices(symbols)
            except Exception as e:
                cg_prices = {}
                results['errors'].append(f"코인 가격 조회 오류: {e}")

            for row in crypto_rows:
                cid, name, symbol = row['id'], row['name'], row['symbol']
                price = cg_prices.get(symbol.upper())
                if price:
                    cur = db.cursor()
                    cur.execute("UPDATE crypto SET current_price = %s WHERE id = %s", (price, cid))
                    cur.close()
                    results['crypto'].append({'id': cid, 'name': name, 'symbol': symbol, 'price': price, 'ok': True})
                else:
                    results['errors'].append(f"코인 [{name}({symbol})]: 가격 조회 실패")
                    results['crypto'].append({'id': cid, 'name': name, 'symbol': symbol, 'price': None, 'ok': False})

        # ── 분할매수 계획 종목 ──
        cur = db.cursor()
        cur.execute("SELECT id, name, ticker FROM split_buy_plans WHERE ticker IS NOT NULL AND ticker != ''")
        plan_rows = cur.fetchall()
        cur.close()

        results['split_plans'] = []
        for row in plan_rows:
            pid, name, ticker = row['id'], row['name'], row['ticker']
            try:
                price = _fetch_stock_price(ticker)
            except Exception as e:
                price = None
                results['errors'].append(f"분할매수 계획 [{name}({ticker})]: {e}")
            if price:
                cur = db.cursor()
                cur.execute("UPDATE split_buy_plans SET current_price = %s WHERE id = %s", (price, pid))
                cur.close()
                results['split_plans'].append({'id': pid, 'name': name, 'ticker': ticker, 'price': price, 'ok': True})
            else:
                if not any(f"분할매수 계획 [{name}({ticker})]" in e for e in results['errors']):
                    results['errors'].append(f"분할매수 계획 [{name}({ticker})]: 가격 조회 실패")
                results['split_plans'].append({'id': pid, 'name': name, 'ticker': ticker, 'price': None, 'ok': False})

        # ── 연금 (종목으로 직접 입력한 항목) ──
        cur = db.cursor()
        cur.execute(
            "SELECT id, name, ticker, quantity, buy_price FROM pension "
            "WHERE entry_type = 'stock' AND ticker IS NOT NULL AND ticker != ''"
        )
        pension_rows = cur.fetchall()
        cur.close()

        results['pension'] = []
        for row in pension_rows:
            pid, name, ticker, qty, buy_price = row['id'], row['name'], row['ticker'], _sf(row['quantity']), _sf(row['buy_price'])
            try:
                price = _fetch_stock_price(ticker)
            except Exception as e:
                price = None
                results['errors'].append(f"연금 [{name}({ticker})]: {e}")
            if price:
                accumulated = round(qty * price)
                return_rate = round((price - buy_price) / buy_price * 100, 2) if buy_price > 0 else 0
                cur = db.cursor()
                cur.execute(
                    "UPDATE pension SET current_price=%s, accumulated=%s, return_rate=%s WHERE id=%s",
                    (price, accumulated, return_rate, pid)
                )
                cur.close()
                results['pension'].append({'id': pid, 'name': name, 'ticker': ticker, 'price': price, 'ok': True})
            else:
                if not any(f"연금 [{name}({ticker})]" in e for e in results['errors']):
                    results['errors'].append(f"연금 [{name}({ticker})]: 가격 조회 실패")
                results['pension'].append({'id': pid, 'name': name, 'ticker': ticker, 'price': None, 'ok': False})

        # ── 현금(달러 계좌) 환율 재계산 ──
        try:
            _refresh_usd_cash_amounts(db)
        except Exception as e:
            results['errors'].append(f"현금 환율 갱신 오류: {e}")

        db.commit()
    except Exception as e:
        results['errors'].append(f"서버 오류: {traceback.format_exc()}")
    finally:
        db.close()

    return results

@app.route('/api/price-update', methods=['POST'])
def api_price_update():
    """등록된 모든 종목(주식/ETF/코인)의 현재가를 외부 API로 백그라운드 스레드에서 조회 후 DB 업데이트"""
    global _price_update_status
    
    with _price_update_lock:
        if _price_update_status["is_updating"]:
            return jsonify({"ok": True, "status": "already_updating"})
            
    t = threading.Thread(target=_bg_price_update)
    t.start()
    return jsonify({"ok": True, "status": "started"})

@app.route('/api/price-update/status', methods=['GET'])
def api_price_update_status():
    """백그라운드 현재가 업데이트의 진행 상태 조회"""
    global _price_update_status
    with _price_update_lock:
        return jsonify(_price_update_status)


@app.route('/api/price-test')
def api_price_test():
    """주식 가격 소스별 진단 (예: /api/price-test?ticker=SPCX, 국내는 ?ticker=005930)
    - sources : 각 조회처가 돌려준 원본 응답(HTTP 상태 + 앞부분)
    - lookup  : 앱이 실제 쓰는 조회 경로별 성공/실패 이유 (Yahoo 재시도·yfinance·Stooq·나스닥 API)
    - final_price : 앱이 최종적으로 얻는 현재가 (None 이면 모든 경로 실패)
    아무것도 저장하지 않는다."""
    ticker = (request.args.get('ticker', '005930') or '').strip()
    ticker = ticker if _is_krx_ticker(ticker) else ticker.upper()
    av_key = os.environ.get('ALPHAVANTAGE_API_KEY', '')
    result = {'ticker': ticker, 'av_key_set': bool(av_key), 'sources': {}, 'lookup': []}

    # 1. Alpha Vantage
    try:
        av_sym = (ticker + '.KSC') if _is_krx_ticker(ticker) else ticker
        r = http_req.get('https://www.alphavantage.co/query',
            params={'function': 'GLOBAL_QUOTE', 'symbol': av_sym, 'apikey': av_key or 'demo'},
            timeout=10)
        result['sources']['alphavantage'] = {'status': r.status_code, 'body': r.text[:300]}
    except Exception as e:
        result['sources']['alphavantage'] = {'error': str(e)}

    # 2. Stooq (미국 종목은 .us)
    try:
        stooq_sym = (ticker + '.kr') if _is_krx_ticker(ticker) else (ticker.lower() + '.us')
        r = http_req.get(f'https://stooq.com/q/l/?s={stooq_sym}&f=sd2t2ohlcv&h&e=csv',
            timeout=8, headers={'User-Agent': 'Mozilla/5.0'})
        result['sources']['stooq'] = {'symbol': stooq_sym, 'status': r.status_code, 'body': r.text[:300]}
    except Exception as e:
        result['sources']['stooq'] = {'error': str(e)}

    # 3. Yahoo Finance 직접 (query2 / query1)
    for host in ('query2', 'query1'):
        try:
            yf_sym = (ticker + '.KS') if _is_krx_ticker(ticker) else ticker
            r = http_req.get(f'https://{host}.finance.yahoo.com/v8/finance/chart/{yf_sym}',
                params={'interval': '1d', 'range': '5d'},
                headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'},
                timeout=8)
            result['sources'][f'yahoo_{host}'] = {'status': r.status_code, 'body': r.text[:300]}
        except Exception as e:
            result['sources'][f'yahoo_{host}'] = {'error': str(e)}

    # 4. 앱이 실제 쓰는 조회 경로별 결과 (왜 실패했는지 한 줄씩)
    def run(name, fn):
        diag = []
        try:
            price = fn(diag)
        except Exception as e:
            price, diag = None, diag + [f'예외 {type(e).__name__}: {e}']
        result['lookup'].append({'source': name, 'price': price, 'ok': price is not None, 'detail': diag})
    if not _is_krx_ticker(ticker):
        run('yahoo 직접(query2→query1, 재시도)', lambda d: _fetch_yf_direct_price(ticker, d))
        run('yfinance 라이브러리', lambda d: _fetch_yfinance_lib_price(ticker, d))
        run('stooq(.us)', lambda d: _fetch_stooq_price(ticker, d))
        run('나스닥 공식 API', lambda d: _fetch_nasdaq_price(ticker, d))
    else:
        run('stooq(.kr)', lambda d: _fetch_stooq_price(ticker, d))
    result['final_price'] = _fetch_stock_price(ticker)
    return jsonify(result)


# ── API: USD/KRW 환율 ────────────────────────────────────────
_exchange_rate_cache = {'rate': 1380.0, 'last_updated': 0}

def get_current_exchange_rate():
    import time
    now = time.time()
    # 1시간 동안 캐시 유지
    if now - _exchange_rate_cache['last_updated'] < 3600:
        return _exchange_rate_cache['rate']

    try:
        r = http_req.get(
            'https://query2.finance.yahoo.com/v8/finance/chart/USDKRW=X',
            params={'interval': '1d', 'range': '5d'},
            headers={'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36', 'Accept': 'application/json'},
            timeout=8
        )
        if r.ok:
            result = r.json().get('chart', {}).get('result', [])
            if result:
                closes = result[0].get('indicators', {}).get('quote', [{}])[0].get('close', [])
                closes = [c for c in closes if c is not None]
                rate = None
                if closes:
                    rate = round(closes[-1], 2)
                else:
                    meta_price = result[0].get('meta', {}).get('regularMarketPrice')
                    if meta_price:
                        rate = round(meta_price, 2)
                if rate:
                    _exchange_rate_cache['rate'] = rate
                    _exchange_rate_cache['last_updated'] = now
                    return rate
    except Exception:
        pass

    # 보조 API (exchangerate.host) — Yahoo 실패 시 시도
    try:
        r2 = http_req.get('https://open.er-api.com/v6/latest/USD', timeout=8)
        if r2.ok:
            krw = r2.json().get('rates', {}).get('KRW')
            if krw:
                rate = round(krw, 2)
                _exchange_rate_cache['rate'] = rate
                _exchange_rate_cache['last_updated'] = now
                return rate
    except Exception:
        pass

    # 모두 실패 시 캐시 수명을 살짝 늘려(5분) 잦은 재시도 방지
    _exchange_rate_cache['last_updated'] = now - 3300
    return _exchange_rate_cache['rate']

def is_foreign_ticker(ticker):
    return bool(ticker) and not _is_krx_ticker(str(ticker))

# crypto.buy_date 는 DATE 가 아니라 TEXT 컬럼이라 빈 문자열이나 형식이 다른 값이
# 섞일 수 있다. CASE 로 'YYYY-MM-DD' 형식을 먼저 확인한 뒤에만 날짜로 변환해,
# 잘못된 값 하나 때문에 조회 전체가 500 으로 실패하지 않도록 한다.
# (CASE 는 조건에 맞는 가지만 평가하므로 형식이 맞는 행에서만 캐스팅이 일어난다)
_CRYPTO_BUY_DT_SQL = """
        SELECT CASE WHEN buy_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                    THEN LEFT(buy_date, 10)::date END AS buy_dt,
               buy_price, quantity
        FROM crypto
"""


def _sf(v):
    """NaN/Inf/None 을 0.0으로 안전 변환."""
    try:
        f = float(v) if v is not None else 0.0
        return 0.0 if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return 0.0


def _override_val(v):
    """
    보유수량/평균단가 '강제 지정값'(override) 컬럼을 해석한다.

    반환값
      - None  : 지정값 없음 → 거래내역 기반 자동 계산값을 그대로 사용
      - float : 사용자가 강제로 넣은 값 (음수는 0으로 보정)

    NULL·빈 문자열·NaN·Inf 같은 비정상 값은 모두 None(자동 계산)으로 처리해서
    잘못된 값이 평가액 계산에 섞이지 않도록 방어한다.
    """
    if v is None or v == '':
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return max(0.0, f)


def _row_get(row, key, default=None):
    """dict / psycopg2 DictRow 모두에서 안전하게 키를 꺼낸다 (없으면 default)."""
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _eff_position(qty_calc, avg_calc, row):
    """
    (자동계산 수량, 자동계산 평단가) + override 컬럼을 받아
    실제로 화면/집계에 쓸 (수량, 평단가)를 돌려주는 공통 함수.

    강제값이 있으면 그 값은 "저장한 시점의 잔고"를 뜻하므로,
    그 이후에 입력된 거래분(row['post_anchor_qty'])을 더하고 빼서 현재 수량을 만든다.
    집계 쿼리에서 post_anchor_qty 를 뽑지 않았으면 0으로 간주해 강제값을 그대로 쓴다.

    row 는 qty_override / avg_price_override 키를 가진 dict 또는 DB row.
    이 함수를 모든 집계 지점에서 함께 사용해야 투자관리·대시보드·테크트리의
    평가액이 서로 어긋나지 않는다.
    """
    qty_ov = _override_val(_row_get(row, 'qty_override'))
    avg_ov = _override_val(_row_get(row, 'avg_price_override'))
    if qty_ov is not None:
        qty = max(0.0, qty_ov + _sf(_row_get(row, 'post_anchor_qty', 0)))
    else:
        qty = _sf(qty_calc)

    if avg_ov is None:
        avg = _sf(avg_calc)
    else:
        # 강제 평단가를 정한 뒤 추가 매수가 있었다면 가중평균으로 섞는다.
        # (매도는 평단가를 바꾸지 않으므로 매수분만 본다)
        # 집계용 근사치이며, 정확한 순차 계산은 상세 API 의 _walk_positions 가 한다.
        base_qty = qty_ov if qty_ov is not None else _sf(qty_calc)
        pb_qty = _sf(_row_get(row, 'post_anchor_buy_qty', 0))
        pb_amt = _sf(_row_get(row, 'post_anchor_buy_amt', 0))
        denom = base_qty + pb_qty
        avg = (base_qty * avg_ov + pb_amt) / denom if denom > 0 else avg_ov
    return qty, avg, (qty_ov is not None), (avg_ov is not None)


def _override_set_clause(data, tx_table, tx_col, item_id):
    """
    PUT 본문(data)에 qty_override / avg_price_override 키가 들어있을 때만
    UPDATE 문 뒤에 붙일 SET 절과 파라미터를 만들어 준다.

      - 키가 없으면        → 기존 값 그대로 유지(부분 수정 안전)
      - 값이 빈값/None 이면 → NULL 저장 = 자동 계산으로 복귀
      - 숫자면             → 그 값으로 강제 고정

    강제값을 새로 저장할 때는 기준점(override_anchor_tx_id)도 "지금 시점의
    최신 거래 id"로 함께 갱신한다. 강제값은 '지금 이 순간의 잔고' 선언이므로,
    이미 입력돼 있던 거래는 그 안에 포함된 것으로 보고 이후 거래만 반영한다.

    컬럼명·테이블명은 호출부에서 넘기는 고정 문자열이라 SQL 인젝션 위험이 없다.
    """
    keys = [k for k in ('qty_override', 'avg_price_override') if k in data]
    if not keys:
        return '', []

    clause, params = '', []
    vals = {}
    for key in keys:
        vals[key] = _override_val(data.get(key))
        clause += f", {key}=%s"
        params.append(vals[key])

    if any(v is not None for v in vals.values()):
        # 강제값이 살아있음 → 기준점을 현재 최신 거래로 갱신
        clause += f", override_anchor_tx_id=(SELECT COALESCE(MAX(id),0) FROM {tx_table} WHERE {tx_col}=%s)"
        params.append(item_id)
    elif len(keys) == 2:
        # 수량·평단가 모두 해제 → 기준점도 없앤다 (완전한 자동 계산 복귀)
        clause += ", override_anchor_tx_id=NULL"
    return clause, params


def _position_with_overrides(row, qty_calc, txs):
    """
    거래내역 전체를 들고 있는 상세 API(/api/stocks, /api/etf)용 포지션 계산.

    강제 지정값이 있으면 기준점(anchor)에서 포지션을 그 값으로 덮어쓰고 이후 거래를
    순차 적용한다. 매수가 들어오면 평단가가 가중평균으로 계속 갱신되고, 매도 수익은
    그 평단가 대비로 계산된다.

    반환: (수량, 평단가, 실현손익합, 수량이 강제값 기반인지, 평단가가 강제값 기반인지)
    """
    seed = _override_seed(row)
    pnl_map, wqty, wavg = _walk_positions_by_account(txs, seed)
    realized = sum(pnl_map.values())
    qty_forced = seed is not None and seed[0] is not None
    avg_forced = seed is not None and seed[1] is not None
    # 강제 수량이 없는 종목은 대시보드와 동일한 SQL 기준 수량을 그대로 쓴다
    qty = wqty if qty_forced else _sf(qty_calc)
    return qty, wavg, realized, qty_forced, avg_forced


def _held_qty_now(db, item_id, table, tx_table, tx_col, exclude_id=None):
    """
    지금 이 종목의 '실제 보유수량'.
    강제 지정값이 있으면 그 값 + 기준점 이후 거래분을, 없으면 거래내역 전체를 센다.
    exclude_id 를 주면 그 거래 한 건은 없는 셈 치고 계산한다(거래 수정 검증용).
    """
    cur = db.cursor()
    cur.execute(f"SELECT qty_override, override_anchor_tx_id FROM {table} WHERE id=%s", (item_id,))
    row = cur.fetchone()
    cur.close()
    qty_ov = _override_val(_row_get(row, 'qty_override')) if row else None

    query = f"SELECT tx_type, quantity FROM {tx_table} WHERE {tx_col}=%s"
    params = [item_id]
    if qty_ov is None:
        base = 0.0
    else:
        # 강제값에 이미 반영된 과거 거래는 빼고, 기준점 이후 거래만 더한다
        query += " AND id > %s"
        params.append(int(_sf(_row_get(row, 'override_anchor_tx_id', 0))))
        base = qty_ov
    if exclude_id is not None:
        query += " AND id != %s"
        params.append(exclude_id)
    cur = db.cursor()
    cur.execute(query, params)
    rows = cur.fetchall()
    cur.close()

    qty = base
    for r in rows:
        tq = _sf(r['quantity'])
        if r['tx_type'] in ('buy', '매수'):
            qty += tq
        elif r['tx_type'] in ('sell', '매도'):
            qty -= tq
    return max(0.0, qty)


def _held_qty_in_account(db, item_id, tx_date, tx_table, tx_col, account_id, exclude_id=None):
    """계좌를 지정한 매도의 검증용: 그 거래일 시점까지 '그 계좌'에서 보유한 수량.
    (증권사가 다르면 다른 계좌의 보유분을 팔 수 없다. 수기 강제값은 종목 전체 값이라 여기선 쓰지 않는다)"""
    query = f"SELECT tx_type, quantity FROM {tx_table} WHERE {tx_col}=%s AND account_id=%s AND tx_date <= %s"
    params = [item_id, account_id, tx_date]
    if exclude_id is not None:
        query += " AND id != %s"
        params.append(exclude_id)
    cur = db.cursor()
    cur.execute(query, params)
    rows = cur.fetchall()
    cur.close()
    qty = 0.0
    for r in rows:
        tq = _sf(r['quantity'])
        if r['tx_type'] in ('buy', '매수'):
            qty += tq
        elif r['tx_type'] in ('sell', '매도'):
            qty -= tq
    return qty


def _raw_account_id(data):
    """요청 바디의 account_id 를 int 로(비었거나 잘못되면 None). 상세 검증은 _parse_tx_account 가 한다."""
    try:
        return int(data.get('account_id')) if data.get('account_id') not in (None, '') else None
    except (TypeError, ValueError):
        return None


def _held_qty_for_sell(db, item_id, tx_date, table, tx_table, tx_col, exclude_id=None, account_id=None):
    """
    매도 가능 수량 검증용.

      - 강제 지정값이 없으면  → 기존과 동일하게 '그 거래일 시점까지'의 보유수량
      - 강제 지정값이 있으면  → '지금의 실제 보유수량'(강제값 + 기준점 이후 거래)

    강제값은 날짜가 아니라 '지금 잔고'를 선언한 것이므로, 강제 지정된 종목은
    과거 날짜로 매도를 입력하더라도 현재 잔고 한도 안에서 허용한다.
    """
    if account_id is not None:
        return _held_qty_in_account(db, item_id, tx_date, tx_table, tx_col, account_id, exclude_id=exclude_id)
    cur = db.cursor()
    cur.execute(f"SELECT qty_override FROM {table} WHERE id=%s", (item_id,))
    row = cur.fetchone()
    cur.close()
    if _override_val(_row_get(row, 'qty_override')) is None:
        return _qty_before(db, item_id, tx_date, 'sell', tx_table, tx_col, exclude_id=exclude_id)
    return _held_qty_now(db, item_id, table, tx_table, tx_col, exclude_id=exclude_id)


def _post_anchor_qty_sql(alias, tx_alias='t'):
    """
    집계 쿼리에 끼워 넣을 '기준점 이후 순수량' SELECT 조각.

    강제값 저장 이후에 입력된 거래(id > anchor)만 매수(+)/매도(-) 합산한다.
    강제값이 없는 종목은 이 값을 쓰지 않으므로 계산돼도 무해하다.
    """
    return (f"COALESCE(SUM(CASE WHEN {tx_alias}.id > COALESCE({alias}.override_anchor_tx_id, 0) THEN "
            f"(CASE WHEN {tx_alias}.tx_type IN ('buy','매수') THEN {tx_alias}.quantity "
            f"WHEN {tx_alias}.tx_type IN ('sell','매도') THEN -{tx_alias}.quantity ELSE 0 END) "
            f"ELSE 0 END), 0) AS post_anchor_qty")

def _calc_asset_totals(rows, ex_rate):
    """(val, cost) 계산 공통 로직 — qty 음수 방지(GREATEST 0) + 강제 지정값(override) 반영."""
    val = 0.0; cost = 0.0
    for r in rows:
        qty_calc = max(0.0, _sf(r['buy_qty']) - _sf(r['sell_qty']))
        buy_qty_f = _sf(r['buy_qty'])
        avg_calc = _sf(r['total_buy_amt']) / buy_qty_f if buy_qty_f > 0 else 0.0
        # 투자관리 화면에서 강제 입력한 수량/평단가가 있으면 대시보드 집계에도 동일하게 반영
        qty, avg, _qf, _af = _eff_position(qty_calc, avg_calc, r)
        eval_amt = round(qty * _sf(r['current_price']))
        cost_amt = round(qty * avg)
        mul = ex_rate if is_foreign_ticker(r['ticker']) else 1.0
        val  += eval_amt * mul
        cost += cost_amt * mul
    return float(val), float(cost)

def _fetch_stock_rows(db, exclude_pension=False):
    cur = db.cursor()
    cur.execute("""
        SELECT s.ticker, s.current_price, s.qty_override, s.avg_price_override,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0)
                AND t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS post_anchor_buy_qty,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0)
                AND t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS post_anchor_buy_amt,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0) THEN
                (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                      WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                ELSE 0 END), 0) AS post_anchor_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS total_buy_amt
        FROM stocks s LEFT JOIN stock_tx t ON t.stock_id = s.id {pen_filter}
        GROUP BY s.id
    """.replace('{pen_filter}', _PENSION_TX_FILTER if exclude_pension else ''))
    rows = cur.fetchall(); cur.close()
    return rows

def _fetch_etf_rows(db, exclude_pension=False):
    cur = db.cursor()
    cur.execute("""
        SELECT e.ticker, e.current_price, e.qty_override, e.avg_price_override,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0)
                AND t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS post_anchor_buy_qty,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0)
                AND t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS post_anchor_buy_amt,
            COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0) THEN
                (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                      WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                ELSE 0 END), 0) AS post_anchor_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty,
            COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.price * t.quantity ELSE 0 END), 0) AS total_buy_amt
        FROM etf e LEFT JOIN etf_tx t ON t.etf_id = e.id {pen_filter}
        GROUP BY e.id
    """.replace('{pen_filter}', _PENSION_TX_FILTER if exclude_pension else ''))
    rows = cur.fetchall(); cur.close()
    return rows

# 투자관리 계좌 유형 중 연금(pension) 메뉴로 연동되는 유형. IRP 등을 추가하려면 여기에 넣는다.
PENSION_LINK_TYPES = ('연금저축', 'DC')
# 계좌 유형 → 연금 화면에 표시할 연금 유형
_PENSION_TYPE_BY_ACCT = {'연금저축': '연금저축펀드', 'DC': '퇴직연금(DC)'}
# 연금 연동 계좌의 거래를 주식/ETF 합계에서 빼는 JOIN 조건
_PENSION_TX_FILTER = ("AND (t.account_id IS NULL OR t.account_id NOT IN (SELECT id FROM invest_accounts WHERE acct_type IN ("
                      + ",".join("'%s'" % t for t in PENSION_LINK_TYPES) + ")))")


def _sync_pension_accounts(db):
    """투자관리의 '연금저축' 계좌 평가액을 연금(pension) 표에 자동 반영한다 (계좌당 1행, account_id 로 연결).
    연금 메뉴는 이 행을 읽기 전용으로 보여주고, 총자산 계산은 pension 합계를 그대로 쓰므로
    연금저축 계좌 값이 투자관리와 연금 양쪽에서 중복 입력될 일이 없다.
    계좌 유형이 바뀌거나 계좌가 사라지면 연동 행도 지운다. 실패해도 본 계산은 계속되게 한다."""
    try:
        ex_rate = get_current_exchange_rate()
        pos = _compute_account_positions(db, ex_rate)
        cur = db.cursor()
        cur.execute("SELECT id, name, broker, acct_type FROM invest_accounts WHERE acct_type = ANY(%s)", (list(PENSION_LINK_TYPES),))
        accts = cur.fetchall()
        cur.execute("SELECT id, account_id FROM pension WHERE account_id IS NOT NULL")
        existing = {r['account_id']: r['id'] for r in cur.fetchall()}
        keep = set()
        for a in accts:
            p = pos.get(a['id'], {'eval': 0.0, 'cost': 0.0})
            ev, cost = int(round(p['eval'])), p['cost']
            rate = round((p['eval'] - cost) / cost * 100, 2) if cost > 0 else 0
            keep.add(a['id'])
            if a['id'] in existing:
                cur.execute("UPDATE pension SET pension_type=%s, name=%s, institution=%s, accumulated=%s, "
                            "return_rate=%s, entry_type='account' WHERE id=%s",
                            (_PENSION_TYPE_BY_ACCT[a['acct_type']], a['name'], a['broker'], ev, rate, existing[a['id']]))
            else:
                cur.execute("INSERT INTO pension (pension_type, name, institution, monthly_payment, accumulated, return_rate, memo, entry_type, account_id) "
                            "VALUES (%s, %s, %s, 0, %s, %s, '투자관리 계좌 연동 (수정 불가)', 'account', %s)",
                            (_PENSION_TYPE_BY_ACCT[a['acct_type']], a['name'], a['broker'], ev, rate, a['id']))
        for acc_id, row_id in existing.items():
            if acc_id not in keep:
                cur.execute("DELETE FROM pension WHERE id=%s", (row_id,))
        cur.close()
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"[pension-sync] 실패: {e}")


def get_stocks_etf_totals(db, ex_rate, exclude_pension=False):
    """(stocks_val, stocks_cost, etf_val, etf_cost) — 공통 계산 함수.
    exclude_pension=True: '연금저축' 계좌의 거래를 뺀다. 연금저축 계좌 평가액은 연금(pension) 자산군으로
    따로 잡히므로(_sync_pension_accounts), 총자산·순자산 계산에서는 반드시 True 로 불러 이중 계상을 막는다.
    투자관리 화면 자체의 합산(api_stocks_etf_total, 올해 손익 카드)은 모든 계좌를 보여주므로 기본값(False)."""
    if exclude_pension:
        _sync_pension_accounts(db)      # 연금 합계를 읽기 전에 연동 행을 최신으로 맞춘다
    s_val, s_cost = _calc_asset_totals(_fetch_stock_rows(db, exclude_pension), ex_rate)
    e_val, e_cost = _calc_asset_totals(_fetch_etf_rows(db, exclude_pension), ex_rate)
    return s_val, s_cost, e_val, e_cost

def get_real_estate_value(db):
    """
    부동산 평가가치 합계.
    잔금(최종 납입)이 실제 완료된 매물만 current_price 전액을 반영하고,
    아직 잔금을 치르지 않은 매물은 지금까지 실제 지급한 금액(계약금/중도금 등, actual_date 도달분)만 반영한다.
    결제 일정이 전혀 등록되지 않은 매물(레거시 데이터)은 기존처럼 current_price 전액을 반영한다.
    """
    cur = db.cursor()
    cur.execute("SELECT id, current_price FROM real_estate")
    properties = cur.fetchall()
    total = 0.0
    for prop in properties:
        rid = prop['id']
        price = float(prop['current_price'] or 0)
        cur.execute(
            "SELECT COUNT(*) AS c FROM real_estate_payments WHERE real_estate_id=%s AND direction='buy'",
            (rid,)
        )
        has_plan = cur.fetchone()['c'] > 0
        if not has_plan:
            # 결제 일정이 전혀 등록되지 않은 매물(레거시 데이터)은 기존처럼 current_price 전액을 반영
            total += price
            continue
        cur.execute(
            "SELECT payment_type, amount FROM real_estate_payments "
            "WHERE real_estate_id=%s AND direction='buy' AND actual_date IS NOT NULL AND actual_date::date <= CURRENT_DATE",
            (rid,)
        )
        payments = cur.fetchall()
        final_paid = any(p['payment_type'] == '잔금' for p in payments)
        if final_paid:
            total += price
        else:
            total += sum(float(p['amount'] or 0) for p in payments)
    cur.close()
    return total

# 하위 호환 래퍼 (기존 호출부 유지)
def get_stocks_total_value(db, ex_rate):
    return get_stocks_etf_totals(db, ex_rate, exclude_pension=True)[0]

def get_etf_total_value(db, ex_rate):
    return get_stocks_etf_totals(db, ex_rate, exclude_pension=True)[2]

def get_stocks_total_and_cost(db, ex_rate):
    s_val, s_cost, _, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    return s_val, s_cost

def get_etf_total_and_cost(db, ex_rate):
    _, _, e_val, e_cost = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    return e_val, e_cost

@app.route('/api/exchange-rate')
def api_exchange_rate():
    """Yahoo Finance에서 USD/KRW 환율 조회. 실패 시 1380 반환"""
    return jsonify({'rate': get_current_exchange_rate()})


@app.route('/api/stocks-etf-total')
def api_stocks_etf_total():
    """주식+ETF 합산 평가액 — 대시보드·테크트리와 완전히 동일한 계산 기준."""
    db = get_db()
    ex_rate = get_current_exchange_rate()
    s_val, s_cost, e_val, e_cost = get_stocks_etf_totals(db, ex_rate)
    db.close()
    return jsonify({
        'stocks_val':  int(s_val),
        'etf_val':     int(e_val),
        'combined':    int(s_val + e_val),
        'ex_rate':     ex_rate,
    })


# ── API: 거주지 ──────────────────────────────────────────────
@app.route('/api/residence', methods=['GET', 'POST'])
def api_residence():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM residence ORDER BY id DESC")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO residence (address, deposit, monthly_rent, maintenance, start_date, end_date) VALUES (%s,%s,%s,%s,%s,%s)",
    (data.get('address'), data.get('deposit', 0), data.get('monthly_rent', 0),
    data.get('maintenance', 0), data.get('start_date'), data.get('end_date'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/residence/<int:rid>', methods=['PUT', 'DELETE'])
def api_residence_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE residence SET address=%s, deposit=%s, monthly_rent=%s, maintenance=%s, start_date=%s, end_date=%s WHERE id=%s",
        (data.get('address'), data.get('deposit', 0), data.get('monthly_rent', 0),
        data.get('maintenance', 0), data.get('start_date'), data.get('end_date'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM residence WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 부동산 ──────────────────────────────────────────────
def _re_enrich(db, rows):
    """real_estate 목록에 현재 계약 정보·비용 집계·실수익률 추가"""
    if not rows:
        return []
        
    re_ids = [r['id'] for r in rows]
    
    cur = db.cursor()
    # 부동산별 가장 최근의 계약 가져오기 (PostgreSQL의 DISTINCT ON 사용)
    cur.execute("""
        SELECT DISTINCT ON (real_estate_id)
            real_estate_id, contract_type, deposit, monthly_rent, end_date
        FROM tenant_contracts
        WHERE real_estate_id IN %s
        ORDER BY real_estate_id, end_date DESC, id DESC
    """, (tuple(re_ids),))
    contracts = {r['real_estate_id']: r for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    # 부동산별 취득비용 및 순손익(임대수익 - 기타비용) 합계를 한번에 가져오기
    cur.execute("""
        SELECT real_estate_id,
            COALESCE(SUM(CASE WHEN cost_type='취득비용' THEN amount ELSE 0 END), 0) AS acq_cost,
            COALESCE(SUM(CASE WHEN cost_type='임대수익' THEN amount ELSE -amount END), 0) AS net_extra
        FROM property_costs
        WHERE real_estate_id IN %s
        GROUP BY real_estate_id
    """, (tuple(re_ids),))
    costs = {r['real_estate_id']: r for r in cur.fetchall()}
    cur.close()

    result = []
    for r in rows:
        rid = r['id']
        contract = contracts.get(rid)
        cost = costs.get(rid, {'acq_cost': 0, 'net_extra': 0})

        acq_cost = cost['acq_cost']
        net_extra = cost['net_extra']

        deposit = contract['deposit'] if contract else 0
        purchase = r['purchase_price']
        current  = r['current_price']
        real_inv = int(purchase - deposit + acq_cost)   # 실투자금
        net_gain = int((current - purchase) + net_extra)  # 순손익
        real_roi = round(float(net_gain) / real_inv * 100, 1) if real_inv > 0 else None

        row = dict(r)
        row['contract_type']  = contract['contract_type'] if contract else None
        row['deposit']        = deposit
        row['monthly_rent']   = contract['monthly_rent'] if contract else 0
        row['contract_end']   = contract['end_date'] if contract else None
        row['real_inv']       = real_inv
        row['net_gain']       = net_gain
        row['real_roi']       = real_roi
        result.append(row)
    return result


@app.route('/api/real-estate', methods=['GET', 'POST'])
def api_real_estate():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM real_estate ORDER BY name")
        rows = cur.fetchall()
        cur.close()
        result = _re_enrich(db, rows)
        db.close()
        return jsonify(result)

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO real_estate (name, re_type, purchase_date, purchase_price, current_price, memo) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
    (data.get('name'), data.get('re_type'), data.get('purchase_date'),
    data.get('purchase_price', 0), data.get('current_price', 0), data.get('memo'))
    )
    new_id = cur.fetchone()[0]
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True, 'id': new_id}), 201


@app.route('/api/real-estate/<int:rid>', methods=['PUT', 'DELETE'])
def api_real_estate_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE real_estate SET name=%s, re_type=%s, purchase_date=%s, purchase_price=%s, current_price=%s, memo=%s WHERE id=%s",
        (data.get('name'), data.get('re_type'), data.get('purchase_date'),
        data.get('purchase_price', 0), data.get('current_price', 0), data.get('memo'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM real_estate WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/re-summary')
def api_re_summary():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM real_estate")
    rows = cur.fetchall()
    cur.close()
    enriched = _re_enrich(db, rows)
    db.close()
    total_purchase = int(sum(r['purchase_price'] for r in enriched))
    total_deposit  = int(sum(r['deposit'] for r in enriched))
    total_real_inv = int(sum(r['real_inv'] for r in enriched))
    total_net_gain = int(sum(r['net_gain'] for r in enriched))
    avg_roi = round(float(total_net_gain) / total_real_inv * 100, 1) if total_real_inv > 0 else None
    return jsonify({
        'count': len(enriched),
        'total_purchase': total_purchase,
        'total_deposit': total_deposit,
        'total_real_inv': total_real_inv,
        'total_net_gain': total_net_gain,
        'avg_roi': avg_roi,
    })


@app.route('/api/re-summary-sold')
def api_re_summary_sold():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT real_inv, profit FROM sold_real_estate")
    rows = cur.fetchall()
    cur.execute("SELECT COUNT(*) AS cnt FROM sold_real_estate")
    cnt = cur.fetchone()['cnt']
    cur.close(); db.close()
    data = rows_to_list(rows)
    total_real_inv = int(sum(r.get('real_inv') or 0 for r in data))
    total_profit   = int(sum(r.get('profit')   or 0 for r in data))
    avg_roi = round(float(total_profit) / total_real_inv * 100, 1) if total_real_inv > 0 else None
    return jsonify({
        'count':         cnt,
        'total_real_inv': total_real_inv,
        'total_profit':   total_profit,
        'avg_roi':        avg_roi,
    })


@app.route('/api/re-expiring')
def api_re_expiring():
    """3개월 이내 만료 계약 목록"""
    db = get_db()
    cur = db.cursor()
    cur.execute("""
    SELECT c.*, r.name as re_name
    FROM tenant_contracts c
    JOIN real_estate r ON c.real_estate_id = r.id
    WHERE c.end_date IS NOT NULL
    AND c.end_date >= CURRENT_DATE
    AND c.end_date <= CURRENT_DATE + INTERVAL '3 months'
    ORDER BY c.end_date
    """)
    rows = cur.fetchall()
    cur.close()
    db.close()
    return jsonify(rows_to_list(rows))


@app.route('/api/tenant-contracts', methods=['GET', 'POST'])
def api_tenant_contracts():
    db = get_db()
    if request.method == 'GET':
        rid = request.args.get('real_estate_id')
        cur = db.cursor()
        cur.execute(
        "SELECT * FROM tenant_contracts WHERE real_estate_id=%s ORDER BY end_date DESC", (rid,)
        )
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
    "INSERT INTO tenant_contracts (real_estate_id, contract_type, deposit, monthly_rent, start_date, end_date, memo)"
    " VALUES (%s,%s,%s,%s,%s,%s,%s)",
    (d.get('real_estate_id'), d.get('contract_type'), d.get('deposit', 0),
    d.get('monthly_rent', 0), d.get('start_date'), d.get('end_date'), d.get('memo'))
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/tenant-contracts/<int:rid>', methods=['PUT', 'DELETE'])
def api_tenant_contracts_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM tenant_contracts WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
    "UPDATE tenant_contracts SET contract_type=%s, deposit=%s, monthly_rent=%s, start_date=%s, end_date=%s, memo=%s WHERE id=%s",
    (d.get('contract_type'), d.get('deposit', 0), d.get('monthly_rent', 0),
    d.get('start_date'), d.get('end_date'), d.get('memo'), rid)
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/property-costs', methods=['GET', 'POST'])
def api_property_costs():
    db = get_db()
    if request.method == 'GET':
        rid = request.args.get('real_estate_id')
        cur = db.cursor()
        cur.execute(
        "SELECT * FROM property_costs WHERE real_estate_id=%s ORDER BY date DESC", (rid,)
        )
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
    "INSERT INTO property_costs (real_estate_id, cost_type, name, amount, date, memo) VALUES (%s,%s,%s,%s,%s,%s)",
    (d.get('real_estate_id'), d.get('cost_type'), d.get('name'),
    d.get('amount', 0), d.get('date'), d.get('memo'))
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/property-costs/<int:rid>', methods=['PUT', 'DELETE'])
def api_property_costs_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM property_costs WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
    "UPDATE property_costs SET cost_type=%s, name=%s, amount=%s, date=%s, memo=%s WHERE id=%s",
    (d.get('cost_type'), d.get('name'), d.get('amount', 0),
    d.get('date'), d.get('memo'), rid)
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 앱 설정 ──────────────────────────────────────────────
@app.route('/api/settings/<key>', methods=['GET', 'PUT'])
def api_settings(key):
    db = get_db()
    cur = db.cursor()
    if request.method == 'GET':
        cur.execute("SELECT value FROM app_settings WHERE key=%s", (key,))
        row = cur.fetchone()
        cur.close(); db.close()
        return jsonify({'key': key, 'value': row['value'] if row else None})
    value = (request.json or {}).get('value')
    cur.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s,%s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (key, value)
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/real-estate/<int:rid>/save-sell-schedule', methods=['POST'])
def api_real_estate_save_sell_schedule(rid):
    d = request.json or {}
    db = get_db()
    cur = db.cursor()
    cur.execute(
        "UPDATE real_estate SET sell_date=%s, sell_tax=%s, sell_other_costs=%s, sell_memo=%s WHERE id=%s",
        (d.get('sell_date') or None, int(d.get('sell_tax', 0)), int(d.get('sell_other_costs', 0)), d.get('sell_memo', ''), rid)
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 매도 부동산 ──────────────────────────────────────────
@app.route('/api/real-estate/<int:rid>/sell', methods=['POST'])
def api_real_estate_sell(rid):
    d = request.json or {}
    db = get_db()
    cur = db.cursor()

    cur.execute("SELECT * FROM real_estate WHERE id=%s", (rid,))
    re = cur.fetchone()
    cur.close()
    if not re:
        db.close()
        return jsonify({'error': '부동산을 찾을 수 없습니다'}), 404

    # 취득비용 합계
    cur = db.cursor()
    cur.execute(
        "SELECT COALESCE(SUM(amount),0) as v FROM property_costs "
        "WHERE real_estate_id=%s AND cost_type='취득비용'", (rid,)
    )
    acq_cost = cur.fetchone()['v']
    cur.close()

    # 현재 보증금
    cur = db.cursor()
    cur.execute(
        "SELECT COALESCE(deposit,0) as v FROM tenant_contracts "
        "WHERE real_estate_id=%s ORDER BY end_date DESC LIMIT 1", (rid,)
    )
    row = cur.fetchone()
    cur.close()
    deposit = row['v'] if row else 0

    purchase_price = re['purchase_price']
    sell_price   = int(d.get('sell_price', 0))
    tax          = int(d.get('tax', 0))
    other_costs  = int(d.get('other_costs', 0))
    real_inv     = purchase_price - deposit + acq_cost
    profit       = sell_price - purchase_price - tax - other_costs
    roi          = round(profit / real_inv * 100, 1) if real_inv > 0 else 0.0

    from datetime import date
    cur = db.cursor()
    cur.execute(
        "INSERT INTO sold_real_estate "
        "(name, re_type, purchase_date, purchase_price, real_inv, sell_date, sell_price, tax, other_costs, profit, roi, memo, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (re['name'], re['re_type'], re['purchase_date'], purchase_price, real_inv,
         d.get('sell_date'), sell_price, tax, other_costs, profit, roi,
         d.get('memo'), str(date.today()))
    )
    sold_id = cur.fetchone()['id']
    cur.close()

    cur = db.cursor()
    # 1. 기존 매수/매도 결제 단계 일정을 새로운 sold_real_estate_id에 매핑하고 real_estate_id는 NULL로 분리
    cur.execute(
        "UPDATE real_estate_payments SET sold_real_estate_id = %s, real_estate_id = NULL WHERE real_estate_id = %s",
        (sold_id, rid)
    )

    # 2. 이번 매도 확정 폼에서 넘어온 매도 거래 단계(payments) 저장
    #    (이미 임시 저장돼 통장에 입금됐던 매도 단계는 먼저 되돌리고, 새 단계로 다시 반영한다)
    cur.execute("SELECT id FROM real_estate_payments WHERE sold_real_estate_id = %s AND direction = 'sell'", (sold_id,))
    for _old in cur.fetchall():
        _remove_cash_adj(cur, 're_payment', _old['id'])
    cur.execute("DELETE FROM real_estate_payments WHERE sold_real_estate_id = %s AND direction = 'sell'", (sold_id,))
    payments = d.get('payments', [])
    for p in payments:
        err = _check_payment_deposit(cur, p.get('deposit_id'))
        if err:
            db.rollback(); db.close()
            return jsonify({'error': err}), 400
        cur.execute(
            "INSERT INTO real_estate_payments (sold_real_estate_id, direction, payment_type, scheduled_date, actual_date, amount, memo, deposit_id) "
            "VALUES (%s, 'sell', %s, %s, %s, %s, '', %s) RETURNING id",
            (sold_id, p.get('payment_type'), p.get('scheduled_date') or None, p.get('actual_date') or None,
             p.get('amount', 0), p.get('deposit_id') or None)
        )
        _pid = cur.fetchone()['id']
        _apply_re_payment_cash(cur, _pid, 'sell', p.get('payment_type', ''), p.get('actual_date'),
                               p.get('amount', 0), p.get('deposit_id') or None, re['name'])
    cur.close()

    # 원본 데이터 삭제 (관련 레코드 먼저; real_estate_payments는 분리 완료되어 영향 없음)
    cur = db.cursor()
    cur.execute("DELETE FROM tenant_contracts WHERE real_estate_id=%s", (rid,))
    cur.execute("DELETE FROM property_costs WHERE real_estate_id=%s", (rid,))
    cur.execute("DELETE FROM real_estate WHERE id=%s", (rid,))
    cur.close()

    db.commit(); db.close()
    return jsonify({'ok': True, 'profit': profit, 'roi': roi}), 201


@app.route('/api/sold-real-estate', methods=['GET'])
def api_sold_real_estate():
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT * FROM sold_real_estate ORDER BY sell_date DESC")
    rows = cur.fetchall()
    cur.close(); db.close()
    return jsonify(rows_to_list(rows))


@app.route('/api/sold-real-estate/<int:sid>', methods=['PUT', 'DELETE'])
def api_sold_real_estate_detail(sid):
    db = get_db()
    if request.method == 'PUT':
        d = request.json or {}
        purchase_price = int(d.get('purchase_price', 0))
        real_inv = int(d.get('real_inv', 0))
        sell_price = int(d.get('sell_price', 0))
        tax = int(d.get('tax', 0))
        other_costs = int(d.get('other_costs', 0))
        
        # 차익 및 수익률 자동 재계산 (데이터 일관성 보장)
        profit = sell_price - purchase_price - tax - other_costs
        roi = round(profit / real_inv * 100, 1) if real_inv > 0 else 0.0

        cur = db.cursor()
        cur.execute(
            "UPDATE sold_real_estate SET name=%s, re_type=%s, purchase_date=%s, purchase_price=%s, real_inv=%s, "
            "sell_date=%s, sell_price=%s, tax=%s, other_costs=%s, profit=%s, roi=%s, memo=%s, lease_memo=%s WHERE id=%s",
            (d.get('name'), d.get('re_type'), d.get('purchase_date'), purchase_price, real_inv,
             d.get('sell_date'), sell_price, tax, other_costs, profit, roi, d.get('memo'), d.get('lease_memo'), sid)
        )
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})

    cur = db.cursor()
    cur.execute("DELETE FROM sold_real_estate WHERE id=%s", (sid,))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 부동산 거래 단계 (계약금/중도금/잔금) ────────────────────
@app.route('/api/real-estate-payments', methods=['GET', 'POST'])
def api_re_payments():
    db = get_db()
    if request.method == 'GET':
        rid = request.args.get('real_estate_id')
        sid = request.args.get('sold_real_estate_id')
        cur = db.cursor()
        if rid:
            cur.execute(
                "SELECT p.*, d.name AS deposit_name FROM real_estate_payments p "
                "LEFT JOIN cash_deposits d ON d.id = p.deposit_id "
                "WHERE p.real_estate_id=%s ORDER BY p.scheduled_date, p.id",
                (rid,)
            )
        elif sid:
            cur.execute(
                "SELECT p.*, d.name AS deposit_name FROM real_estate_payments p "
                "LEFT JOIN cash_deposits d ON d.id = p.deposit_id "
                "WHERE p.sold_real_estate_id=%s ORDER BY p.scheduled_date, p.id",
                (sid,)
            )
        else:
            cur.execute(
                "SELECT p.*, r.name AS re_name FROM real_estate_payments p "
                "LEFT JOIN real_estate r ON p.real_estate_id=r.id "
                "ORDER BY p.scheduled_date, p.id"
            )
        rows = cur.fetchall()
        cur.close(); db.close()
        return jsonify(rows_to_list(rows))

    d = request.json
    cur = db.cursor()
    err = _check_payment_deposit(cur, d.get('deposit_id'))
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400
    cur.execute(
        "INSERT INTO real_estate_payments (real_estate_id, direction, payment_type, scheduled_date, actual_date, amount, memo, deposit_id) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (d.get('real_estate_id'), d.get('direction'), d.get('payment_type'),
         d.get('scheduled_date') or None, d.get('actual_date') or None,
         d.get('amount', 0), d.get('memo'), d.get('deposit_id') or None)
    )
    new_id = cur.fetchone()[0]

    # 매수일정 잔금일에 취득일 자동 등록
    if d.get('direction') == 'buy' and d.get('payment_type') == '잔금' and d.get('actual_date'):
        cur.execute(
            "UPDATE real_estate SET purchase_date = %s WHERE id = %s",
            (d.get('actual_date'), d.get('real_estate_id'))
        )

    # 실지급(매수)/실수령(매도) → 선택한 통장 잔액에 자동 반영
    rname = '부동산'
    if d.get('real_estate_id'):
        cur.execute("SELECT name FROM real_estate WHERE id=%s", (d.get('real_estate_id'),))
        r = cur.fetchone()
        rname = r['name'] if r else '부동산'
    _apply_re_payment_cash(cur, new_id, d.get('direction'), d.get('payment_type', ''), d.get('actual_date'),
                           d.get('amount', 0), d.get('deposit_id') or None, rname)

    cur.close()
    db.commit(); db.close()
    return jsonify({'id': new_id}), 201


@app.route('/api/real-estate-payments/<int:pid>', methods=['PUT', 'DELETE'])
def api_re_payment_detail(pid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        _remove_cash_adj(cur, 're_payment', pid)
        cur.execute("DELETE FROM real_estate_payments WHERE id=%s", (pid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})

    d = request.json
    cur = db.cursor()
    err = _check_payment_deposit(cur, d.get('deposit_id'))
    if err:
        cur.close(); db.close()
        return jsonify({'error': err}), 400
    cur.execute(
        "UPDATE real_estate_payments SET direction=%s, payment_type=%s, scheduled_date=%s, "
        "actual_date=%s, amount=%s, memo=%s, deposit_id=%s WHERE id=%s",
        (d.get('direction'), d.get('payment_type'),
         d.get('scheduled_date') or None, d.get('actual_date') or None,
         d.get('amount', 0), d.get('memo'), d.get('deposit_id') or None, pid)
    )

    # 매수일정 잔금일에 취득일 자동 등록
    if d.get('direction') == 'buy' and d.get('payment_type') == '잔금' and d.get('actual_date'):
        cur.execute("SELECT real_estate_id FROM real_estate_payments WHERE id=%s", (pid,))
        row = cur.fetchone()
        if row and row[0]:
            cur.execute(
                "UPDATE real_estate SET purchase_date = %s WHERE id = %s",
                (d.get('actual_date'), row[0])
            )

    # 실지급(매수)/실수령(매도) → 선택한 통장 잔액 자동 반영 갱신
    cur.execute(
        "SELECT r.name FROM real_estate_payments p "
        "LEFT JOIN real_estate r ON r.id=p.real_estate_id WHERE p.id=%s", (pid,)
    )
    row = cur.fetchone()
    rname = row['name'] if row and row.get('name') else '부동산'
    _apply_re_payment_cash(cur, pid, d.get('direction'), d.get('payment_type', ''), d.get('actual_date'),
                           d.get('amount', 0), d.get('deposit_id') or None, rname)

    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/real-estate-payments/active')
def api_re_payments_active():
    """진행 중인 거래 단계 요약 (대시보드용)"""
    db = get_db()
    cur = db.cursor()
    # 아직 완료되지 않은 거래 단계가 있는 부동산 목록
    cur.execute("""
        SELECT p.*, r.name AS re_name, r.current_price
        FROM real_estate_payments p
        LEFT JOIN real_estate r ON p.real_estate_id = r.id
        WHERE p.real_estate_id IS NOT NULL
        ORDER BY p.real_estate_id, p.scheduled_date, p.id
    """)
    rows = cur.fetchall()
    cur.close(); db.close()
    return jsonify(rows_to_list(rows))


# ── API: 대출 ────────────────────────────────────────────────
@app.route('/api/loans', methods=['GET', 'POST'])
def api_loans():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM loans ORDER BY name")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO loans (name, institution, principal, remaining, monthly_payment, interest_rate, loan_date, end_date, memo) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
    (data.get('name'), data.get('institution'), data.get('principal', 0),
    data.get('remaining', 0), data.get('monthly_payment', 0),
    data.get('interest_rate', 0), data.get('loan_date'), data.get('end_date'), data.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/loans/<int:rid>', methods=['PUT', 'DELETE'])
def api_loans_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE loans SET name=%s, institution=%s, principal=%s, remaining=%s, monthly_payment=%s, interest_rate=%s, loan_date=%s, end_date=%s, memo=%s WHERE id=%s",
        (data.get('name'), data.get('institution'), data.get('principal', 0),
        data.get('remaining', 0), data.get('monthly_payment', 0),
        data.get('interest_rate', 0), data.get('loan_date'), data.get('end_date'), data.get('memo'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM loans WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


_PENSION_MANUAL_BLOCK_MSG = ("연금저축펀드는 여기서 직접 입력하지 않습니다. 투자관리 > 계좌 관리에서 "
                             "계좌 유형을 '연금저축'으로 등록하고 종목을 입력하면 자동 연동됩니다.")


def _pension_fields(data):
    """연금 저장 데이터 정리: entry_type='stock'이면 수량*현재가로 누적액/수익률을 자동 계산."""
    entry_type = data.get('entry_type') or 'cash'
    if entry_type == 'stock':
        ticker        = (data.get('ticker') or '').strip() or None
        quantity      = _sf(data.get('quantity', 0))
        buy_price     = _sf(data.get('buy_price', 0))
        current_price = _sf(data.get('current_price', 0))
        accumulated   = round(quantity * current_price)
        return_rate   = round((current_price - buy_price) / buy_price * 100, 2) if buy_price > 0 else 0
    else:
        entry_type    = 'cash'
        ticker        = None
        quantity      = 0
        buy_price     = 0
        current_price = 0
        accumulated   = data.get('accumulated', 0)
        return_rate   = data.get('return_rate', 0)
    return entry_type, ticker, quantity, buy_price, current_price, accumulated, return_rate


# ── API: 연금 ────────────────────────────────────────────────
@app.route('/api/pension', methods=['GET', 'POST'])
def api_pension():
    db = get_db()
    if request.method == 'GET':
        _sync_pension_accounts(db)          # 투자관리 연금저축 계좌 값을 먼저 반영
        cur = db.cursor()
        cur.execute("SELECT * FROM pension ORDER BY pension_type, name")
        rows = rows_to_list(cur.fetchall())
        cur.close()
        # 연동 행에는 그 계좌에서 보유 중인 종목 세부내역을 함께 내려준다 (연금 화면이 보여주는 용도, 합계에는 포함하지 않음)
        if any(r.get('account_id') for r in rows):
            ex = get_current_exchange_rate()
            pos = _compute_account_positions(db, ex)
            cash = get_account_cash_map(db)       # 계좌 예수금(원화/달러) — 화면에 비중을 보여주기 위한 값이며 연금 누적액에는 더하지 않는다
            for r in rows:
                if r.get('account_id'):
                    items = (pos.get(r['account_id']) or {}).get('items', [])
                    r['holdings'] = sorted(items, key=lambda x: -x['eval_amount'])
                    c = cash.get(r['account_id'], {'krw': 0.0, 'usd': 0.0})
                    r['cash_krw'] = round(c['krw'])
                    r['cash_usd'] = round(c['usd'], 4)
                    r['cash_total'] = round(c['krw'] + c['usd'] * ex)      # 원화 환산 예수금
        db.close()
        return jsonify(rows)

    data = request.json
    if data.get('pension_type') == '연금저축펀드':
        db.close()
        return jsonify({'error': _PENSION_MANUAL_BLOCK_MSG}), 400
    entry_type, ticker, quantity, buy_price, current_price, accumulated, return_rate = _pension_fields(data)
    cur = db.cursor()
    cur.execute(
    "INSERT INTO pension (pension_type, name, institution, monthly_payment, accumulated, return_rate, memo, entry_type, ticker, quantity, buy_price, current_price) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
    (data.get('pension_type'), data.get('name'), data.get('institution'),
    data.get('monthly_payment', 0), accumulated, return_rate, data.get('memo'),
    entry_type, ticker, quantity, buy_price, current_price)
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/pension/cleanup-duplicates', methods=['POST'])
def api_pension_cleanup_duplicates():
    """예전에 연금 화면에 직접 입력해 둔 '연금저축펀드' 종목 행을 정리한다.
    연금저축 계좌의 종목은 이제 투자관리 계좌에서 자동으로 가져오므로(계좌 연동 행) 같은 종목이 두 번 합산되는 중복이 된다.
    현금(entry_type='cash') 행은 계좌 예수금과 같은 돈인지 알 수 없어 건드리지 않는다."""
    if (request.json or {}).get('confirm') != '정리':
        return jsonify({'error': "확인 문구 '정리'를 보내야 실행됩니다."}), 400
    db = get_db()
    cur = db.cursor()
    cur.execute("""SELECT id, name, accumulated FROM pension
                   WHERE pension_type='연금저축펀드' AND account_id IS NULL AND entry_type='stock'""")
    rows = [{'id': r['id'], 'name': r['name'], 'accumulated': int(r['accumulated'] or 0)} for r in cur.fetchall()]
    if rows:
        cur.execute("DELETE FROM pension WHERE id = ANY(%s)", ([r['id'] for r in rows],))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True, 'deleted': rows})


@app.route('/api/pension/<int:rid>', methods=['PUT', 'DELETE'])
def api_pension_detail(rid):
    db = get_db()
    # 투자관리 계좌와 연동된 행은 여기서 수정/삭제할 수 없다 (계좌 쪽에서 바꾸면 자동 반영)
    cur = db.cursor()
    cur.execute("SELECT account_id FROM pension WHERE id=%s", (rid,))
    row = cur.fetchone()
    cur.close()
    if row and row['account_id'] is not None:
        db.close()
        return jsonify({'error': '투자관리 계좌와 자동 연동된 행입니다. 투자관리 메뉴에서 수정하세요.'}), 400
    if request.method == 'PUT':
        data = request.json
        if data.get('pension_type') == '연금저축펀드':
            db.close()
            return jsonify({'error': _PENSION_MANUAL_BLOCK_MSG}), 400
        entry_type, ticker, quantity, buy_price, current_price, accumulated, return_rate = _pension_fields(data)
        cur = db.cursor()
        cur.execute(
        "UPDATE pension SET pension_type=%s, name=%s, institution=%s, monthly_payment=%s, accumulated=%s, return_rate=%s, memo=%s, "
        "entry_type=%s, ticker=%s, quantity=%s, buy_price=%s, current_price=%s WHERE id=%s",
        (data.get('pension_type'), data.get('name'), data.get('institution'),
        data.get('monthly_payment', 0), accumulated, return_rate, data.get('memo'),
        entry_type, ticker, quantity, buy_price, current_price, rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM pension WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 목표저축 ────────────────────────────────────────────
@app.route('/api/goals', methods=['GET', 'POST'])
def api_goals():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM goals WHERE name != '자본주의테크트리' ORDER BY target_date")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    cur = db.cursor()
    cur.execute(
    "INSERT INTO goals (name, target_amount, current_amount, monthly_saving, target_date, memo) VALUES (%s,%s,%s,%s,%s,%s)",
    (data.get('name'), data.get('target_amount', 0), data.get('current_amount', 0),
    data.get('monthly_saving', 0), data.get('target_date'), data.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/goals/<int:rid>', methods=['PUT', 'DELETE'])
def api_goals_detail(rid):
    db = get_db()
    if request.method == 'PUT':
        data = request.json
        cur = db.cursor()
        cur.execute(
        "UPDATE goals SET name=%s, target_amount=%s, current_amount=%s, monthly_saving=%s, target_date=%s, memo=%s WHERE id=%s",
        (data.get('name'), data.get('target_amount', 0), data.get('current_amount', 0),
        data.get('monthly_saving', 0), data.get('target_date'), data.get('memo'), rid)
        )
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM goals WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── 현금 자동 조정 헬퍼 ─────────────────────────────────────
def _refresh_usd_cash_amounts(db, ex_rate=None):
    """현금관리 계좌의 원화 환산액(amount = krw_amount + usd_amount×환율)을 현재 환율로 갱신한다.
    한 계좌가 원화·달러를 동시에 보유할 수 있으므로 usd_amount가 있는 계좌만 대상으로 한다.
    가격 자동 업데이트 스케줄(09:00/16:00) 및 관련 화면 조회 시 호출되어,
    cash_deposits.amount를 그대로 SUM하는 모든 곳(대시보드/테크트리/생애주기 등)이
    별도 환산 로직 없이 항상 최신 환율 기준 금액을 쓰도록 한다."""
    if ex_rate is None:
        ex_rate = get_current_exchange_rate()
    cur = db.cursor()
    cur.execute("SELECT id, krw_amount, usd_amount FROM cash_deposits WHERE usd_amount != 0")
    usd_rows = cur.fetchall()
    cur.close()
    if not usd_rows:
        return
    cur = db.cursor()
    for row in usd_rows:
        new_amount = int(round(float(row['krw_amount'] or 0) + float(row['usd_amount'] or 0) * ex_rate))
        cur.execute("UPDATE cash_deposits SET amount = %s WHERE id = %s", (new_amount, row['id']))
    cur.close()
    db.commit()


def _largest_bank_id(cur):
    """잔액이 가장 큰 원화 통장 id (통장을 따로 고르지 않았을 때의 기본 대상). 없으면 None."""
    cur.execute("SELECT id FROM cash_deposits WHERE usd_amount = 0 AND NOT is_system ORDER BY amount DESC LIMIT 1")
    r = cur.fetchone()
    return r['id'] if r else None


def _legacy_adjust_amount(cur, delta, adj_date):
    """(옛 방식) 반영한 통장을 기록해 두지 않은 자동조정 — 지금 잔액이 가장 큰 통장의 amount 만 증감한다."""
    acct_id = _largest_bank_id(cur)
    if acct_id and delta:
        cur.execute("UPDATE cash_deposits SET amount = amount + %s, updated_date=%s WHERE id=%s",
                    (int(delta), adj_date, acct_id))


def _undo_cash_adj_effect(cur, prev_amount, prev_deposit_id, adj_date):
    """이전에 반영했던 자동조정을 되돌린다. 반영한 통장이 기록돼 있으면 그 통장에서, 옛 기록이면 예전 방식대로."""
    if not prev_amount:
        return
    if prev_deposit_id:
        _bank_adjust(cur, prev_deposit_id, 'KRW', -prev_amount, allow_negative=True)
    else:
        _legacy_adjust_amount(cur, -prev_amount, adj_date)


def _upsert_cash_adj(cur, source_type, source_id, amount, description, adj_date=None, deposit_id=None):
    """자동조정을 기록하고 통장 잔액에 반영한다. amount 가 음수면 출금, 양수면 입금.
    deposit_id 로 통장을 고르면 그 통장에, 고르지 않으면 잔액이 가장 큰 원화 통장에 반영한다.
    반영한 통장은 기록해 두므로 나중에 수정/삭제할 때 같은 통장에서 정확히 되돌린다.
    지금은 부동산 납입(re_payment)에서만 새로 기록한다. 주식·ETF 매수/매도는 투자 계좌 예수금 원장으로 옮겨졌고
    (_record_trade_cash), 그 이전 거래의 기록은 _remove_cash_adj 로 되돌릴 때만 남아 있다."""
    if adj_date is None:
        adj_date = date.today().isoformat()

    cur.execute("SELECT amount, deposit_id FROM cash_auto_adjustments WHERE source_type=%s AND source_id=%s",
                (source_type, source_id))
    prev = cur.fetchone()
    if prev:
        _undo_cash_adj_effect(cur, int(prev['amount']), prev['deposit_id'], adj_date)

    target = deposit_id or _largest_bank_id(cur)
    cur.execute("""
        INSERT INTO cash_auto_adjustments (adj_date, source_type, source_id, amount, description, applied, deposit_id)
        VALUES (%s, %s, %s, %s, %s, TRUE, %s)
        ON CONFLICT (source_type, source_id) DO UPDATE
            SET adj_date=EXCLUDED.adj_date, amount=EXCLUDED.amount,
                description=EXCLUDED.description, applied=TRUE, deposit_id=EXCLUDED.deposit_id
    """, (adj_date, source_type, source_id, amount, description, target))
    if target and amount:
        _bank_adjust(cur, target, 'KRW', amount, allow_negative=True)


def _remove_cash_adj(cur, source_type, source_id):
    """자동조정 삭제 시 통장 잔액도 역적용"""
    cur.execute("SELECT amount, deposit_id FROM cash_auto_adjustments WHERE source_type=%s AND source_id=%s",
                (source_type, source_id))
    prev = cur.fetchone()
    if prev:
        _undo_cash_adj_effect(cur, int(prev['amount']), prev['deposit_id'], date.today().isoformat())
    cur.execute("DELETE FROM cash_auto_adjustments WHERE source_type=%s AND source_id=%s", (source_type, source_id))


def _today_kst():
    """한국 날짜 기준 오늘 (서버가 UTC 여도 자정~오전 9시에 하루 어긋나지 않게)"""
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('Asia/Seoul')).date()
    except Exception:
        return date.today()


def _apply_re_payment_cash(cur, pid, direction, ptype, actual_date, amount, deposit_id, rname):
    """부동산 납입 한 줄이 통장 잔액에 미치는 영향을 맞춘다.
    매수(buy)  : 실제 지급일이 있으면 금액만큼 출금 (통장을 고르지 않으면 잔액이 가장 큰 통장)
    매도(sell) : 실제 수령일이 있고 입금 통장을 골랐으면 금액만큼 입금 (고르지 않으면 통장은 건드리지 않음)
    그 외      : 이전에 반영한 것이 있으면 되돌림
    단, 지급/수령일이 오늘보다 이전이면 이미 통장 잔액에 반영돼 있다고 보고 건드리지 않는다
    (지난 날짜의 일정을 입력·재저장할 때마다 같은 금액이 또 빠지는 일을 막는다)."""
    amt = int(amount or 0)
    if actual_date and str(actual_date)[:10] < _today_kst().isoformat():
        _remove_cash_adj(cur, 're_payment', pid)       # 이전에 반영해 둔 것이 있으면 되돌린다
        return
    if direction == 'buy' and actual_date:
        _upsert_cash_adj(cur, 're_payment', pid, -amt, f"{rname} {ptype}", actual_date, deposit_id)
    elif direction == 'sell' and actual_date and deposit_id:
        _upsert_cash_adj(cur, 're_payment', pid, amt, f"{rname} {ptype} 입금", actual_date, deposit_id)
    else:
        _remove_cash_adj(cur, 're_payment', pid)


def _check_payment_deposit(cur, deposit_id):
    """부동산 납입에 지정한 통장이 실제 있는 일반 통장인지 확인. 문제 있으면 안내 문구를 돌려준다."""
    if not deposit_id:
        return None
    cur.execute("SELECT is_system FROM cash_deposits WHERE id=%s", (deposit_id,))
    r = cur.fetchone()
    if not r:
        return '선택한 통장을 찾을 수 없습니다.'
    if r['is_system']:
        return '예수금은 선택할 수 없습니다. 현금관리의 일반 통장을 선택하세요.'
    return None


# ── API: 현금/예금 ───────────────────────────────────────────
def _resolve_cash_amount(data):
    """요청 바디에서 krw_amount/usd_amount를 받아 (krw_amount, usd_amount, amount)를 계산한다.
    한 계좌가 원화·달러를 동시에 보유할 수 있으므로, 원화 환산 총액(amount)은 항상
    krw_amount + usd_amount×현재환율로 계산한다."""
    def _num(v):
        # 화면은 쉼표를 지워서 보내지만, 직접 호출해도 '1,234.5678' 형태를 받아들인다
        return float(str(v).replace(',', '')) if v not in (None, '') else 0.0
    krw_amount = _num(data.get('krw_amount'))
    usd_amount = _num(data.get('usd_amount'))
    amount = int(round(krw_amount + (usd_amount * get_current_exchange_rate() if usd_amount else 0)))
    return krw_amount, usd_amount, amount


@app.route('/api/cash-deposits', methods=['GET', 'POST'])
def api_cash_deposits():
    db = get_db()
    if request.method == 'GET':
        try:
            _t = date.today()
            _generate_recurring_budget(db, _t.year, _t.month)   # 통장 연결 고정비가 결제일을 지났으면 잔액에 반영
            db.commit()
        except Exception as _e:
            db.rollback()
            print(f"[cash] 고정비 반영 실패: {_e}")
        _ensure_and_sync_deposit_row(db)     # 예수금 행을 원장 합계로 최신화 (복구/초기화 후 어긋남 방지)
        _refresh_usd_cash_amounts(db)
        cur = db.cursor()
        cur.execute("SELECT * FROM cash_deposits ORDER BY is_system DESC, name")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))

    data = request.json
    today = date.today().isoformat()
    krw_amount, usd_amount, amount = _resolve_cash_amount(data)
    cur = db.cursor()
    cur.execute(
    "INSERT INTO cash_deposits (name, amount, memo, updated_date, krw_amount, usd_amount) VALUES (%s,%s,%s,%s,%s,%s)",
    (data.get('name'), amount, data.get('memo'), today, krw_amount, usd_amount)
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/cash-deposits/<int:rid>', methods=['PUT', 'DELETE'])
def api_cash_deposits_detail(rid):
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT is_system FROM cash_deposits WHERE id = %s", (rid,))
    row = cur.fetchone()
    cur.close()
    if row and row['is_system']:
        db.close()
        return jsonify({'error': '예수금은 투자 계좌 예수금의 합계로 자동 계산됩니다. 투자 관리 > 계좌별 예수금에서 입금/출금/환전으로 관리하세요.'}), 403
    if request.method == 'PUT':
        data = request.json
        today = date.today().isoformat()
        krw_amount, usd_amount, amount = _resolve_cash_amount(data)
        cur = db.cursor()
        cur.execute(
        "UPDATE cash_deposits SET name=%s, amount=%s, memo=%s, updated_date=%s, krw_amount=%s, usd_amount=%s WHERE id=%s",
        (data.get('name'), amount, data.get('memo'), today, krw_amount, usd_amount, rid)
        )
        # 수기 수정 시 자동 조정 전체 초기화 (이미 반영된 것 포함)
        cur.execute("DELETE FROM cash_auto_adjustments")
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    cur = db.cursor()
    cur.execute("DELETE FROM cash_deposits WHERE id = %s", (rid,))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})

# ── 현금 합계 점검/맞추기 ─────────────────────────────────────
def _cash_reconcile_report(db):
    """현금관리 통장별로 '저장된 합계(amount)'와 '원화+달러×환율로 계산한 합계'를 비교한다.
    옛 자동조정(부동산 납입 등)은 합계(amount)만 바꾸고 화면에 보이는 원화 잔액은 바꾸지 않아서,
    통장 화면의 숫자와 대시보드·테크트리의 현금 합계가 어긋날 수 있었다."""
    rate = get_current_exchange_rate()
    cur = db.cursor()
    cur.execute("SELECT id, name, krw_amount, usd_amount, amount, is_system FROM cash_deposits ORDER BY is_system, name")
    rows = []
    for r in cur.fetchall():
        krw, usd, saved = float(r['krw_amount'] or 0), float(r['usd_amount'] or 0), int(r['amount'] or 0)
        expected = int(round(krw + usd * rate))
        # 원화·달러 잔액이 모두 0인데 합계만 양수인 줄은 옛 데이터일 수 있어 자동으로 고치지 않고 알려만 준다
        unverified = (not r['is_system']) and krw == 0 and usd == 0 and saved > 0
        rows.append({'id': r['id'], 'name': r['name'], 'is_system': bool(r['is_system']),
                     'krw': krw, 'usd': usd, 'saved': saved, 'expected': expected,
                     'diff': saved - expected, 'unverified': unverified})
    cur.execute("""SELECT COALESCE(source_type,'') AS src, COUNT(*) AS n, COALESCE(SUM(amount),0) AS total
                   FROM cash_auto_adjustments WHERE deposit_id IS NULL GROUP BY source_type ORDER BY source_type""")
    legacy = [{'source': r['src'], 'count': r['n'], 'amount': int(r['total'])} for r in cur.fetchall()]
    cur.close()
    return {
        'rate': rate,
        'rows': rows,
        'saved_total': sum(x['saved'] for x in rows),
        'expected_total': sum(x['expected'] for x in rows if not x['unverified']) + sum(x['saved'] for x in rows if x['unverified']),
        'legacy_adjustments': legacy,
    }


@app.route('/api/cash-reconcile', methods=['GET', 'POST'])
def api_cash_reconcile():
    """GET: 통장별 저장 합계 vs 계산 합계 비교(미리보기). POST {"confirm":"맞추기"}: 어긋난 통장의 합계를 계산값으로 바로잡고,
    합계에만 영향을 줬던 옛 자동조정 기록을 정리한다."""
    db = get_db()
    _ensure_and_sync_deposit_row(db)
    _refresh_usd_cash_amounts(db)
    rep_ = _cash_reconcile_report(db)
    if request.method == 'GET':
        db.close()
        return jsonify(rep_)
    if (request.json or {}).get('confirm') != '맞추기':
        db.close()
        return jsonify({'error': "확인 문구 '맞추기'를 보내야 실행됩니다."}), 400
    cur = db.cursor()
    changed = []
    for r in rep_['rows']:
        if r['is_system'] or r['unverified'] or r['diff'] == 0:
            continue
        cur.execute("UPDATE cash_deposits SET amount=%s, updated_date=%s WHERE id=%s",
                    (r['expected'], date.today().isoformat(), r['id']))
        changed.append({'name': r['name'], 'from': r['saved'], 'to': r['expected']})
    cur.execute("DELETE FROM cash_auto_adjustments WHERE deposit_id IS NULL")
    cleared = cur.rowcount
    cur.close()
    db.commit()
    after = _cash_reconcile_report(db)
    db.close()
    return jsonify({'ok': True, 'changed': changed, 'cleared_adjustments': cleared, 'saved_total': after['saved_total']})


# ── API: 현금 자동 조정 ──────────────────────────────────────
@app.route('/api/cash-auto-adjustments', methods=['GET', 'DELETE'])
def api_cash_auto_adj():
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM cash_auto_adjustments WHERE applied=FALSE")
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})

    cur = db.cursor()
    cur.execute("""
        SELECT * FROM cash_auto_adjustments
        ORDER BY adj_date DESC, id DESC
    """)
    rows = cur.fetchall()
    cur.close(); db.close()
    return jsonify(rows_to_list(rows))


@app.route('/api/cash-auto-adjustments/<int:aid>', methods=['DELETE'])
def api_cash_auto_adj_item(aid):
    db = get_db()
    cur = db.cursor()
    cur.execute("DELETE FROM cash_auto_adjustments WHERE id=%s", (aid,))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 구분별 실현손익 ─────────────────────────────────────
def _calc_realized_records():
    """모든 매도(주식/ETF FIFO 평단가 기준) + 공모주 실현손익 원장을 종목/거래 단위로 계산한다.
    구분별 월간 집계(api_stock_category_pnl)와 특정 기간 상세 내역(api_stock_category_pnl_detail)이 공유한다."""
    db  = get_db()
    ex_rate = get_current_exchange_rate()
    cur = db.cursor()

    cur.execute("""
        SELECT 'stock' as source, t.id as tx_id, t.stock_id as asset_id, t.account_id, t.tx_date::text as tx_date, t.tx_type, t.price, t.quantity, t.fee, s.category, s.ticker, s.name
        FROM stock_tx t JOIN stocks s ON s.id = t.stock_id
        ORDER BY t.stock_id, t.tx_date, t.id
    """)
    stock_txs = [dict(r) for r in cur.fetchall()]

    cur.execute("""
        SELECT 'etf' as source, t.id as tx_id, t.etf_id as asset_id, t.account_id, t.tx_date::text as tx_date, t.tx_type, t.price, t.quantity, t.fee, e.category, e.ticker, e.name
        FROM etf_tx t JOIN etf e ON e.id = t.etf_id
        ORDER BY t.etf_id, t.tx_date, t.id
    """)
    etf_txs = [dict(r) for r in cur.fetchall()]

    cur.execute("""
        SELECT id, name, listing_date::text as listing_date, ipo_price, quantity, realized_pnl, fee
        FROM ipo
        WHERE listing_date IS NOT NULL AND listing_date != ''
    """)
    ipo_txs = [dict(r) for r in cur.fetchall()]
    cur.close()
    seeds = {'stock': _override_seed_map(db, 'stocks'), 'etf': _override_seed_map(db, 'etf')}
    db.close()

    from collections import defaultdict
    tx_by_asset = defaultdict(list)
    for tx in stock_txs + etf_txs:
        # 평단가는 증권사(계좌)마다 따로 굴러가므로 종목 × 계좌 단위로 묶는다
        tx_by_asset[(tx['source'], tx['asset_id'], tx['account_id'])].append(tx)

    item_accts = defaultdict(set)
    for source, asset_id, account_id in tx_by_asset:
        item_accts[(source, asset_id)].add(account_id)

    realized_records = []
    for (source, asset_id, account_id), txs in tx_by_asset.items():
        qty = 0.0
        avg_cost = 0.0
        # 수기 수정한 수량·평단이 있으면 그 값을 출발점으로 삼는다 (포지션 표와 같은 기준)
        seed = seeds[source].get(asset_id)
        if account_id != _seed_account(item_accts[(source, asset_id)]):
            seed = None
        for tx in txs:
            if seed and tx['tx_id'] > seed[2]:     # 기준점을 넘는 첫 거래 직전에 수기 값으로 교체
                qty = seed[0] if seed[0] is not None else qty
                avg_cost = seed[1] if seed[1] is not None else avg_cost
                seed = None
            tq = float(tx['quantity'] or 0.0)
            tp = float(tx['price'] or 0.0)
            if tx['tx_type'] in ('buy', '매수'):
                new_qty = qty + tq
                if new_qty > 0:
                    avg_cost = (qty * avg_cost + tq * tp) / new_qty
                else:
                    avg_cost = 0.0
                qty = new_qty
            else: # sell
                fee_val = float(tx['fee'] or 0.0)
                pnl = (tp - avg_cost) * tq - fee_val
                cost = avg_cost * tq
                mul = ex_rate if is_foreign_ticker(tx['ticker']) else 1.0
                realized_records.append({
                    'source': source,
                    'asset_id': asset_id,
                    'tx_id': tx['tx_id'],
                    'account_id': account_id,
                    'name': tx['name'],
                    'ticker': tx['ticker'],
                    'date': tx['tx_date'],
                    'category': tx['category'],
                    'quantity': tq,
                    'price': tp,
                    'pnl': pnl * mul,
                    'cost': cost * mul
                })
                qty = max(0.0, qty - tq)
                if qty == 0.0:
                    avg_cost = 0.0

    for r in ipo_txs:
        pnl = float(r['realized_pnl'] or 0.0) - float(r['fee'] or 0.0)
        cost = float(r['ipo_price'] or 0.0) * float(r['quantity'] or 0.0)
        realized_records.append({
            'source': 'ipo',
            'asset_id': r['id'],
            'tx_id': None,
            'account_id': None,
            'name': r['name'],
            'ticker': None,
            'date': r['listing_date'],
            'category': '공모주',
            'quantity': float(r['quantity'] or 0.0),
            'price': float(r['ipo_price'] or 0.0),
            'pnl': pnl,
            'cost': cost
        })

    return realized_records



# ── 실현손익 아카이브 (투자 데이터 초기화 전 해당 연도 실현손익 박제) ─────────────
def _build_archive_rows(records, crypto_rows, year):
    """실현손익 레코드(_calc_realized_records 결과)와 코인 매도기록 중 지정 연도 분을
    realized_pnl_archive INSERT 형태(dict 목록)로 변환한다. DB를 건드리지 않는 순수 함수."""
    prefix = f"{int(year)}-"
    rows = []
    for r in records:
        d = (r.get('date') or '')[:10]
        if not d.startswith(prefix):
            continue
        rows.append({
            'tx_date': d, 'source': r['source'], 'name': r.get('name'), 'ticker': r.get('ticker'),
            'pnl': int(round(r['pnl'])), 'cost': int(round(r.get('cost') or 0)),
        })
    for c in crypto_rows:
        d = str(c.get('sell_date') or '')[:10]
        if not d.startswith(prefix):
            continue
        rows.append({
            'tx_date': d, 'source': 'crypto', 'name': c.get('name'), 'ticker': None,
            'pnl': int(c.get('pnl') or 0), 'cost': 0,
        })
    return rows


def _archive_sums(rows):
    """아카이브 행 목록을 source별 합계 + 전체 합계로 요약한다."""
    by_source = {}
    for r in rows:
        by_source[r['source']] = by_source.get(r['source'], 0) + int(r['pnl'])
    return {'by_source': by_source, 'total': sum(by_source.values()), 'count': len(rows)}


def _load_live_archive_rows(year):
    """현재 거래 데이터 기준으로 지정 연도의 아카이브 대상 행을 계산한다."""
    records = _calc_realized_records()
    db = get_db()
    _ensure_crypto_sell_table(db)
    cur = db.cursor()
    cur.execute("SELECT sell_date::text AS sell_date, name, pnl FROM crypto_sell")
    crypto_rows = [dict(r) for r in cur.fetchall()]
    cur.close(); db.close()
    return _build_archive_rows(records, crypto_rows, year)


# ── '이전 기록'(박제된 실현손익)의 계좌 지정 ─────────────────────
@app.route('/api/realized-archive/items')
def api_realized_archive_items():
    """?year=YYYY 의 주식·ETF 박제분을 종목별로 묶어 돌려준다. 계좌를 지정하면 계좌별 실현손익에 잡힌다.
    suggest_id: 지금 그 종목의 거래가 딱 한 계좌에만 있을 때의 추천 계좌 (저장 전에는 반영되지 않는다)."""
    year = request.args.get('year', type=int) or date.today().year
    db = get_db()
    cur = db.cursor()
    cur.execute("""SELECT source, name, ticker, COUNT(*) AS cnt, SUM(pnl) AS pnl,
                          MIN(account_id) AS min_acct, MAX(account_id) AS max_acct, COUNT(account_id) AS assigned
                   FROM realized_pnl_archive WHERE year=%s AND source IN ('stock','etf')
                   GROUP BY source, name, ticker ORDER BY name""", (year,))
    groups = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT m.ticker, t.account_id FROM stock_tx t JOIN stocks m ON m.id=t.stock_id
                   UNION SELECT m.ticker, t.account_id FROM etf_tx t JOIN etf m ON m.id=t.etf_id""")
    held = {}
    for r in cur.fetchall():
        if r['ticker'] and r['account_id'] is not None:
            held.setdefault(r['ticker'], set()).add(r['account_id'])
    cur.close(); db.close()

    items = []
    for g in groups:
        same = g['assigned'] == g['cnt'] and g['min_acct'] == g['max_acct']
        accts = held.get(g['ticker'], set())
        items.append({'source': g['source'], 'name': g['name'], 'ticker': g['ticker'],
                      'count': int(g['cnt']), 'pnl': int(g['pnl'] or 0),
                      'account_id': g['min_acct'] if same else None,
                      'suggest_id': next(iter(accts)) if len(accts) == 1 else None})
    return jsonify({'year': year, 'items': items})


@app.route('/api/realized-archive/assign', methods=['POST'])
def api_realized_archive_assign():
    """{year, items:[{source, name, ticker, account_id}]} — account_id 가 null 이면 지정 해제.
    손익 금액은 바꾸지 않고 어느 계좌의 것인지만 저장한다."""
    body = request.get_json(silent=True) or {}
    year = int(body.get('year') or date.today().year)
    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT id FROM invest_accounts")
    valid = {r['id'] for r in cur.fetchall()}
    for it in body.get('items') or []:
        acct = it.get('account_id')
        acct = int(acct) if acct not in (None, '') else None
        if acct is not None and acct not in valid:
            continue
        cur.execute("""UPDATE realized_pnl_archive SET account_id=%s
                       WHERE year=%s AND source=%s AND name IS NOT DISTINCT FROM %s AND ticker IS NOT DISTINCT FROM %s""",
                    (acct, year, it.get('source'), it.get('name'), it.get('ticker')))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/realized-archive', methods=['GET', 'POST'])
def api_realized_archive():
    """GET ?year=YYYY : 저장된 아카이브 합계 + 현재 거래 데이터 기준 미리보기 합계(저장 전 검증용).
    POST {year, overwrite?} : 현재 계산값을 아카이브에 저장한다. 이미 저장된 연도는 overwrite=true 없이는 거부한다.
      (투자 데이터 초기화 후 다시 실행하면 빈 값으로 덮어써 버리는 사고를 막기 위한 안전장치)"""
    if request.method == 'GET':
        year = int(request.args.get('year') or date.today().year)
    else:
        body = request.get_json(silent=True) or {}
        year = int(body.get('year') or date.today().year)
        overwrite = bool(body.get('overwrite'))

    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT source, pnl FROM realized_pnl_archive WHERE year = %s", (year,))
    saved = _archive_sums([{'source': r['source'], 'pnl': r['pnl']} for r in cur.fetchall()])

    if request.method == 'GET':
        cur.close(); db.close()
        live = _archive_sums(_load_live_archive_rows(year))
        return jsonify({'year': year, 'saved': saved, 'live': live,
                        'match': saved['count'] > 0 and saved['total'] == live['total']})

    if saved['count'] > 0 and not overwrite:
        cur.close(); db.close()
        return jsonify({'error': f'{year}년 아카이브가 이미 있습니다. 덮어쓰려면 overwrite=true를 보내세요.',
                        'saved': saved}), 409

    rows = _load_live_archive_rows(year)
    live = _archive_sums(rows)
    if not rows:
        cur.close(); db.close()
        return jsonify({'error': f'{year}년 실현손익 데이터가 없어 저장하지 않았습니다.'}), 400
    try:
        cur.execute("DELETE FROM realized_pnl_archive WHERE year = %s", (year,))
        for r in rows:
            cur.execute("""
                INSERT INTO realized_pnl_archive (year, tx_date, source, name, ticker, pnl, cost)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (year, r['tx_date'], r['source'], r['name'], r['ticker'], r['pnl'], r['cost']))
        # 저장 직후 합계를 다시 읽어 계산값과 일치하는지 검증, 다르면 전체 롤백
        cur.execute("SELECT COALESCE(SUM(pnl), 0) AS t, COUNT(*) AS n FROM realized_pnl_archive WHERE year = %s", (year,))
        chk = cur.fetchone()
        if int(chk['t']) != live['total'] or int(chk['n']) != live['count']:
            db.rollback()
            return jsonify({'error': '저장 후 합계가 일치하지 않아 롤백했습니다.', 'live': live}), 500
        db.commit()
    except Exception as e:
        db.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        cur.close(); db.close()
    return jsonify({'ok': True, 'year': year, 'saved': live})


@app.route('/api/stock-category-pnl')
def api_stock_category_pnl():
    """구분(category)별 실현손익 – period: monthly(최근12개월) | yearly | all"""
    category = request.args.get('category', '전체')
    period   = request.args.get('period', 'monthly')

    from collections import defaultdict
    realized_records = _calc_realized_records()

    # Determine monthly period keys if needed for win/loss filtering
    if period == 'monthly':
        today = date.today()
        keys = []
        for i in range(11, -1, -1):
            mo = today.month - i
            yr = today.year
            while mo <= 0:
                mo += 12; yr -= 1
            keys.append(f"{yr}-{mo:02d}")
    else:
        keys = []

    win_count = 0
    loss_count = 0
    for r in realized_records:
        if category and category != '전체' and r['category'] != category:
            continue
        if period == 'monthly':
            ym = r['date'][:7]
            if ym not in keys:
                continue
        if r['pnl'] > 0:
            win_count += 1
        elif r['pnl'] < 0:
            loss_count += 1

    period_map = defaultdict(lambda: {'pnl': 0.0, 'cost': 0.0})
    for r in realized_records:
        if category and category != '전체' and r['category'] != category:
            continue
        date_str = r['date']
        pkey = date_str[:4] if period == 'yearly' else date_str[:7]
        period_map[pkey]['pnl'] += r['pnl']
        period_map[pkey]['cost'] += r['cost']

    data_map = {k: v for k, v in period_map.items()}

    if period == 'monthly':
        # cumulative includes all history before our 12-month window
        cumulative = sum(v['pnl'] for k, v in data_map.items() if k < keys[0])
    else:
        keys = sorted(data_map.keys())
        cumulative = 0

    result = []
    for k in keys:
        d = data_map.get(k, {'pnl': 0, 'cost': 0})
        cumulative += d['pnl']
        result.append({
            'label':          k,
            'realized_pnl':   round(d['pnl']),
            'cost_basis':     round(d['cost']),
            'return_rate':    round(d['pnl'] / d['cost'] * 100, 2) if d['cost'] else 0,
            'cumulative_pnl': round(cumulative),
        })

    return jsonify({
        'data': result,
        'win_count': win_count,
        'loss_count': loss_count
    })


@app.route('/api/stock-category-pnl-detail')
def api_stock_category_pnl_detail():
    """구분별 수익률 차트에서 특정 기간(월/연도)을 클릭했을 때 보여줄 상세 매도 내역.
    period: monthly | yearly (전체 누계 탭도 월 단위 키를 쓰므로 monthly로 조회), key: 'YYYY-MM' 또는 'YYYY'"""
    category = request.args.get('category', '전체')
    period   = request.args.get('period', 'monthly')
    key      = request.args.get('key', '')

    if not key:
        return jsonify({'error': 'key is required'}), 400

    key_len = 4 if period == 'yearly' else 7
    records = _calc_realized_records()
    filtered = [
        r for r in records
        if r['date'][:key_len] == key
        and (category == '전체' or r['category'] == category)
    ]

    from collections import defaultdict
    by_cat = defaultdict(lambda: {'pnl': 0.0, 'count': 0})
    for r in filtered:
        c = r['category'] or '기타'
        by_cat[c]['pnl'] += r['pnl']
        by_cat[c]['count'] += 1

    categories = [
        {'category': c, 'pnl': round(v['pnl']), 'count': v['count']}
        for c, v in sorted(by_cat.items(), key=lambda kv: -kv[1]['pnl'])
    ]

    items = [
        {
            'source':   r['source'],
            'name':     r['name'],
            'ticker':   r['ticker'],
            'category': r['category'],
            'date':     r['date'],
            'quantity': r['quantity'],
            'price':    round(r['price'], 2),
            'pnl':      round(r['pnl']),
        }
        for r in sorted(filtered, key=lambda r: (r['category'] or '', -r['pnl']))
    ]

    return jsonify({'key': key, 'categories': categories, 'items': items})


# ── API: 공모주 실현손익 차트 ──────────────────────────────────
@app.route('/api/ipo-pnl')
def api_ipo_pnl():
    """공모주 월별/연도별/전체 실현손익 및 누계"""
    period = request.args.get('period', 'monthly')
    date_fmt = 'YYYY' if period == 'yearly' else 'YYYY-MM'

    db = get_db()
    cur = db.cursor()
    cur.execute(f"""
        SELECT
            to_char(listing_date::date, '{date_fmt}') AS period_key,
            COALESCE(SUM(realized_pnl - fee), 0) AS net_pnl,
            COALESCE(SUM(realized_pnl), 0) AS realized_pnl,
            COALESCE(SUM(fee), 0) AS total_fee,
            COALESCE(SUM(ipo_price * quantity), 0) AS cost_basis
        FROM ipo
        WHERE listing_date IS NOT NULL AND listing_date != ''
        GROUP BY period_key
        ORDER BY period_key
    """)
    rows = cur.fetchall()

    # 개별 IPO 건수 기반 승/패 집계 (기간 필터 적용)
    if period == 'monthly':
        today = date.today()
        win_loss_keys = []
        for i in range(11, -1, -1):
            mo = today.month - i; yr = today.year
            while mo <= 0: mo += 12; yr -= 1
            win_loss_keys.append(f"{yr}-{mo:02d}")
        cur.execute(f"""
            SELECT COUNT(*) FILTER (WHERE (realized_pnl - fee) > 0) AS win_count,
                   COUNT(*) FILTER (WHERE (realized_pnl - fee) < 0) AS loss_count
            FROM ipo
            WHERE listing_date IS NOT NULL AND listing_date != ''
              AND to_char(listing_date::date, 'YYYY-MM') = ANY(%s)
        """, (win_loss_keys,))
    else:
        cur.execute("""
            SELECT COUNT(*) FILTER (WHERE (realized_pnl - fee) > 0) AS win_count,
                   COUNT(*) FILTER (WHERE (realized_pnl - fee) < 0) AS loss_count
            FROM ipo
            WHERE listing_date IS NOT NULL AND listing_date != ''
        """)
    wl = cur.fetchone()
    win_count  = int(wl['win_count']  or 0)
    loss_count = int(wl['loss_count'] or 0)

    cur.close()
    db.close()

    data_map = {r['period_key']: {
        'net_pnl': float(r['net_pnl']),
        'realized_pnl': float(r['realized_pnl']),
        'fee': float(r['total_fee']),
        'cost': float(r['cost_basis'])
    } for r in rows}

    if period == 'monthly':
        today = date.today()
        keys = []
        for i in range(11, -1, -1):
            mo = today.month - i
            yr = today.year
            while mo <= 0:
                mo += 12; yr -= 1
            keys.append(f"{yr}-{mo:02d}")
        cumulative = sum(v['net_pnl'] for k, v in data_map.items() if k < keys[0])
    else:
        keys = sorted(data_map.keys())
        cumulative = 0

    result = []
    for k in keys:
        d = data_map.get(k, {'net_pnl': 0, 'realized_pnl': 0, 'fee': 0, 'cost': 0})
        cumulative += d['net_pnl']
        result.append({
            'label': k,
            'net_pnl': round(d['net_pnl']),
            'realized_pnl': round(d['realized_pnl']),
            'fee': round(d['fee']),
            'cost_basis': round(d['cost']),
            'cumulative_pnl': round(cumulative),
        })

    return jsonify({
        'data': result,
        'win_count':  win_count,
        'loss_count': loss_count,
    })


# ── API: 월별 실현손익 ───────────────────────────────────────
@app.route('/api/investment-monthly')
def api_investment_monthly():
    """최근 12개월 월별 실현손익 및 누계 (주식+ETF+공모주 합산).
    구분별 수익률 차트/매도 내역 드릴다운(_calc_realized_records)과 동일한 이동평균
    매입단가 기준을 사용해, 대시보드 막대 값과 상세 팝업 합계가 항상 일치하도록 한다.
    (예전에는 이 엔드포인트만 종목별 "전체 매수 평균단가" 하나로 모든 매도를 계산해,
    시점별로 평단가가 바뀌는 종목에서 다른 결과가 나왔었다.)"""
    records = _calc_realized_records()

    from collections import defaultdict
    pnl_by_month = defaultdict(float)
    for r in records:
        ym = (r['date'] or '')[:7]
        if ym:
            pnl_by_month[ym] += r['pnl']

    today = date.today()
    months = []
    cumulative = 0
    for i in range(11, -1, -1):
        mo = today.month - i
        yr = today.year
        while mo <= 0:
            mo += 12
            yr -= 1
        ym = f"{yr}-{mo:02d}"
        pnl = round(pnl_by_month.get(ym, 0))
        cumulative += pnl
        months.append({'ym': ym, 'realized_pnl': pnl, 'cumulative_pnl': cumulative})

    return jsonify(months)


def _total_pnl_monthly_all(records, ex_rate, base=None):
    """월간 총손익 전체 이력(기준점 적용 전). [{'ym','total_pnl','realized_pnl','valuation_change','cumulative_total_pnl'}...]
    누적 총손익(월말) = 월말 평가금액(일별 스냅샷) - 누적 순매수금액 + 보정상수 + 누적 공모주 실현손익.
    첫 스냅샷 달은 기준점이라 total_pnl 이 None 이다. 이 함수는 api_total_pnl 과 '새로 그리기' 기준점 저장이 함께 쓴다.
    base={'ym','date','cum'} 를 주면 그 달 이전은 버리고, 기준 시점의 누적 총손익(cum)을 0 으로 삼아 다시 그린다.
    (기준 달의 실현손익도 기준일 이후 매도분만 센다)"""
    from collections import defaultdict
    db = get_db()
    # 일별 스냅샷(daily_snapshots.stocks)은 연금저축 계좌를 뺀 값이라, 이 그래프도 같은 기준(연금저축 계좌 제외)으로 계산한다.
    # (기준이 섞이면 스냅샷 값과 현재 평가금액·순매수가 서로 어긋나 월간 막대가 틀어진다)
    _c = db.cursor()
    _c.execute("SELECT id FROM invest_accounts WHERE acct_type = ANY(%s)", (list(PENSION_LINK_TYPES),))
    pen_ids = {r['id'] for r in _c.fetchall()}
    _c.close()
    records = [r for r in records if r.get('account_id') not in pen_ids]
    s_val, s_cost, e_val, e_cost = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    eval_now = float(s_val or 0) + float(e_val or 0)
    cost_now = float(s_cost or 0) + float(e_cost or 0)
    unrealized = eval_now - cost_now

    cur = db.cursor()
    # 월별 순매수금액 (KRW 환산: 거래 시점 환율 사용)
    flow_by_month = defaultdict(float)
    for tbl in ('stock_tx', 'etf_tx'):
        cur.execute(f"""
            SELECT to_char(tx_date::date, 'YYYY-MM') AS ym, tx_type, price, quantity,
                   COALESCE(fee, 0) AS fee, COALESCE(exchange_rate, 1) AS rate
            FROM {tbl} WHERE tx_date IS NOT NULL AND NOT is_opening
              AND (account_id IS NULL OR NOT (account_id = ANY(%s)))
        """, (list(pen_ids) or [0],))
        for r in cur.fetchall():
            amt = float(r['price'] or 0) * float(r['quantity'] or 0)
            fee = float(r['fee'] or 0)
            rate = float(r['rate'] or 1) or 1.0
            if r['tx_type'] in ('buy', '매수'):
                flow_by_month[r['ym']] += (amt + fee) * rate
            else:
                flow_by_month[r['ym']] -= (amt - fee) * rate

    # 월말 평가금액 (스냅샷)
    cur.execute("""
        SELECT DISTINCT ON (to_char(day, 'YYYY-MM'))
               to_char(day, 'YYYY-MM') AS ym, stocks
        FROM daily_snapshots ORDER BY to_char(day, 'YYYY-MM'), day DESC
    """)
    snap = {r['ym']: float(r['stocks'] or 0) for r in cur.fetchall()}
    cur.close(); db.close()

    realized_total = sum(r['pnl'] for r in records)
    realized_by_month = defaultdict(float)
    ipo_by_month = defaultdict(float)
    for r in records:
        ym = (r['date'] or '')[:7]
        if not ym:
            continue
        realized_by_month[ym] += r['pnl']
        if r['source'] == 'ipo':
            ipo_by_month[ym] += r['pnl']
    ipo_total = sum(ipo_by_month.values())
    stock_realized = realized_total - ipo_total   # 주식+ETF 실현손익

    this_ym = date.today().strftime('%Y-%m')
    snap[this_ym] = eval_now                      # 현재 월은 실시간 평가금액
    months_sorted = sorted(snap.keys())
    monthly = []
    if months_sorted:
        # 누적 순매수 (월 오름차순)
        all_months = sorted(set(flow_by_month) | set(months_sorted))
        cum_flow, run = {}, 0.0
        for m in all_months:
            run += flow_by_month.get(m, 0.0)
            cum_flow[m] = run
        total_flow = run
        # 기초 보유분(거래내역 없이 수량 직접 입력한 종목 등) 보정:
        # 현재 시점의 (평가금액 - 누적순매수)가 카드의 (주식실현 + 평가손익)과 같아지도록 상수 보정
        offset = (stock_realized + unrealized) - (eval_now - total_flow)

        def cum_stock_pnl(m):
            # 해당 월 이전 마지막 누적순매수 (거래 없던 달도 이어 붙임)
            prev = [k for k in cum_flow if k <= m]
            flow = cum_flow[prev[-1]] if prev else 0.0
            return snap[m] - flow + offset

        ipo_cum, prev_total = 0.0, None
        for m in months_sorted:
            ipo_cum += ipo_by_month.get(m, 0.0)
            cum_total = cum_stock_pnl(m) + ipo_cum
            month_total = None if prev_total is None else cum_total - prev_total
            realized_m = realized_by_month.get(m, 0.0)
            monthly.append({
                'ym': m,
                'total_pnl': None if month_total is None else round(month_total),
                'realized_pnl': round(realized_m),
                'valuation_change': None if month_total is None else round(month_total - realized_m),
                'cumulative_total_pnl': round(cum_total),
            })
            prev_total = cum_total
    if base:
        b_ym, b_date, x = base['ym'], base['date'], float(base['cum'])
        realized_m = defaultdict(float)
        for r in records:
            d = (r['date'] or '')[:10]
            if d[:7] < b_ym or (d[:7] == b_ym and d < b_date):
                continue
            realized_m[d[:7]] += r['pnl']
        out, prev = [], x
        for m in monthly:
            if m['ym'] < b_ym:
                continue
            cum = float(m['cumulative_total_pnl'])
            total = cum - prev
            rz = realized_m.get(m['ym'], 0.0)
            out.append({'ym': m['ym'], 'total_pnl': round(total), 'realized_pnl': round(rz),
                        'valuation_change': round(total - rz), 'cumulative_total_pnl': round(cum - x)})
            prev = cum
        monthly = out
    return monthly


def _pnl_chart_baseline(db):
    """월간 그래프 '새로 그리기' 기준점. 없으면 None, 전체 기록 보기면 {'mode':'all'}."""
    cur = db.cursor()
    cur.execute("SELECT value FROM app_settings WHERE key='pnl_chart_baseline'")
    r = cur.fetchone()
    cur.close()
    if not r or not r['value']:
        return None
    try:
        return json.loads(r['value'])
    except Exception:
        return None


def _save_pnl_chart_baseline(db, value):
    cur = db.cursor()
    cur.execute("INSERT INTO app_settings (key, value) VALUES ('pnl_chart_baseline', %s) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (json.dumps(value),))
    cur.close()
    db.commit()


def _make_pnl_chart_baseline(records, ex_rate):
    """지금 시점을 기준점으로 만든다: 이번 달 + 오늘 날짜 + 지금의 누적 총손익. 이번 달 데이터가 없으면 None."""
    raw = _total_pnl_monthly_all(records, ex_rate)
    this_ym = date.today().strftime('%Y-%m')
    cur_m = [m for m in raw if m['ym'] == this_ym]
    if not cur_m:
        return None
    return {'ym': this_ym, 'date': date.today().isoformat(), 'cum': cur_m[0]['cumulative_total_pnl']}


@app.route('/api/total-pnl/chart-baseline', methods=['POST'])
def api_total_pnl_chart_baseline():
    """월간 그래프를 다시 그린다. {action:'reset'} 지금부터(이번 달 오늘 기준) 새로 그림 /
    {action:'all'} 예전 기록 전체를 다시 보여줌. 기록 데이터 자체는 지우지 않는다."""
    action = (request.json or {}).get('action')
    db = get_db()
    if action == 'all':
        _save_pnl_chart_baseline(db, {'mode': 'all'})
        db.close()
        return jsonify({'ok': True, 'mode': 'all'})
    if action != 'reset':
        db.close()
        return jsonify({'error': "action 은 'reset' 또는 'all' 이어야 합니다."}), 400
    base = _make_pnl_chart_baseline(_calc_realized_records(), get_current_exchange_rate())
    if not base:
        db.close()
        return jsonify({'error': '이번 달 평가 데이터가 아직 없습니다. 잠시 뒤 다시 시도해 주세요.'}), 400
    _save_pnl_chart_baseline(db, base)
    db.close()
    return jsonify({'ok': True, 'baseline': base})


# ── API: 총손익 (실현 + 평가) 카드 / 월간 총손익 그래프 ──────────────
@app.route('/api/total-pnl')
def api_total_pnl():
    """투자 총손익 (연 단위). ?year=YYYY (기본 올해)
    - 카드: 총손익 = 그 해 실현손익 + 평가손익.
        · 실현손익(연) = 그 해 매도 실현손익 (주식·ETF·공모주·코인) + 초기화 전에 박제한 주식·ETF 분(초기화 후에만)
        · 평가손익 = 현재 보유분의 (현재가 - 이동평균 매입단가) × 수량 의 계좌 합계. 올해는 실시간,
          과거 연도는 account_year_snapshots 에 기록한 그 해 말 값(없으면 None)
    - 아래 monthly 는 기존 방식(월말 평가금액 - 누적 순매수) 그대로이고 선택 연도의 달만 돌려준다.
      카드와 정의가 달라 합계가 정확히 일치하지는 않는다.
    - 기존 설명: 단기/장기·리밸런싱 구분 없이 계좌 전체 기준.
    - 월간: 누적 총손익(월말) = 월말 평가금액 - 누적 순매수금액. 월간 총손익은 그 월별 차이.
      (순매수 = 매수금액+수수료 - 매도금액+수수료. 종목 구분과 무관해 리밸런싱 매매가 상쇄된다.)
      월말 평가금액은 daily_snapshots.stocks(주식+ETF)의 월말 마지막 값을 쓰고, 현재 월은 실시간 평가금액을 쓴다.
    """
    from collections import defaultdict
    this_year = date.today().year
    year = request.args.get('year', type=int) or this_year
    ex_rate = get_current_exchange_rate()
    records = _calc_realized_records()

    # 월간 그래프 기준점: 처음 열 때 이번 달·오늘 시점으로 자동 설정해 이달부터 새로 그린다 (전체 기록 보기를 고른 경우는 예외)
    _bdb = get_db()
    try:
        baseline = _pnl_chart_baseline(_bdb)
        if baseline is None:
            baseline = _make_pnl_chart_baseline(records, ex_rate)
            if baseline:
                _save_pnl_chart_baseline(_bdb, baseline)
    finally:
        _bdb.close()
    active_base = baseline if (baseline and baseline.get('ym')) else None
    monthly = _total_pnl_monthly_all(records, ex_rate, active_base)

    # ── 카드(연 단위): 계좌 합계 기준 ──
    db3 = get_db()
    try:
        positions = _compute_account_positions(db3, ex_rate)
        by_year = _realized_by_year(db3, records)
        cur3 = db3.cursor()
        cur3.execute("SELECT year, COALESCE(SUM(unrealized_pnl), 0) AS u, COALESCE(SUM(realized_pnl), 0) AS r "
                     "FROM account_year_snapshots GROUP BY year")
        snap_rows = {r['year']: (float(r['u']), float(r['r'])) for r in cur3.fetchall()}
        snaps = {y: v[0] for y, v in snap_rows.items()}
        cur3.close()
    finally:
        db3.close()
    eval_acct = sum(p['eval'] for p in positions.values())
    cost_acct = sum(p['cost'] for p in positions.values())
    br = by_year.get(year, {'stock': 0.0, 'etf': 0.0, 'ipo': 0.0, 'crypto': 0.0, 'archive': 0.0, 'total': 0.0})
    realized_year = br['total']
    if year != this_year and year in snap_rows:
        # 과거 연도에 연말/직접 입력 기록이 있으면 그 기록이 기준이다 (거래 데이터가 사라졌거나 나중에 바뀌어도 그 해 값이 유지된다)
        realized_year = snap_rows[year][1]
        br = {'record': realized_year, 'total': realized_year}
    if year == this_year:
        unreal_card, unreal_src = eval_acct - cost_acct, 'live'
    elif year in snaps:
        unreal_card, unreal_src = snaps[year], 'snapshot'
    else:
        unreal_card, unreal_src = None, 'none'
    years = sorted(set(by_year) | set(snaps) | {this_year})

    # 월간 그래프: 선택 연도의 달만. 누적선은 그 해 시작 시점 대비로 보여준다.
    prefix = f"{year}-"
    prior = [m for m in monthly if m['ym'] < prefix]
    in_year = [dict(m) for m in monthly if m['ym'].startswith(prefix)]
    if active_base:
        base = 0          # 새로 그리기 기준점이 있으면 누적선은 이미 기준점 대비 값이다
    else:
        base = prior[-1]['cumulative_total_pnl'] if prior else (in_year[0]['cumulative_total_pnl'] if in_year else 0)
    for m in in_year:
        m['cumulative_total_pnl'] = m['cumulative_total_pnl'] - base

    return jsonify({
        'year': year,
        'is_current_year': year == this_year,
        'years': years,
        'realized_pnl': round(realized_year),
        'realized_breakdown': {k: round(v) for k, v in br.items() if k != 'total'},
        'realized_source': 'record' if (year != this_year and year in snap_rows) else 'computed',
        'unrealized_pnl': None if unreal_card is None else round(unreal_card),
        'unrealized_source': unreal_src,
        'total_pnl': round(realized_year + (unreal_card or 0)),
        'eval_amount': round(eval_acct) if year == this_year else None,
        'cost_basis': round(cost_acct) if year == this_year else None,
        'unrealized_rate': (round((eval_acct - cost_acct) / cost_acct * 100, 2)
                            if (year == this_year and cost_acct) else None),
        'monthly': in_year,
        'chart_baseline': active_base,
    })


def _compute_asset_class_items(db, category, ex_rate):
    """
    자산군(category)을 구성하는 개별 항목의 현재 평가금액 목록을 반환.
    daily_snapshots의 카테고리 합계와 동일한 기준으로 계산하며,
    asset_item_snapshots에 일별로 저장해 항목별 변동(어떤 종목이 얼마나
    움직였는지)을 추적할 수 있도록 item_key(항목별 고유키)를 함께 반환한다.
    """
    items = []

    if category == 'stocks':
        cur = db.cursor()
        cur.execute("""
            SELECT s.id, s.name, s.ticker, s.current_price, s.qty_override, s.avg_price_override,
                COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0) THEN
                    (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                          WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                    ELSE 0 END), 0) AS post_anchor_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
            FROM stocks s LEFT JOIN stock_tx t ON t.stock_id = s.id
            GROUP BY s.id, s.name, s.ticker, s.current_price, s.qty_override, s.avg_price_override, s.override_anchor_tx_id
        """)
        for r in cur.fetchall():
            qty, _avg, _qf, _af = _eff_position(max(0.0, _sf(r['buy_qty']) - _sf(r['sell_qty'])), 0.0, r)
            if qty <= 0:
                continue
            mul = ex_rate if is_foreign_ticker(r['ticker']) else 1.0
            value = round(qty * _sf(r['current_price'])) * mul
            items.append({'item_key': f"stock:{r['id']}", 'name': r['name'], 'sub': '주식', 'value': value})
        cur.close()

        cur = db.cursor()
        cur.execute("""
            SELECT e.id, e.name, e.ticker, e.current_price, e.qty_override, e.avg_price_override,
                COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0) THEN
                    (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                          WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                    ELSE 0 END), 0) AS post_anchor_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
            FROM etf e LEFT JOIN etf_tx t ON t.etf_id = e.id
            GROUP BY e.id, e.name, e.ticker, e.current_price, e.qty_override, e.avg_price_override, e.override_anchor_tx_id
        """)
        for r in cur.fetchall():
            qty, _avg, _qf, _af = _eff_position(max(0.0, _sf(r['buy_qty']) - _sf(r['sell_qty'])), 0.0, r)
            if qty <= 0:
                continue
            mul = ex_rate if is_foreign_ticker(r['ticker']) else 1.0
            value = round(qty * _sf(r['current_price'])) * mul
            items.append({'item_key': f"etf:{r['id']}", 'name': r['name'], 'sub': 'ETF', 'value': value})
        cur.close()

    elif category == 'cash':
        cur = db.cursor()
        cur.execute("SELECT id, name, amount FROM cash_deposits")
        for r in cur.fetchall():
            items.append({'item_key': f"cash:{r['id']}", 'name': r['name'], 'sub': '현금', 'value': _sf(r['amount'])})
        cur.close()

        cur = db.cursor()
        cur.execute("SELECT COALESCE(SUM(deposit), 0) AS v FROM residence")
        residence_deposit = _sf(cur.fetchone()['v'])
        cur.close()
        if residence_deposit:
            items.append({'item_key': 'residence', 'name': '거주 보증금', 'sub': '현금성 자산', 'value': residence_deposit})

    elif category == 'real_estate':
        cur = db.cursor()
        cur.execute("SELECT id, name, re_type, current_price FROM real_estate")
        for r in cur.fetchall():
            items.append({'item_key': f"re:{r['id']}", 'name': r['name'], 'sub': r['re_type'] or '부동산', 'value': _sf(r['current_price'])})
        cur.close()

    elif category == 'crypto':
        cur = db.cursor()
        cur.execute("SELECT id, name, symbol, current_price, quantity FROM crypto")
        for r in cur.fetchall():
            value = _sf(r['current_price']) * _sf(r['quantity'])
            items.append({'item_key': f"crypto:{r['id']}", 'name': r['name'], 'sub': r['symbol'] or '코인', 'value': value})
        cur.close()

    elif category == 'pension':
        _sync_pension_accounts(db)
        cur = db.cursor()
        cur.execute("SELECT id, name, pension_type, institution, accumulated FROM pension")
        for r in cur.fetchall():
            items.append({'item_key': f"pension:{r['id']}", 'name': r['name'], 'sub': r['institution'] or r['pension_type'] or '연금', 'value': _sf(r['accumulated'])})
        cur.close()

    return [it for it in items if it['value']]


def _save_asset_item_snapshots(db, today_str, ex_rate):
    """자산군별 개별 항목의 오늘자 평가금액을 asset_item_snapshots에 upsert."""
    cur = db.cursor()
    for category in ('stocks', 'cash', 'real_estate', 'crypto', 'pension'):
        for it in _compute_asset_class_items(db, category, ex_rate):
            cur.execute("""
                INSERT INTO asset_item_snapshots (day, category, item_key, name, sub, value)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (day, category, item_key) DO UPDATE SET
                    name=excluded.name, sub=excluded.sub, value=excluded.value
            """, (today_str, category, it['item_key'], it['name'], it['sub'], it['value']))
    cur.close()


def _save_daily_snapshot(db):
    """
    오늘 날짜의 순자산을 계산하여 daily_snapshots에 upsert.
    대시보드 또는 tech-tree 조회 시 자동 호출되어 매일 1회 기록됨.
    """
    today_str = date.today().isoformat()
    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    stocks_val, _, etf_val, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price * quantity),0) FROM crypto")
    crypto_val = float(cur.fetchone()[0] or 0)
    cur.close()
    
    # 매수 진행 단계와 무관하게 매물별로 지금 기입된 시세(current_price)를 그대로 합산
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price), 0) FROM real_estate")
    re_total_price = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("""
    SELECT COALESCE(SUM(deposit), 0) FROM tenant_contracts
    WHERE id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    re_total_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(deposit), 0) FROM residence")
    residence_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    re_val = re_total_price

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM cash_deposits")
    cash_val = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(accumulated),0) FROM pension")
    pension_val = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(remaining),0) FROM loans")
    loan_total = float(cur.fetchone()[0] or 0)
    cur.close()

    cash_int = int(cash_val or 0) + int(residence_deposit or 0)
    stocks_int = int(stocks_val or 0) + int(etf_val or 0)
    re_int = int(re_val or 0)
    crypto_int = int(crypto_val or 0)
    pension_int = int(pension_val or 0)

    # 총자산 = 각 자산군의 현재값을 그대로 합산 (대출·보증금 등 상계 없음)
    total = cash_int + stocks_int + re_int + crypto_int + pension_int
    # 순자산 = 총자산에서 대출 잔액과 세입자 보증금(전세자금 등)을 제외
    net_worth = total - int(loan_total or 0) - int(re_total_deposit or 0)

    cur = db.cursor()
    cur.execute("""
        INSERT INTO daily_snapshots (day, cash, stocks, real_estate, crypto, pension, total, net_worth, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (day) DO UPDATE SET
            cash=excluded.cash, stocks=excluded.stocks,
            real_estate=excluded.real_estate, crypto=excluded.crypto,
            pension=excluded.pension, total=excluded.total,
            net_worth=excluded.net_worth, updated_at=excluded.updated_at
    """, (today_str, cash_int, stocks_int, re_int, crypto_int, pension_int, total, net_worth))
    cur.close()

    _save_asset_item_snapshots(db, today_str, ex_rate)


@app.route('/api/networth-history')
def api_networth_history():
    """
    순자산 변화 이력 반환. 모든 기간 daily_snapshots 기반.

    daily   → 최근 90일 (1행=1일)
    weekly  → 최근 52주, 주별 마지막 행
    monthly → 최근 24개월, 월별 마지막 행
    yearly  → 최근 10년, 연별 마지막 행
    """
    period = request.args.get('period', 'daily')
    try:
        days = int(request.args.get('days', 7))
        if days not in (7, 15, 30):
            days = 7
    except (ValueError, TypeError):
        days = 7
    db     = get_db()
    cur    = db.cursor()

    asset_cols = "cash, stocks, real_estate, crypto, pension"
    asset_lag  = "LAG(cash) OVER (ORDER BY {o}), LAG(stocks) OVER (ORDER BY {o}), LAG(real_estate) OVER (ORDER BY {o}), LAG(crypto) OVER (ORDER BY {o}), LAG(pension) OVER (ORDER BY {o})"

    if period == 'daily':
        cur.execute("""
            WITH base AS (
                SELECT day, net_worth, cash, stocks, real_estate, crypto, pension
                FROM daily_snapshots
                WHERE day >= CURRENT_DATE - INTERVAL '{days} days'
            )
            SELECT
                day::text AS label,
                net_worth,
                cash, stocks, real_estate, crypto, pension,
                net_worth - COALESCE(LAG(net_worth) OVER (ORDER BY day), net_worth) AS change_amt,
                ROUND(COALESCE(
                    (net_worth - LAG(net_worth) OVER (ORDER BY day))::numeric
                    / NULLIF(LAG(net_worth) OVER (ORDER BY day), 0) * 100, 0
                ), 2) AS change_pct,
                COALESCE(LAG(cash)        OVER (ORDER BY day), cash)        AS prev_cash,
                COALESCE(LAG(stocks)      OVER (ORDER BY day), stocks)      AS prev_stocks,
                COALESCE(LAG(real_estate) OVER (ORDER BY day), real_estate) AS prev_real_estate,
                COALESCE(LAG(crypto)      OVER (ORDER BY day), crypto)      AS prev_crypto,
                COALESCE(LAG(pension)     OVER (ORDER BY day), pension)     AS prev_pension
            FROM base
            ORDER BY day
        """.format(days=days))

    elif period == 'weekly':
        cur.execute("""
            WITH weekly AS (
                SELECT
                    DATE_TRUNC('week', day)::date AS week_start,
                    net_worth, cash, stocks, real_estate, crypto, pension,
                    ROW_NUMBER() OVER (PARTITION BY DATE_TRUNC('week', day) ORDER BY day DESC) AS rn
                FROM daily_snapshots
                WHERE day >= CURRENT_DATE - INTERVAL '52 weeks'
            )
            SELECT
                week_start::text AS label,
                net_worth, cash, stocks, real_estate, crypto, pension,
                net_worth - COALESCE(LAG(net_worth) OVER (ORDER BY week_start), net_worth) AS change_amt,
                ROUND(COALESCE(
                    (net_worth - LAG(net_worth) OVER (ORDER BY week_start))::numeric
                    / NULLIF(LAG(net_worth) OVER (ORDER BY week_start), 0) * 100, 0
                ), 2) AS change_pct,
                COALESCE(LAG(cash)        OVER (ORDER BY week_start), cash)        AS prev_cash,
                COALESCE(LAG(stocks)      OVER (ORDER BY week_start), stocks)      AS prev_stocks,
                COALESCE(LAG(real_estate) OVER (ORDER BY week_start), real_estate) AS prev_real_estate,
                COALESCE(LAG(crypto)      OVER (ORDER BY week_start), crypto)      AS prev_crypto,
                COALESCE(LAG(pension)     OVER (ORDER BY week_start), pension)     AS prev_pension
            FROM weekly
            WHERE rn = 1
            ORDER BY week_start
        """)

    elif period == 'monthly':
        cur.execute("""
            WITH monthly AS (
                SELECT
                    TO_CHAR(day, 'YYYY-MM') AS ym,
                    net_worth, cash, stocks, real_estate, crypto, pension,
                    ROW_NUMBER() OVER (PARTITION BY TO_CHAR(day, 'YYYY-MM') ORDER BY day DESC) AS rn
                FROM daily_snapshots
                WHERE day >= CURRENT_DATE - INTERVAL '24 months'
            )
            SELECT
                ym AS label,
                net_worth, cash, stocks, real_estate, crypto, pension,
                net_worth - COALESCE(LAG(net_worth) OVER (ORDER BY ym), net_worth) AS change_amt,
                ROUND(COALESCE(
                    (net_worth - LAG(net_worth) OVER (ORDER BY ym))::numeric
                    / NULLIF(LAG(net_worth) OVER (ORDER BY ym), 0) * 100, 0
                ), 2) AS change_pct,
                COALESCE(LAG(cash)        OVER (ORDER BY ym), cash)        AS prev_cash,
                COALESCE(LAG(stocks)      OVER (ORDER BY ym), stocks)      AS prev_stocks,
                COALESCE(LAG(real_estate) OVER (ORDER BY ym), real_estate) AS prev_real_estate,
                COALESCE(LAG(crypto)      OVER (ORDER BY ym), crypto)      AS prev_crypto,
                COALESCE(LAG(pension)     OVER (ORDER BY ym), pension)     AS prev_pension
            FROM monthly
            WHERE rn = 1
            ORDER BY ym
        """)

    elif period == 'yearly':
        cur.execute("""
            WITH yearly AS (
                SELECT
                    TO_CHAR(day, 'YYYY') AS yr,
                    net_worth, cash, stocks, real_estate, crypto, pension,
                    ROW_NUMBER() OVER (PARTITION BY TO_CHAR(day, 'YYYY') ORDER BY day DESC) AS rn
                FROM daily_snapshots
                WHERE day >= CURRENT_DATE - INTERVAL '10 years'
            )
            SELECT
                yr AS label,
                net_worth, cash, stocks, real_estate, crypto, pension,
                net_worth - COALESCE(LAG(net_worth) OVER (ORDER BY yr), net_worth) AS change_amt,
                ROUND(COALESCE(
                    (net_worth - LAG(net_worth) OVER (ORDER BY yr))::numeric
                    / NULLIF(LAG(net_worth) OVER (ORDER BY yr), 0) * 100, 0
                ), 2) AS change_pct,
                COALESCE(LAG(cash)        OVER (ORDER BY yr), cash)        AS prev_cash,
                COALESCE(LAG(stocks)      OVER (ORDER BY yr), stocks)      AS prev_stocks,
                COALESCE(LAG(real_estate) OVER (ORDER BY yr), real_estate) AS prev_real_estate,
                COALESCE(LAG(crypto)      OVER (ORDER BY yr), crypto)      AS prev_crypto,
                COALESCE(LAG(pension)     OVER (ORDER BY yr), pension)     AS prev_pension
            FROM yearly
            WHERE rn = 1
            ORDER BY yr
        """)

    else:
        cur.close()
        db.close()
        return jsonify({'rows': [], 'summary': {'current': 0, 'change_amt': 0, 'change_pct': 0}})

    rows = cur.fetchall()
    cur.close()
    db.close()

    valid = [r for r in rows if r['net_worth'] is not None]
    first_nw   = float(valid[0]['net_worth'])  if valid else 0
    current_nw = float(valid[-1]['net_worth']) if valid else 0
    total_change     = current_nw - first_nw
    total_change_pct = round(total_change / first_nw * 100, 2) if first_nw else 0

    return jsonify({
        'rows': rows_to_list(rows),
        'summary': {
            'current':    current_nw,
            'change_amt': total_change,
            'change_pct': total_change_pct,
        }
    })


@app.route('/api/asset-class-item-diff')
def api_asset_class_item_diff():
    """
    순자산 차트의 자산군 카드(주식·ETF/현금/부동산/코인/연금) 클릭 시,
    그 시점 기준으로 어떤 개별 항목이 얼마나 변동했는지 asset_item_snapshots에서
    가장 가까운 두 스냅샷을 비교해 반환한다. (스냅샷이 쌓이기 전 과거 날짜는
    항목별 이력이 없을 수 있음 — has_history=False)
    """
    category = request.args.get('category', '')
    day_param = request.args.get('day', '')
    if category not in ('stocks', 'cash', 'real_estate', 'crypto', 'pension') or not day_param:
        return jsonify({'error': 'invalid params'}), 400

    # 차트 라벨은 기간에 따라 'YYYY-MM-DD'(일/주간), 'YYYY-MM'(월간), 'YYYY'(연간) 형태라
    # 실제 날짜 비교가 가능하도록 해당 기간의 마지막 날짜로 정규화한다.
    if re.match(r'^\d{4}-\d{2}-\d{2}$', day_param):
        day = day_param
    elif re.match(r'^\d{4}-\d{2}$', day_param):
        y, m = (int(x) for x in day_param.split('-'))
        day = f"{y:04d}-{m:02d}-{_cal.monthrange(y, m)[1]:02d}"
    elif re.match(r'^\d{4}$', day_param):
        day = f"{day_param}-12-31"
    else:
        return jsonify({'items': [], 'has_history': False})

    db = get_db()
    cur = db.cursor()

    cur.execute("SELECT MAX(day) AS d FROM asset_item_snapshots WHERE category=%s AND day<=%s", (category, day))
    cur_day = cur.fetchone()['d']
    if not cur_day:
        cur.close()
        db.close()
        return jsonify({'items': [], 'has_history': False})

    cur.execute("SELECT MAX(day) AS d FROM asset_item_snapshots WHERE category=%s AND day<%s", (category, cur_day))
    prev_day = cur.fetchone()['d']

    cur.execute("SELECT item_key, name, sub, value FROM asset_item_snapshots WHERE category=%s AND day=%s", (category, cur_day))
    cur_items = {r['item_key']: r for r in cur.fetchall()}

    prev_items = {}
    if prev_day:
        cur.execute("SELECT item_key, name, sub, value FROM asset_item_snapshots WHERE category=%s AND day=%s", (category, prev_day))
        prev_items = {r['item_key']: r for r in cur.fetchall()}

    cur.close()
    db.close()

    result = []
    for key in set(cur_items) | set(prev_items):
        c = cur_items.get(key)
        p = prev_items.get(key)
        cur_val  = float(c['value']) if c else 0.0
        prev_val = float(p['value']) if p else 0.0
        diff = cur_val - prev_val
        if not diff:
            continue
        src = c or p
        result.append({'name': src['name'], 'sub': src['sub'], 'value': cur_val, 'diff': diff})

    result.sort(key=lambda it: -abs(it['diff']))

    return jsonify({
        'items': result,
        'has_history': bool(prev_day),
        'cur_day':  cur_day.isoformat()  if cur_day  else None,
        'prev_day': prev_day.isoformat() if prev_day else None,
    })


@app.route('/api/etf-invest-plan', methods=['POST'])
def api_etf_invest_plan():
    """
    지수/레버리지 ETF 분할매수 계획 계산.
    """
    d = request.json or {}
    etf_id       = d.get('etf_id')
    strategy     = d.get('strategy', 'dca')
    total_budget = float(d.get('total_budget', 0))
    periods      = int(d.get('periods', 12))
    step         = float(d.get('drawdown_step', 5))
    split_count  = int(d.get('split_count', 5))
    
    db = get_db()
    
    # 현재가 조회
    if etf_id:
        cur = db.cursor()
        cur.execute("SELECT name, ticker, current_price FROM etf WHERE id=%s", (etf_id,))
        row = cur.fetchone(); cur.close()
        current_price = float(d.get('current_price') or (row['current_price'] if row else 1) or 1)
        etf_name = row['name'] if row else ''
    else:
        current_price = float(d.get('current_price', 1))
        etf_name = d.get('etf_name', '')
    
    db.close()
    
    plan = []
    
    if strategy == 'dca':
        # ── 정액 분할매수 ──
        monthly_amount = total_budget / periods
        for i in range(periods):
            plan.append({
                'step':        i + 1,
                'label':       f"{i + 1}개월차",
                'trigger':     '매월 정기',
                'amount':      round(monthly_amount),
                'price':       round(current_price),  # DCA는 가격 무관
                'shares':      round(monthly_amount / current_price, 4),
                'cumulative':  round(monthly_amount * (i + 1)),
                'drawdown_pct': 0,
            })
    
    elif strategy == 'drawdown':
        # ── 하락률 비례 역피라미딩 ──
        # 가중치: 1구간=10%, 이후 매 구간마다 균등 배분 증가
        # 총합이 100%가 되도록 정규화
        raw_weights = [1]
        for i in range(1, split_count):
            raw_weights.append(raw_weights[-1] * 1.5)  # 1.5배씩 증가
        total_w = sum(raw_weights)
        weights = [w / total_w for w in raw_weights]
        
        cumulative = 0
        for i in range(split_count):
            dd_pct = i * step  # 하락률 (0, 5, 10, 15, 20, ...)
            trigger_price = round(current_price * (1 - dd_pct / 100))
            amount = round(total_budget * weights[i])
            cumulative += amount
            plan.append({
                'step':         i + 1,
                'label':        f"{'현재가' if i == 0 else f'-{dd_pct:.0f}% 하락 시'}",
                'trigger':      f"{'즉시 매수' if i == 0 else f'{trigger_price:,}원 이하'}",
                'trigger_price': trigger_price,
                'drawdown_pct': dd_pct,
                'weight_pct':   round(weights[i] * 100, 1),
                'amount':       amount,
                'price':        trigger_price,
                'shares':       round(amount / trigger_price, 4) if trigger_price > 0 else 0,
                'cumulative':   cumulative,
            })
    
    # 요약 정보
    total_shares = sum(p['shares'] for p in plan)
    avg_price    = round(total_budget / total_shares) if total_shares > 0 else 0
    
    return jsonify({
        'etf_name':     etf_name,
        'strategy':     strategy,
        'total_budget': round(total_budget),
        'plan':         plan,
        'summary': {
            'total_shares': round(total_shares, 4),
            'avg_price':    avg_price,
            'breakeven':    avg_price,  # 평균단가 = 손익분기점
        }
    })


# ── [NEW] 생애주기별 자산 시뮬레이터 페이지 및 API ───────────────────
@app.route('/lifecycle')
def lifecycle():
    return render_template('lifecycle.html')


@app.route('/api/lifecycle-profile', methods=['GET', 'POST'])
def api_lifecycle_profile():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM lifecycle_profile ORDER BY id")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
        "INSERT INTO lifecycle_profile (role, name, birth_year) VALUES (%s,%s,%s)",
        (d.get('role'), d.get('name'), d.get('birth_year'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/lifecycle-profile/<int:rid>', methods=['PUT', 'DELETE'])
def api_lifecycle_profile_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM lifecycle_profile WHERE id=%s", (rid,))
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
        "UPDATE lifecycle_profile SET role=%s, name=%s, birth_year=%s WHERE id=%s",
        (d.get('role'), d.get('name'), d.get('birth_year'), rid)
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/lifecycle-events', methods=['GET', 'POST'])
def api_lifecycle_events():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM lifecycle_events ORDER BY event_year, id")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
        "INSERT INTO lifecycle_events (event_year, event_type, asset_name, amount, memo) "
        "VALUES (%s,%s,%s,%s,%s)",
        (d.get('event_year'), d.get('event_type'),
         d.get('asset_name'), d.get('amount', 0), d.get('memo'))
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/lifecycle-events/<int:rid>', methods=['PUT', 'DELETE'])
def api_lifecycle_events_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM lifecycle_events WHERE id=%s", (rid,))
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("""
        UPDATE lifecycle_events 
        SET event_year=%s, event_type=%s, asset_name=%s, amount=%s, memo=%s 
        WHERE id=%s
    """, (d.get('event_year'), d.get('event_type'), d.get('asset_name'), d.get('amount', 0), d.get('memo'), rid))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/lifecycle-settings', methods=['GET', 'POST'])
def api_lifecycle_settings():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM lifecycle_settings LIMIT 1")
        row = cur.fetchone()
        cur.close()
        db.close()
        return jsonify(dict(row) if row else {})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("""
        UPDATE lifecycle_settings SET
            sim_years=%s, annual_return_stocks=%s, annual_return_re=%s,
            annual_return_cash=%s, annual_return_pension=%s, annual_expense_growth=%s,
            override_annual_inflow=%s, updated_at=CURRENT_TIMESTAMP
        WHERE id=1
    """, (
        d.get('sim_years', 30), d.get('annual_return_stocks', 7.00),
        d.get('annual_return_re', 3.00), d.get('annual_return_cash', 2.00),
        d.get('annual_return_pension', 3.00),
        d.get('annual_expense_growth', 2.00), d.get('override_annual_inflow')
    ))
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


@app.route('/api/lifecycle-simulate')
def api_lifecycle_simulate():
    db = get_db()
    today = date.today()
    current_year = today.year

    # ── 1. 시뮬레이션 설정 로드 ──
    cur = db.cursor()
    cur.execute("SELECT * FROM lifecycle_settings LIMIT 1")
    settings = dict(cur.fetchone() or {})
    cur.close()
    
    sim_years    = settings.get('sim_years', 30)
    r_stocks     = float(settings.get('annual_return_stocks', 7.00)) / 100
    r_re         = float(settings.get('annual_return_re', 3.00)) / 100
    r_cash       = float(settings.get('annual_return_cash', 2.00)) / 100
    r_pension    = float(settings.get('annual_return_pension', 3.00)) / 100
    exp_growth   = float(settings.get('annual_expense_growth', 2.00)) / 100
    override_inflow = settings.get('override_annual_inflow')

    # ── 2. 현재 자산 기준점 ──
    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    stocks_val, _, etf_val, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM cash_deposits")
    base_cash = float(cur.fetchone()[0] or 0)
    cur.close()

    base_stocks = float(stocks_val or 0) + float(etf_val or 0)

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price * quantity),0) FROM crypto")
    base_crypto = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price), 0) FROM real_estate")
    re_total_price = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("""
    SELECT COALESCE(SUM(deposit), 0) FROM tenant_contracts
    WHERE id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    re_total_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(deposit), 0) FROM residence")
    residence_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    # 대시보드와 동일한 기준: 부동산은 현재가(+거주보증금) 그대로 반영하고,
    # 세입자 보증금은 대출과 함께 순자산 계산에서만 부채로 차감한다 (base_tenant_deposit).
    base_re = re_total_price + residence_deposit
    base_tenant_deposit = re_total_deposit

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(accumulated),0) FROM pension")
    base_pension = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(monthly_payment),0) FROM pension")
    base_pension_monthly = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(remaining),0) FROM loans")
    base_loans = float(cur.fetchone()[0] or 0)
    cur.close()

    # ── 3. 연평균 유입속도 (순유입: 수입 - 지출) ──
    if override_inflow is not None:
        annual_net_inflow = float(override_inflow)
        monthly_exp_avg = 0.0
        monthly_card_avg = 0.0
        loan_repayment = 0.0
    else:
        avg = _calc_annual_avg_income(db)
        avg_exp = _calc_annual_avg_expense(db)
        monthly_exp_avg  = avg_exp['budget_monthly_avg']
        monthly_card_avg = avg_exp['card_monthly_avg']
        loan_repayment   = avg_exp['loan_monthly']

        annual_net_inflow = (avg['labor_annual'] + avg['passive_annual']) - avg_exp['expense_annual']

    # ── 4. 이벤트 로드 ──
    cur = db.cursor()
    cur.execute("SELECT * FROM lifecycle_events ORDER BY event_year, id")
    events = cur.fetchall()
    cur.close()
    event_map = {}
    for e in events:
        yr = e['event_year']
        if yr not in event_map:
            event_map[yr] = []
        event_map[yr].append(dict(e))

    # ── 5. 가족 구성 ──
    cur = db.cursor()
    cur.execute("SELECT * FROM lifecycle_profile ORDER BY id")
    family = cur.fetchall()
    cur.close()

    # ── 6. 연도별 시뮬레이션 루프 ──
    result = []
    
    cash    = base_cash
    stocks  = base_stocks
    re      = base_re
    crypto  = base_crypto
    pension = base_pension
    loans   = base_loans
    tenant_deposit = base_tenant_deposit

    retired = False

    for i in range(sim_years + 1):
        year = current_year + i

        family_ages = [
            {
                'name': m['name'],
                'role': m['role'],
                'age':  year - m['birth_year']
            }
            for m in family
        ]

        year_events = event_map.get(year, [])
        event_cash_delta = 0
        for evt in year_events:
            etype  = evt['event_type']
            amount = float(evt['amount'] or 0)
            if etype == 'sell_realestate':
                # 부동산 매도(re -> cash)는 보유 부동산 전체를 처분하는 것으로 간주한다.
                # 매도가에서 대출 잔액과 세입자 보증금(전세 등)을 먼저 정산하고
                # 남은 순수익만 현금으로 들어온다. 부동산/대출/보증금은 모두 0으로 정리.
                net_cash = amount - loans - tenant_deposit
                cash += net_cash
                event_cash_delta += net_cash
                re = 0.0
                loans = 0.0
                tenant_deposit = 0.0
            elif etype == 'sell_stock':
                stocks -= amount
                cash   += amount
                event_cash_delta += amount
            elif etype == 'buy_asset':
                cash   -= amount
                stocks += amount
                event_cash_delta -= amount
            elif etype == 'buy_realestate':
                # 갈아타기 등으로 부동산 규모 자체가 바뀌는 경우. buy_asset과 동일하게
                # 매수가 전액이 현금에서 나가고 그만큼 부동산이 늘어나는 것으로 간주한다.
                cash -= amount
                re   += amount
                event_cash_delta -= amount
            elif etype == 'extra_income':
                cash += amount
                event_cash_delta += amount
            elif etype == 'extra_expense':
                cash -= amount
                event_cash_delta -= amount
            elif etype == 'loan_payoff':
                cash -= amount
                loans = max(0.0, loans - amount)
                event_cash_delta -= amount
            elif etype == 'retire':
                retired = True

        current_year_inflow = annual_net_inflow
        if retired:
            if override_inflow is None:
                avg = _calc_annual_avg_income(db)
                current_year_inflow = avg['passive_annual'] - (monthly_exp_avg + monthly_card_avg + loan_repayment) * 12

        total = cash + stocks + re + crypto + pension
        net   = total - loans - tenant_deposit

        result.append({
            'year':         year,
            'family_ages':  family_ages,
            'cash':         round(cash),
            'stocks':       round(stocks),
            'real_estate':  round(re),
            'crypto':       round(crypto),
            'pension':      round(pension),
            'loans':        round(loans),
            'tenant_deposit': round(tenant_deposit),
            'total_assets': round(total),
            'net_worth':    round(net),
            'events':       year_events,
            'event_cash_delta': round(event_cash_delta),
        })

        if i < sim_years:
            cash    = cash    * (1 + r_cash)    + current_year_inflow
            stocks  = stocks  * (1 + r_stocks)
            re      = re      * (1 + r_re)
            crypto  = crypto  * (1 + r_stocks)
            pension = pension * (1 + r_pension) + base_pension_monthly * 12
            annual_net_inflow *= (1 - exp_growth)

    db.close()
    return jsonify({
        'simulation':      result,
        'annual_net_inflow': round(annual_net_inflow),
        'settings':        settings,
    })


# ── API: 대시보드 집계 ───────────────────────────────────────
@app.route('/api/dashboard')
@cache.cached(timeout=120, query_string=True)
def api_dashboard():
    try:
        return _retry_on_db_error(_api_dashboard_inner)()
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 200

def _api_dashboard_inner():
    db = get_db()
    today = date.today()
    year  = request.args.get('year',  today.strftime('%Y'))
    month = request.args.get('month', today.strftime('%m'))
    ym    = f"{year}-{month.zfill(2)}"

    # 소득 현황 (오늘 이후 날짜의 반복 수입 등은 제외)
    # 근로소득: 급여, 사업소득
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) FROM income "
    "WHERE to_char(date::date, 'YYYY-MM') = %s AND category IN ('급여', '사업소득') AND date <= CURRENT_DATE",
    (ym,)
    )
    labor_inc = cur.fetchone()[0]
    cur.close()

    # 자생소득: 그 외 모든 수입
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) FROM income "
    "WHERE to_char(date::date, 'YYYY-MM') = %s AND category NOT IN ('급여', '사업소득') AND date <= CURRENT_DATE",
    (ym,)
    )
    passive_inc = cur.fetchone()[0]
    cur.close()

    # 이번달 수입 합계
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) as total FROM income WHERE to_char(date::date, 'YYYY-MM') = %s AND date <= CURRENT_DATE", (ym,)
    )
    income_total = cur.fetchone()['total']
    cur.close()

    # 이번달 지출 합계
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) as total FROM budget WHERE to_char(date::date, 'YYYY-MM') = %s AND date <= CURRENT_DATE", (ym,)
    )
    expense_total = cur.fetchone()['total']
    cur.close()

    # 이번달 카드 지출
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) as total FROM card_tx WHERE to_char(date::date, 'YYYY-MM') = %s AND date <= CURRENT_DATE AND budget_id IS NULL", (ym,)
    )
    card_total = cur.fetchone()['total']
    cur.close()

    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    stocks_val, stocks_cost, etf_val, etf_cost = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)

    # 코인 평가액
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(current_price * quantity),0) as val FROM crypto"
    )
    crypto_val = float(cur.fetchone()['val'] or 0)
    cur.close()

    # 부동산 현재가 — 매수 진행 단계와 무관하게 매물별로 지금 기입된 시세(current_price)를 그대로 합산
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price), 0) as v FROM real_estate")
    re_total_price = float(cur.fetchone()['v'] or 0)
    cur.close()

    # 세입자 보증금 (순자산 계산 시에만 부채로 차감)
    cur = db.cursor()
    cur.execute("""
    SELECT COALESCE(SUM(deposit), 0) FROM tenant_contracts
    WHERE id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    re_total_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    # 내가 거주 중인 곳에 낸 보증금 (돌려받을 자산이므로 총자산에 더함)
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(deposit), 0) FROM residence")
    residence_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    # 연금 누적액
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(accumulated),0) as val FROM pension"
    )
    pension_val = float(cur.fetchone()['val'] or 0)
    cur.close()

    # 현금/예금
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(amount),0) as val FROM cash_deposits"
    )
    cash_val = float(cur.fetchone()['val'] or 0)
    cur.close()

    # 부동산 거래 단계 조정: 매도 진행 중인 물건은 매도 확정 전까지 시세 전액이 계속
    # current_price에 잡히므로, 이미 받은 매도대금만큼 빼주지 않으면 "매도대금(현금)"과
    # "물건 시세"가 동시에 이중 계상된다. buy_paid는 참고용 정보로만 계산하고 총자산에는
    # 반영하지 않는다 (current_price를 그대로 쓰므로 매수대금을 또 더하면 이중 계상됨).
    sell_received = 0.0
    buy_paid = 0.0
    try:
        cur = db.cursor()
        cur.execute("""
            SELECT direction, COALESCE(SUM(amount),0) as total
            FROM real_estate_payments
            WHERE actual_date IS NOT NULL AND actual_date <= CURRENT_DATE
            GROUP BY direction
        """)
        for row in cur.fetchall():
            if row['direction'] == 'sell':
                sell_received = float(row['total'])
            elif row['direction'] == 'buy':
                buy_paid = float(row['total'])
        cur.close()
    except Exception:
        db.rollback()  # 테이블 없을 때 트랜잭션 중단 상태 초기화
    re_val = re_total_price - sell_received

    # 대출 잔액
    cur = db.cursor()
    cur.execute(
    "SELECT COALESCE(SUM(remaining),0) as total FROM loans"
    )
    loan_total = float(cur.fetchone()['total'] or 0)
    cur.close()

    # 총자산 = 각 자산군에 지금 기입된 현재값을 그대로 합산 (대출·보증금 등 상계 없음)
    total_assets = stocks_val + etf_val + crypto_val + re_val + pension_val + cash_val + residence_deposit
    # 순자산 = 총자산에서 대출 잔액과, 세입자에게 돌려줘야 할 보증금(전세자금 등)을 제외
    net_worth = total_assets - loan_total - re_total_deposit

    # 이번달 수입 카테고리별
    cur = db.cursor()
    cur.execute(
    "SELECT category, SUM(amount) as total FROM income WHERE to_char(date::date, 'YYYY-MM') = %s GROUP BY category",
    (ym,)
    )
    income_by_cat = cur.fetchall()
    cur.close()

    # 이번달 지출 카테고리별
    cur = db.cursor()
    cur.execute(
    "SELECT category, SUM(amount) as total FROM budget WHERE to_char(date::date, 'YYYY-MM') = %s GROUP BY category",
    (ym,)
    )
    expense_by_cat = cur.fetchall()
    cur.close()

    # 대출 목록
    cur = db.cursor()
    cur.execute(
    "SELECT name, remaining FROM loans ORDER BY remaining DESC"
    )
    loans_list = cur.fetchall()
    cur.close()

    # 목표저축 목록 (자본주의테크트리 항목 제외)
    cur = db.cursor()
    cur.execute(
    "SELECT name, target_amount, current_amount FROM goals WHERE name != '자본주의테크트리' ORDER BY target_date"
    )
    raw_goals = cur.fetchall()
    cur.close()

    goals_list = [{'name': g['name'], 'target_amount': g['target_amount'], 'current_amount': g['current_amount']} for g in raw_goals]

    # 자본주의테크트리 목표 자산 (app_settings에서 읽기)
    cur = db.cursor()
    cur.execute("SELECT value FROM app_settings WHERE key = 'techTreeTarget'")
    tt_goal = cur.fetchone()
    cur.close()
    if tt_goal and tt_goal['value']:
        goals_list.append({
            'name': '자본주의테크트리 (목표 자산)',
            'target_amount': int(tt_goal['value']),
            'current_amount': int(net_worth),
        })

    # 투자 수익률 (코인 비용만 별도 조회)
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(buy_price * quantity),0) as c FROM crypto")
    crypto_cost = cur.fetchone()['c']
    cur.close()

    # 부동산 매입원가 vs 현재 시세
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(purchase_price),0) as c, COALESCE(SUM(current_price),0) as v FROM real_estate")
    re_inv_row = cur.fetchone()
    re_cost_inv   = float(re_inv_row['c'] or 0)
    re_price_now  = float(re_inv_row['v'] or 0)
    cur.close()

    # 연금 원금(역산) vs 누적액
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(accumulated),0) as val, COALESCE(SUM(accumulated * return_rate / 100.0),0) as profit FROM pension")
    p_row = cur.fetchone()
    pension_total_v    = float(p_row['val']    or 0)
    pension_profit_sum = float(p_row['profit'] or 0)
    pension_cost_inv   = pension_total_v - pension_profit_sum
    cur.close()

    try:
        _save_daily_snapshot(db)
        cur = db.cursor()
        cur.execute("""
        INSERT INTO asset_snapshots (month, cash, stocks, real_estate, crypto, pension, total, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT(month) DO UPDATE SET
        cash=excluded.cash, stocks=excluded.stocks, real_estate=excluded.real_estate,
        crypto=excluded.crypto, pension=excluded.pension, total=excluded.total,
        updated_at=excluded.updated_at
        """, (ym, cash_val, stocks_val + etf_val, re_val, crypto_val, pension_val,
        cash_val + stocks_val + etf_val + re_val + crypto_val + pension_val))
        cur.close()
        db.commit()
    except Exception as snapshot_err:
        db.rollback()
        print(f"Error saving daily snapshot in dashboard: {snapshot_err}")

    db.close()

    return jsonify({
        'income_total':    income_total,
        'expense_total':   expense_total + card_total,
        'net_worth':       net_worth,
        'total_assets':    total_assets,
        'loan_total':      loan_total,
        'asset_breakdown': {
            'stocks_and_etf': stocks_val + etf_val,  # 주식+ETF 합산 (테크트리·투자관리와 동일 기준)
            'stocks':  stocks_val,
            'etf':     etf_val,
            'crypto':  crypto_val,
            'realestate': re_val,
            'pension': pension_val,
            'cash':    cash_val,
        },
        'income_by_cat':  rows_to_list(income_by_cat),
        'expense_by_cat': rows_to_list(expense_by_cat),
        'loans':          rows_to_list(loans_list),
        'goals':          goals_list,
        'investment_returns': {
            'stocks':      {'cost': stocks_cost,   'value': stocks_val},
            'etf':         {'cost': etf_cost,       'value': etf_val},
            'crypto':      {'cost': crypto_cost,    'value': crypto_val},
            'real_estate': {'cost': re_cost_inv,    'value': re_price_now},
            'pension':     {'cost': pension_cost_inv, 'value': pension_total_v},
        },
        'payment_adjustments': {
            'sell_received': sell_received,
            'buy_paid': buy_paid,
            'has_active': sell_received > 0 or buy_paid > 0,
        },
    })


def _calc_annual_avg_income(db):
    """
    실제 기록이 있는 월의 평균을 기준으로 연환산 수입을 계산한다.
    
    반환값:
      labor_monthly_avg   : 월평균 근로소득 (급여+사업소득)
      passive_monthly_avg : 월평균 자생소득 (나머지 수입)
      labor_annual        : 연환산 근로소득 (× 12)
      passive_annual      : 연환산 자생소득 (× 12)
      labor_months        : 집계에 사용된 월 수 (신뢰도 지표)
      passive_months      : 집계에 사용된 월 수 (신뢰도 지표)
    """
    # ── 근로소득: 월별 합계를 구하고, 합계 > 0인 월만 평균에 포함 ──
    cur = db.cursor()
    cur.execute("""
        SELECT 
            to_char(date::date, 'YYYY-MM') AS ym,
            SUM(amount) AS monthly_total
        FROM income
        WHERE category IN ('급여', '사업소득')
          AND date <= CURRENT_DATE           -- 미래 사전등록 수입 제외
        GROUP BY ym
        HAVING SUM(amount) > 0              -- 0인 달은 제외 (데이터 없는 달과 동일 취급)
        ORDER BY ym DESC
        LIMIT 12                            -- 최근 12개월 이내만 사용 (이직/폐업 등 과거 왜곡 방지)
    """)
    labor_rows = cur.fetchall()
    cur.close()

    if labor_rows:
        labor_monthly_avg = sum(r['monthly_total'] for r in labor_rows) / len(labor_rows)
    else:
        labor_monthly_avg = 0

    # ── 자생소득: 동일 방식 ──
    cur = db.cursor()
    cur.execute("""
        SELECT 
            to_char(date::date, 'YYYY-MM') AS ym,
            SUM(amount) AS monthly_total
        FROM income
        WHERE category NOT IN ('급여', '사업소득')
          AND date <= CURRENT_DATE
        GROUP BY ym
        HAVING SUM(amount) > 0
        ORDER BY ym DESC
        LIMIT 12
    """)
    passive_rows = cur.fetchall()
    cur.close()

    # 부동산 임대 수입은 매달 고정으로 발생하므로 그대로 합산
    cur = db.cursor()
    cur.execute("""
        SELECT COALESCE(SUM(monthly_rent), 0)
        FROM tenant_contracts
        WHERE contract_type = '월세'
          AND id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    rental_monthly = cur.fetchone()[0]
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT COALESCE(SUM(deposit * 0.04 / 12), 0)
        FROM tenant_contracts
        WHERE contract_type = '전세'
          AND id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    leverage_monthly = cur.fetchone()[0]
    cur.close()

    if passive_rows:
        passive_monthly_avg = sum(r['monthly_total'] for r in passive_rows) / len(passive_rows)
    else:
        passive_monthly_avg = 0

    passive_monthly_avg += (rental_monthly + leverage_monthly)

    return {
        'labor_monthly_avg':   round(labor_monthly_avg),
        'passive_monthly_avg': round(passive_monthly_avg),
        'labor_annual':        round(labor_monthly_avg * 12),
        'passive_annual':      round(passive_monthly_avg * 12),
        'labor_months':        len(labor_rows),
        'passive_months':      len(passive_rows),
    }


def _calc_annual_avg_expense(db):
    """
    최근 12개월 중 실제 기록이 있는 달의 평균으로 연환산 지출을 계산한다.
    (가계부 + 카드지출(가계부에 이미 잡힌 건 제외) + 대출 월 상환액)
    생애주기 시뮬레이터(annual_expense_est)와 동일한 산출 기준을 공유한다.
    """
    cur = db.cursor()
    cur.execute("""
        SELECT COALESCE(AVG(monthly_exp),0) FROM (
            SELECT to_char(date::date,'YYYY-MM') as ym, SUM(amount) as monthly_exp
            FROM budget
            WHERE date >= CURRENT_DATE - INTERVAL '12 months'
            GROUP BY ym
        ) sub
    """)
    monthly_exp_avg = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT COALESCE(AVG(monthly_card),0) FROM (
            SELECT to_char(date::date,'YYYY-MM') as ym, SUM(amount) as monthly_card
            FROM card_tx
            WHERE date >= CURRENT_DATE - INTERVAL '12 months' AND budget_id IS NULL
            GROUP BY ym
        ) sub
    """)
    monthly_card_avg = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(monthly_payment), 0) FROM loans")
    loan_repayment = float(cur.fetchone()[0] or 0)
    cur.close()

    monthly_total = monthly_exp_avg + monthly_card_avg + loan_repayment
    return {
        'budget_monthly_avg': round(monthly_exp_avg),
        'card_monthly_avg':   round(monthly_card_avg),
        'loan_monthly':       round(loan_repayment),
        'expense_monthly_avg': round(monthly_total),
        'expense_annual':      round(monthly_total * 12),
    }


def _calc_net_annual_inflow(db):
    """월평균 (근로+자생소득) − 월평균 지출을 연환산한 "실질 순유입".
    소득이 매달 들쭉날쭉해도 최근 기록이 있는 달들의 평균을 쓰므로 안정적이다.
    대시보드 KPI, 테크트리 물탱크 유입 속도, 생애주기 시뮬레이터가 모두 이 값을 공유한다."""
    avg_income  = _calc_annual_avg_income(db)
    avg_expense = _calc_annual_avg_expense(db)
    net_annual = (avg_income['labor_annual'] + avg_income['passive_annual']) - avg_expense['expense_annual']
    return {
        'income':     avg_income,
        'expense':    avg_expense,
        'net_annual': round(net_annual),
    }


@app.route('/api/tech-tree-data')
@cache.cached(timeout=180)
def api_tech_tree_data():
    try:
        return _retry_on_db_error(_api_tech_tree_data_inner)()
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500

def _api_tech_tree_data_inner():
    db = get_db()
    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    stocks_val, _, etf_val, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)

    today = date.today()
    ym = today.strftime('%Y-%m')
    
    # 인덱스 친화적인 날짜 범위 계산
    ym_start = today.strftime('%Y-%m-01')
    if today.month == 12:
        ym_end = date(today.year + 1, 1, 1).strftime('%Y-%m-01')
    else:
        ym_end = date(today.year, today.month + 1, 1).strftime('%Y-%m-01')

    # 단일 CTE 쿼리로 여러 집계 데이터 일괄 조회
    cur = db.cursor()
    cur.execute("""
    WITH
        crypto_val AS (SELECT COALESCE(SUM(current_price * quantity), 0) AS val FROM crypto),
        re_total_price AS (SELECT COALESCE(SUM(current_price), 0) AS val FROM real_estate),
        re_total_deposit AS (
            SELECT COALESCE(SUM(deposit), 0) AS val FROM tenant_contracts
            WHERE id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
        ),
        residence_deposit AS (SELECT COALESCE(SUM(deposit), 0) AS val FROM residence),
        cash_val AS (SELECT COALESCE(SUM(amount), 0) AS val FROM cash_deposits),
        pension_val AS (SELECT COALESCE(SUM(accumulated), 0) AS val FROM pension),
        
        labor_inc AS (
            SELECT COALESCE(SUM(amount), 0) AS val FROM income
            WHERE date >= %s AND date < %s AND category IN ('급여', '사업소득') AND date <= CURRENT_DATE
        ),
        passive_inc AS (
            SELECT COALESCE(SUM(amount), 0) AS val FROM income
            WHERE date >= %s AND date < %s AND category NOT IN ('급여', '사업소득') AND date <= CURRENT_DATE
        ),
        
        rental_inc AS (
            SELECT COALESCE(SUM(monthly_rent), 0) AS val FROM tenant_contracts
            WHERE contract_type = '월세'
              AND id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
        ),
        leverage_inc AS (
            SELECT COALESCE(SUM(deposit * 0.04 / 12), 0) AS val FROM tenant_contracts
            WHERE contract_type = '전세'
              AND id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
        ),
        expense_total AS (
            SELECT COALESCE(SUM(amount), 0) AS val FROM budget WHERE date >= %s AND date < %s
        ),
        card_total AS (
            SELECT COALESCE(SUM(amount), 0) AS val FROM card_tx WHERE date >= %s AND date < %s AND budget_id IS NULL
        ),
        loan_repayment AS (SELECT COALESCE(SUM(monthly_payment), 0) AS val FROM loans),
        loan_total AS (SELECT COALESCE(SUM(remaining), 0) AS val FROM loans),
        
        s_buy AS (
            SELECT COALESCE(SUM(price*quantity), 0) AS val FROM stock_tx 
            WHERE tx_date >= %s AND tx_date < %s AND tx_type IN ('buy','매수') AND NOT is_opening
        ),
        s_sell AS (
            SELECT COALESCE(SUM(price*quantity), 0) AS val FROM stock_tx
            WHERE tx_date >= %s AND tx_date < %s AND tx_type IN ('sell','매도')
        ),
        c_buy AS (
            SELECT COALESCE(SUM(buy_price*quantity), 0) AS val FROM crypto 
            WHERE buy_date >= %s AND buy_date < %s
        ),
        target_amount AS (SELECT value AS val FROM app_settings WHERE key = 'techTreeTarget')

    SELECT
        (SELECT val FROM crypto_val) AS crypto_val,
        (SELECT val FROM re_total_price) AS re_total_price,
        (SELECT val FROM re_total_deposit) AS re_total_deposit,
        (SELECT val FROM residence_deposit) AS residence_deposit,
        (SELECT val FROM cash_val) AS cash_val,
        (SELECT val FROM pension_val) AS pension_val,
        (SELECT val FROM labor_inc) AS labor_inc,
        (SELECT val FROM passive_inc) AS passive_inc,
        (SELECT val FROM rental_inc) AS rental_inc,
        (SELECT val FROM leverage_inc) AS leverage_inc,
        (SELECT val FROM expense_total) AS expense_total,
        (SELECT val FROM card_total) AS card_total,
        (SELECT val FROM loan_repayment) AS loan_repayment,
        (SELECT val FROM loan_total) AS loan_total,
        (SELECT val FROM s_buy) AS s_buy,
        (SELECT val FROM s_sell) AS s_sell,
        (SELECT val FROM c_buy) AS c_buy,
        (SELECT val FROM target_amount) AS target_amount
    """, (
        ym_start, ym_end,  # labor_inc
        ym_start, ym_end,  # passive_inc
        ym_start, ym_end,  # expense_total
        ym_start, ym_end,  # card_total
        ym_start, ym_end,  # s_buy
        ym_start, ym_end,  # s_sell
        ym_start, ym_end   # c_buy
    ))
    row = cur.fetchone()
    cur.close()

    crypto_val = float(row['crypto_val'] or 0)
    re_total_price = float(row['re_total_price'] or 0)
    re_total_deposit = float(row['re_total_deposit'] or 0)
    residence_deposit = float(row['residence_deposit'] or 0)
    # 대시보드와 동일한 기준: 부동산은 현재가(+거주보증금) 그대로 총자산에 반영하고,
    # 세입자 보증금은 대출과 함께 순자산 계산에서만 부채로 차감한다 (assets.tenant_deposit).
    re_val = re_total_price + residence_deposit

    cash_val = float(row['cash_val'] or 0)
    pension_val = float(row['pension_val'] or 0)
    labor_inc = float(row['labor_inc'] or 0)
    passive_inc = float(row['passive_inc'] or 0)
    rental_inc = float(row['rental_inc'] or 0)
    leverage_inc = float(row['leverage_inc'] or 0)
    
    passive_inc += (rental_inc + leverage_inc)

    # 당월 주식/ETF 실현손익 (FIFO 기준, 미실현 평가손익 제외)
    from collections import defaultdict as _defaultdict
    cur = db.cursor()
    cur.execute("""
        SELECT 'stock' as source, t.stock_id as asset_id, t.account_id, t.tx_date::text as tx_date,
               t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, s.ticker
        FROM stock_tx t JOIN stocks s ON s.id = t.stock_id
        ORDER BY t.stock_id, t.tx_date, t.id
    """)
    all_stock_tx = cur.fetchall()
    cur.execute("""
        SELECT 'etf' as source, t.etf_id as asset_id, t.account_id, t.tx_date::text as tx_date,
               t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, e.ticker
        FROM etf_tx t JOIN etf e ON e.id = t.etf_id
        ORDER BY t.etf_id, t.tx_date, t.id
    """)
    all_etf_tx = cur.fetchall()
    cur.close()

    tx_by_asset_tt = _defaultdict(list)
    for tx in list(all_stock_tx) + list(all_etf_tx):
        tx_by_asset_tt[(tx['source'], tx['asset_id'], tx['account_id'])].append(tx)

    stock_realized_pnl = 0.0
    for (source, asset_id, _acct), txs in tx_by_asset_tt.items():
        qty = 0.0; avg_cost = 0.0
        for tx in txs:
            tq = float(tx['quantity']); tp = float(tx['price'])
            if tx['tx_type'] in ('buy', '매수'):
                new_qty = qty + tq
                avg_cost = (qty * avg_cost + tq * tp) / new_qty if new_qty > 0 else 0.0
                qty = new_qty
            else:
                tx_ym = (tx['tx_date'] or '')[:7]
                if tx_ym == ym:
                    pnl = (tp - avg_cost) * tq - float(tx['fee'] or 0)
                    mul = ex_rate if is_foreign_ticker(tx['ticker']) else 1.0
                    stock_realized_pnl += pnl * mul
                qty = max(0.0, qty - tq)
                if qty == 0.0:
                    avg_cost = 0.0

    passive_inc += stock_realized_pnl

    # 당월 공모주 실현손익
    cur = db.cursor()
    cur.execute("""
        SELECT COALESCE(SUM(realized_pnl - COALESCE(fee, 0)), 0) AS val
        FROM ipo
        WHERE SUBSTRING(listing_date, 1, 7) = %s
    """, (ym,))
    ipo_pnl = float(cur.fetchone()[0] or 0)
    cur.close()
    passive_inc += ipo_pnl

    # 당월 코인 매도 실현손익
    try:
        cur = db.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS crypto_sell (
                id SERIAL PRIMARY KEY, sell_date DATE NOT NULL,
                name TEXT NOT NULL, pnl INTEGER DEFAULT 0,
                memo TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.commit()
        cur.execute("""
            SELECT COALESCE(SUM(pnl), 0) AS val FROM crypto_sell
            WHERE TO_CHAR(sell_date, 'YYYY-MM') = %s
        """, (ym,))
        crypto_sell_pnl = float(cur.fetchone()[0] or 0)
        cur.close()
    except Exception:
        crypto_sell_pnl = 0.0
    passive_inc += crypto_sell_pnl

    # 고정비(빨대) 합계 계산 - /api/straws 와 동일한 기준 (3개월 연속 + 편차 ±10%)
    import math as _math
    cur = db.cursor()
    cur.execute("""
        SELECT name,
               to_char(date::date, 'YYYY-MM') AS month,
               AVG(amount) AS avg_amount
        FROM budget
        WHERE date >= (CURRENT_DATE - INTERVAL '4 months')
          AND amount > 0
          AND name IS NOT NULL AND name != ''
        GROUP BY name, to_char(date::date, 'YYYY-MM')
    """)
    _straw_rows = cur.fetchall()
    cur.close()

    _name_months = {}
    for r in _straw_rows:
        _name_months.setdefault(r['name'], []).append({'month': r['month'], 'avg': float(r['avg_amount'] or 0)})

    _recent_3 = set()
    _y, _m = today.year, today.month
    for _ in range(3):
        _recent_3.add(f"{_y}-{_m:02d}")
        _m -= 1
        if _m == 0: _m = 12; _y -= 1

    straw_total = 0
    _straw_list = []
    for name, entries in _name_months.items():
        months_present = {e['month'] for e in entries}
        if not _recent_3.issubset(months_present):
            continue
        amounts = [e['avg'] for e in entries if e['month'] in _recent_3]
        if not amounts:
            continue
        mean_amt = sum(amounts) / len(amounts)
        if mean_amt <= 0:
            continue
        variance = sum((a - mean_amt) ** 2 for a in amounts) / len(amounts)
        std_dev  = _math.sqrt(variance)
        if mean_amt > 0 and (std_dev / mean_amt) > 0.10:
            continue
        straw_total += round(mean_amt)
        _straw_list.append({'name': name, 'amount': round(mean_amt)})

    expense_total = float(row['expense_total'] or 0)
    card_total = float(row['card_total'] or 0)
    loan_repayment = float(row['loan_repayment'] or 0)
    total_exp = expense_total + card_total + loan_repayment

    # [신규] 월간 변동성 계산 (이번달 순유입액 기준)
    monthly_stats = {
        'cash': {'change': (labor_inc + passive_inc) - total_exp, 'percent': 0},
        'stocks': {'change': 0, 'percent': 0},
        'real_estate': {'change': 0, 'percent': 0},
        'crypto': {'change': 0, 'percent': 0}
    }
    
    s_buy = float(row['s_buy'] or 0)
    s_sell = float(row['s_sell'] or 0)
    monthly_stats['stocks']['change'] = s_buy - s_sell
    monthly_stats['crypto']['change'] = float(row['c_buy'] or 0)

    # 변동률 계산 (현재값 대비)
    def calc_pct(val, change):
        val, change = float(val), float(change)
        prev = val - change
        return round((change / prev * 100), 1) if prev > 0 else 0
    
    monthly_stats['cash']['percent'] = calc_pct(cash_val, monthly_stats['cash']['change'])
    monthly_stats['stocks']['percent'] = calc_pct(stocks_val + etf_val, monthly_stats['stocks']['change'])
    monthly_stats['crypto']['percent'] = calc_pct(crypto_val, monthly_stats['crypto']['change'])

    # 목표 자산
    target_amount = int(row['target_amount']) if row['target_amount'] else 1000000000  # 기본 10억

    # [신규] 월별 자산 스냅샷 자동 저장/업데이트
    cur = db.cursor()
    cur.execute("""
    INSERT INTO asset_snapshots (month, cash, stocks, real_estate, crypto, pension, total, updated_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
    ON CONFLICT(month) DO UPDATE SET
    cash=excluded.cash, stocks=excluded.stocks, real_estate=excluded.real_estate,
    crypto=excluded.crypto, pension=excluded.pension, total=excluded.total,
    updated_at=excluded.updated_at
    """, (ym, cash_val, stocks_val + etf_val, re_val, crypto_val, pension_val, 
    cash_val + stocks_val + etf_val + re_val + crypto_val + pension_val))
    cur.close()
    
    try:
        _save_daily_snapshot(db)
    except Exception as snapshot_err:
        print(f"Error saving daily snapshot in tech tree: {snapshot_err}")
    db.commit()

    net_inflow = _calc_net_annual_inflow(db)
    avg_income = net_inflow['income']
    avg_expense = net_inflow['expense']

    db.close()
    return jsonify({
        'assets': {
            'cash': int(cash_val or 0),
            'stocks': int(stocks_val or 0) + int(etf_val or 0),
            'real_estate': int(re_val or 0),
            'crypto': int(crypto_val or 0),
            'pension': int(pension_val or 0),
            'loan_total': int(float(row['loan_total'] or 0)),
            'tenant_deposit': int(re_total_deposit or 0),
        },
        'income': {
            'labor': int(labor_inc or 0),
            'passive': int(passive_inc or 0),
            'stock_pnl': int(stock_realized_pnl or 0),
            'labor_annual_avg': avg_income['labor_annual'],
            'passive_annual_avg': avg_income['passive_annual'],
            'labor_months': avg_income['labor_months'],
            'passive_months': avg_income['passive_months'],
            'expense_monthly_avg': avg_expense['expense_monthly_avg'],
            'expense_annual_avg': avg_expense['expense_annual'],
            'net_annual_avg': net_inflow['net_annual'],
        },
        'expense': int(total_exp or 0),
        'straw_total': int(straw_total or 0),
        'target_amount': int(target_amount or 0),
        'monthly_stats': {
            k: {
                'change': int(v['change'] or 0),
                'percent': v['percent']
            } for k, v in monthly_stats.items()
        }
    })

@app.route('/api/straws')
def api_straws():
    """최근 3개월 이상 연속 발생 + 금액 편차 ±10% 이내인 고정비(빨대) 목록 반환"""
    db = get_db()
    today_d = date.today()
    ym_now  = today_d.strftime('%Y-%m')
    cur = db.cursor()

    # 최근 4개월치 데이터 (3개월 연속 여부 확인을 위해 1개 여유)
    cur.execute("""
        SELECT name, category,
               to_char(date::date, 'YYYY-MM') AS month,
               AVG(amount) AS avg_amount
        FROM budget
        WHERE date >= (CURRENT_DATE - INTERVAL '4 months')
          AND amount > 0
          AND name IS NOT NULL AND name != ''
        GROUP BY name, category, to_char(date::date, 'YYYY-MM')
    """)
    rows = cur.fetchall()

    # 이번달 수입 (수입 대비 비율 계산용)
    cur.execute(
        "SELECT COALESCE(SUM(amount),0) FROM income "
        "WHERE to_char(date::date,'YYYY-MM')=%s AND date<=CURRENT_DATE", (ym_now,)
    )
    monthly_income = float(cur.fetchone()[0] or 0)
    cur.close()
    db.close()

    from collections import defaultdict
    import math
    name_months = defaultdict(list)
    name_cat    = {}
    for r in rows:
        name_months[r['name']].append({'month': r['month'], 'avg': float(r['avg_amount'] or 0)})
        if r['category']:
            name_cat[r['name']] = r['category']

    # 최근 3개월 목록 구성
    recent_3 = set()
    y, m = today_d.year, today_d.month
    for _ in range(3):
        recent_3.add(f"{y}-{m:02d}")
        m -= 1
        if m == 0: m = 12; y -= 1

    straws = []
    for name, entries in name_months.items():
        months_present = {e['month'] for e in entries}
        # 3개월 모두 발생했는지 확인
        if not recent_3.issubset(months_present):
            continue
        amounts = [e['avg'] for e in entries if e['month'] in recent_3]
        if not amounts:
            continue
        mean_amt = sum(amounts) / len(amounts)
        if mean_amt <= 0:
            continue
        # 표준편차 / 평균 ≤ 10% (변동계수)
        variance = sum((a - mean_amt) ** 2 for a in amounts) / len(amounts)
        std_dev  = math.sqrt(variance)
        if mean_amt > 0 and (std_dev / mean_amt) > 0.10:
            continue
        straws.append({
            'name':     name,
            'category': name_cat.get(name, ''),
            'amount':   round(mean_amt),
            'cnt':      len(amounts),
            'months':   sorted(months_present)
        })

    straws.sort(key=lambda x: -x['amount'])
    total_straw = sum(s['amount'] for s in straws)
    income_ratio = round(total_straw / monthly_income * 100, 1) if monthly_income > 0 else 0

    return jsonify({
        'straws': straws,
        'total_amount': total_straw,
        'monthly_income': round(monthly_income),
        'income_ratio': income_ratio
    })

@app.route('/api/tech-tree-goal', methods=['POST'])
def api_tech_tree_goal():
    db = get_db()
    data = request.json
    target = str(data.get('target_amount', 1000000000))
    cur = db.cursor()
    cur.execute(
        "INSERT INTO app_settings (key, value) VALUES ('techTreeTarget', %s) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
        (target,)
    )
    cur.close()
    db.commit()
    db.close()
    return jsonify({'ok': True})


# ── API: 자산별 연도별 성장 통계 (Flow Rate & Milestone) ─────────
@app.route('/api/tech-tree-yearly-stats')
def api_tech_tree_yearly_stats():
    try:
        return _api_tech_tree_yearly_stats_inner()
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500

def _api_tech_tree_yearly_stats_inner():
    db = get_db()
    today = date.today()
    
    # 1. 목표 자산 가져오기
    cur = db.cursor()
    cur.execute("SELECT value FROM app_settings WHERE key = 'techTreeTarget'")
    goal = cur.fetchone()
    cur.close()
    target_amount = int(goal['value']) if goal and goal['value'] else 1000000000
    
    # 2. 실시간 현재 자산 가져오기
    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    stocks_val, _, etf_val, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price * quantity),0) FROM crypto")
    crypto_val = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price), 0) FROM real_estate")
    re_total_price = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("""
    SELECT COALESCE(SUM(deposit), 0) FROM tenant_contracts
    WHERE id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
    """)
    re_total_deposit = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(deposit), 0) FROM residence")
    residence_deposit = float(cur.fetchone()[0] or 0)
    cur.close()
    # 대시보드와 동일한 기준: 부동산은 현재가(+거주보증금) 그대로, 세입자 보증금은
    # 대출과 함께 순자산(current_total) 계산에서만 부채로 차감한다.
    re_val = re_total_price + residence_deposit

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM cash_deposits")
    cash_val = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(accumulated),0) FROM pension")
    pension_val = float(cur.fetchone()[0] or 0)
    cur.close()

    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(remaining),0) FROM loans")
    loan_total = float(cur.fetchone()[0] or 0)
    cur.close()

    current_total = int(cash_val + stocks_val + etf_val + re_val + crypto_val + pension_val - loan_total - re_total_deposit)
    current_percent = round((current_total / target_amount) * 100, 1) if target_amount > 0 else 0
    
    # 3. 스냅샷 데이터 조회하여 연도별 마지막 스냅샷 추출
    cur = db.cursor()
    cur.execute("SELECT month, cash, stocks, real_estate, crypto, pension, total FROM asset_snapshots ORDER BY month ASC")
    all_snapshots = cur.fetchall()
    cur.close()
    
    yearly_map = {}
    for s in all_snapshots:
        m = s['month']
        year = m[:4]
        yearly_map[year] = {
            'year': year,
            'month': m,
            'total': s['total'],
            'breakdown': {
                'cash': s['cash'],
                'stocks': s['stocks'],
                'real_estate': s['real_estate'],
                'crypto': s['crypto'],
                'pension': s['pension']
            }
        }
    
    # 올해 실시간 데이터 반영
    curr_year_str = str(today.year)
    curr_month_str = today.strftime('%Y-%m')
    
    yearly_map[curr_year_str] = {
        'year': curr_year_str,
        'month': curr_month_str,
        'total': current_total,
        'breakdown': {
            'cash': int(cash_val),
            'stocks': int(stocks_val + etf_val),
            'real_estate': int(re_val),
            'crypto': int(crypto_val),
            'pension': int(pension_val)
        }
    }
    
    # 맵 정렬 및 증감액 연산
    sorted_years = sorted(yearly_map.keys())
    yearly_history = []
    
    for idx, yr in enumerate(sorted_years):
        item = yearly_map[yr]
        total_assets = item['total']
        item['percent'] = round((total_assets / target_amount) * 100, 1) if target_amount > 0 else 0
        
        if idx == 0:
            item['change_amount'] = 0
            item['change_percent'] = 0.0
        else:
            prev_total = yearly_map[sorted_years[idx - 1]]['total']
            item['change_amount'] = total_assets - prev_total
            item['change_percent'] = round((total_assets - prev_total) / prev_total * 100, 1) if prev_total > 0 else 0.0
            
        yearly_history.append(item)
        
    # 4. 연간 유입 속도 (Flow Rate) 연산
    # 자산 총액의 전년 대비 증감분(주식/부동산 시세 변동, 일시적 자산 이전 등이 섞여
    # 들쭉날쭉함) 대신, 대시보드·생애주기 시뮬레이터와 동일하게 "최근 기록이 있는
    # 달들의 평균 (근로+자생소득) − 평균 지출"을 실질 유입 속도로 사용한다.
    # 소득이 매달 일정하지 않아도 월평균으로 계산하므로 특정 달의 값에 휘둘리지 않는다.
    net_inflow = _calc_net_annual_inflow(db)
    flow_rate_amount = max(net_inflow['net_annual'], 0)

    if flow_rate_amount == 0:
        flow_rate_amount = 12000000 # 기본 연 1200만 원 (월 100만 원)
        
    flow_rate_percent = round((flow_rate_amount / target_amount) * 100, 1) if target_amount > 0 else 0
    
    # 5. 목표 완충 예상 기간 연산
    remaining_amount = max(target_amount - current_total, 0)
    remaining_years = 0
    remaining_months = 0
    expected_completion_ym = "완충 달성 완료!"
    
    if remaining_amount > 0:
        if flow_rate_amount > 0:
            total_months_needed = (remaining_amount / flow_rate_amount) * 12
            remaining_years = int(total_months_needed // 12)
            remaining_months = int(round(total_months_needed % 12))
            if remaining_months == 12:
                remaining_years += 1
                remaining_months = 0
                
            total_add_months = remaining_years * 12 + remaining_months
            expected_year = today.year
            expected_month = today.month + total_add_months
            while expected_month > 12:
                expected_year += 1
                expected_month -= 12
            expected_completion_ym = f"{expected_year}년 {expected_month}월"
        else:
            expected_completion_ym = "예측 불가 (자산 정체)"
            
    db.close()
    return jsonify({
        'target_amount': target_amount,
        'current_total': current_total,
        'current_percent': current_percent,
        'flow_rate_amount': int(flow_rate_amount),
        'flow_rate_percent': flow_rate_percent,
        'remaining_years': remaining_years,
        'remaining_months': remaining_months,
        'expected_completion_ym': expected_completion_ym,
        'yearly_history': yearly_history
    })


# ── API: 자산별 히스토리 (최근 12개월) ──────────────────────────
@app.route('/api/asset-history')
@cache.cached(timeout=300)
def api_asset_history():
  try:
    db = get_db()
    today = date.today()
    history = []
    
    # 1. DB에 저장된 스냅샷 불러오기
    cur = db.cursor()
    cur.execute("SELECT * FROM asset_snapshots ORDER BY month DESC")
    snapshots = {r['month']: r for r in cur.fetchall()}
    cur.close()

    # 현재 실시간 자산 상태 (역산용 기준점)
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM cash_deposits")
    curr_cash = float(cur.fetchone()[0] or 0)
    cur.close()
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(accumulated),0) FROM pension")
    curr_pension = float(cur.fetchone()[0] or 0)
    cur.close()
    _sync_pension_accounts(db)
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(monthly_payment),0) FROM pension")
    p_monthly = float(cur.fetchone()[0] or 0)
    cur.close()
    ex_rate = get_current_exchange_rate()
    _refresh_usd_cash_amounts(db, ex_rate)
    _sv, _, _ev, _ = get_stocks_etf_totals(db, ex_rate, exclude_pension=True)
    curr_stocks = _sv + _ev
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price * quantity),0) FROM crypto")
    curr_crypto = float(cur.fetchone()[0] or 0)
    cur.close()
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(current_price), 0) FROM real_estate")
    re_price = float(cur.fetchone()[0] or 0)
    cur.close()
    cur = db.cursor()
    cur.execute("SELECT COALESCE(SUM(deposit), 0) FROM residence")
    res_dep = float(cur.fetchone()[0] or 0)
    cur.close()
    # 대시보드와 동일한 기준: 부동산은 현재가(+거주보증금) 그대로 반영 (세입자 보증금 미차감)
    curr_re = re_price + res_dep

    # 12개월 범위의 연월 리스트 미리 구성
    months_list = []
    y, m = today.year, today.month
    for _ in range(12):
        months_list.append(f"{y}-{m:02d}")
        m -= 1
        if m == 0: m = 12; y -= 1

    # 12개월 범위의 날짜 경계 계산
    earliest_ym = months_list[-1]
    latest_ym = months_list[0]
    start_date = f"{earliest_ym}-01"
    ly, lm = int(latest_ym[:4]), int(latest_ym[5:])
    if lm == 12:
        end_date = f"{ly+1:04d}-01-01"
    else:
        end_date = f"{ly:04d}-{lm+1:02d}-01"

    # 최근 12개월간의 수입, 지출, 카드, 주식 거래, 코인 거래 일괄 집계 (루프 밖으로 쿼리 통합)
    cur = db.cursor()
    cur.execute("""
        SELECT to_char(date::date, 'YYYY-MM') as ym, COALESCE(SUM(amount), 0)
        FROM income
        WHERE date >= %s AND date < %s
        GROUP BY ym
    """, (start_date, end_date))
    inc_map = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT to_char(date::date, 'YYYY-MM') as ym, COALESCE(SUM(amount), 0)
        FROM budget
        WHERE date >= %s AND date < %s
        GROUP BY ym
    """, (start_date, end_date))
    exp_map = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT to_char(date::date, 'YYYY-MM') as ym, COALESCE(SUM(amount), 0)
        FROM card_tx
        WHERE date >= %s AND date < %s AND budget_id IS NULL
        GROUP BY ym
    """, (start_date, end_date))
    card_map = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT to_char(tx_date::date, 'YYYY-MM') as ym, 
               COALESCE(SUM(CASE WHEN tx_type IN ('buy','매수') AND NOT is_opening THEN price*quantity ELSE 0 END), 0) as s_buy,
               COALESCE(SUM(CASE WHEN tx_type IN ('sell','매도') THEN price*quantity ELSE 0 END), 0) as s_sell
        FROM stock_tx
        WHERE tx_date >= %s AND tx_date < %s
        GROUP BY ym
    """, (start_date, end_date))
    stock_tx_map = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT to_char(buy_dt, 'YYYY-MM') as ym, COALESCE(SUM(buy_price*quantity), 0)
        FROM (""" + _CRYPTO_BUY_DT_SQL + """) c
        WHERE buy_dt IS NOT NULL AND buy_dt >= %s::date AND buy_dt < %s::date
        GROUP BY ym
    """, (start_date, end_date))
    crypto_map = {r[0]: r[1] for r in cur.fetchall()}
    cur.close()

    cur = db.cursor()
    cur.execute("""
        SELECT to_char(buy_dt, 'YYYY-MM') as ym, COALESCE(SUM(buy_price*quantity), 0)
        FROM (""" + _CRYPTO_BUY_DT_SQL + """) c
        WHERE buy_dt IS NOT NULL AND buy_dt <= CURRENT_DATE
        GROUP BY ym
    """)
    crypto_monthly_buy = {r[0]: float(r[1]) for r in cur.fetchall()}
    cur.close()

    total_crypto_buy = sum(crypto_monthly_buy.values())
    crypto_ratio = (curr_crypto / total_crypto_buy) if total_crypto_buy > 0 else 1.0

    # 거꾸로 12개월치 데이터 생성 (메모리 맵 참조 방식으로 대기시간 격감)
    y, m = today.year, today.month
    for i in range(12):
        ym = f"{y}-{m:02d}"
        
        # 스냅샷이 있으면 스냅샷 데이터 사용, 없으면 역산 데이터 사용
        if ym in snapshots:
            s = snapshots[ym]
            snap_cash    = float(s['cash']        or 0)
            snap_stocks  = float(s['stocks']      or 0)
            snap_re      = float(s['real_estate'] or 0)
            snap_crypto  = float(s['crypto']      or 0)
            snap_pension = float(s['pension']     or 0)
            history.append({
                'month': ym,
                'cash': snap_cash,
                'stocks': snap_stocks,
                'real_estate': snap_re,
                'crypto': snap_crypto,
                'pension': snap_pension,
                'is_snapshot': True
            })
            curr_cash, curr_stocks, curr_re, curr_crypto, curr_pension = snap_cash, snap_stocks, snap_re, snap_crypto, snap_pension
        else:
            cum_crypto_buy = sum(v for k, v in crypto_monthly_buy.items() if k <= ym)
            est_crypto = float(cum_crypto_buy * crypto_ratio)
            history.append({
                'month': ym,
                'cash': float(curr_cash or 0),
                'stocks': float(curr_stocks or 0),
                'real_estate': float(curr_re or 0),
                'crypto': est_crypto,
                'pension': float(curr_pension or 0),
                'is_snapshot': False
            })
            curr_crypto = est_crypto

        # 미리 수집된 메모리 해시맵에서 값 읽기 (속도 혁명!)
        inc   = float(inc_map.get(ym, 0)  or 0)
        exp   = float(exp_map.get(ym, 0)  or 0)
        card  = float(card_map.get(ym, 0) or 0)
        s_buy_raw, s_sell_raw = stock_tx_map.get(ym, (0, 0))
        s_buy  = float(s_buy_raw  or 0)
        s_sell = float(s_sell_raw or 0)
        c_buy  = float(crypto_map.get(ym, 0) or 0)

        curr_cash    = float(curr_cash or 0)    - (inc - (exp + card) - (s_buy + c_buy) + s_sell)
        curr_stocks  = float(curr_stocks or 0)  - (s_buy - s_sell)
        curr_pension = float(curr_pension or 0) - p_monthly
        
        m -= 1
        if m == 0: m = 12; y -= 1

    db.close()
    return jsonify(history[::-1])
  except Exception as e:
    import traceback
    print("api_asset_history error:", traceback.format_exc())
    return jsonify({'error': str(e)}), 500

# ── API: 자산별 상세 내역 조회 ──────────────────────────
@app.route('/api/tech-tree-detail')
def api_tech_tree_detail():
    db = get_db()
    ttype = request.args.get('type')
    ym = date.today().strftime('%Y-%m')
    
    res = []
    if ttype == 'labor':
        cur = db.cursor()
        cur.execute("SELECT date, name, amount, category FROM income WHERE to_char(date::date, 'YYYY-MM') = %s AND category IN ('급여', '사업소득', '기타') AND date <= CURRENT_DATE", (ym,))
        rows = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in rows]
    elif ttype == 'passive':
        cur = db.cursor()
        cur.execute("SELECT date, name, amount, category FROM income WHERE to_char(date::date, 'YYYY-MM') = %s AND category NOT IN ('급여', '사업소득', '기타') AND date <= CURRENT_DATE", (ym,))
        rows = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in rows]
        # 부동산 월세 수입 추가
        cur = db.cursor()
        cur.execute("""
        SELECT r.name, tc.monthly_rent 
        FROM tenant_contracts tc
        JOIN real_estate r ON tc.real_estate_id = r.id
        WHERE tc.contract_type = '월세' 
        AND tc.id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
        """)
        rentals = cur.fetchall()
        cur.close()
        for rent in rentals:
            if rent[1] > 0:
                res.append({'date': '임대료', 'name': rent[0], 'amount': rent[1], 'memo': '부동산 월세'})
        
        # 전세 사적 레버리지 추가
        cur = db.cursor()
        cur.execute("""
        SELECT r.name, tc.deposit * 0.04 / 12 as amount
        FROM tenant_contracts tc
        JOIN real_estate r ON tc.real_estate_id = r.id
        WHERE tc.contract_type = '전세' 
        AND tc.id IN (SELECT MAX(id) FROM tenant_contracts WHERE real_estate_id IS NOT NULL GROUP BY real_estate_id)
        """)
        leverages = cur.fetchall()
        cur.close()
        for lev in leverages:
            if lev[1] > 0:
                res.append({'date': '레버리지', 'name': f"{lev[0]} (사적레버리지)", 'amount': int(lev[1]), 'memo': '전세금 기회비용(4%)'})

        # 주식/ETF 실현손익 내역 추가
        from collections import defaultdict as _defaultdict
        cur = db.cursor()
        cur.execute("""
            SELECT 'stock' as source, t.stock_id as asset_id, t.account_id, t.tx_date::text as tx_date,
                   t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, s.ticker, s.name
            FROM stock_tx t JOIN stocks s ON s.id = t.stock_id
            ORDER BY t.stock_id, t.tx_date, t.id
        """)
        all_stock_tx = cur.fetchall()
        cur.execute("""
            SELECT 'etf' as source, t.etf_id as asset_id, t.account_id, t.tx_date::text as tx_date,
                   t.tx_type, t.price, t.quantity, COALESCE(t.fee,0) as fee, e.ticker, e.name
            FROM etf_tx t JOIN etf e ON e.id = t.etf_id
            ORDER BY t.etf_id, t.tx_date, t.id
        """)
        all_etf_tx = cur.fetchall()
        cur.close()

        ex_rate = get_current_exchange_rate()
        tx_by_asset_tt = _defaultdict(list)
        for tx in list(all_stock_tx) + list(all_etf_tx):
            tx_by_asset_tt[(tx['source'], tx['asset_id'], tx['account_id'])].append(tx)

        for (source, asset_id, _acct), txs in tx_by_asset_tt.items():
            qty = 0.0; avg_cost = 0.0
            for tx in txs:
                tq = float(tx['quantity']); tp = float(tx['price'])
                if tx['tx_type'] in ('buy', '매수'):
                    new_qty = qty + tq
                    avg_cost = (qty * avg_cost + tq * tp) / new_qty if new_qty > 0 else 0.0
                    qty = new_qty
                else:
                    tx_ym = (tx['tx_date'] or '')[:7]
                    if tx_ym == ym:
                        pnl = (tp - avg_cost) * tq - float(tx['fee'] or 0)
                        mul = ex_rate if is_foreign_ticker(tx['ticker']) else 1.0
                        realized_pnl_krw = pnl * mul
                        
                        currency_symbol = '$' if is_foreign_ticker(tx['ticker']) else '₩'
                        res.append({
                            'date': tx['tx_date'],
                            'name': f"{tx['name']} ({'주식' if source == 'stock' else 'ETF'} 실현손익)",
                            'amount': round(realized_pnl_krw),
                            'memo': f"매도 {tq}주 @ {currency_symbol}{tp} / 평단: {currency_symbol}{round(avg_cost, 2)}"
                        })
                    qty = max(0.0, qty - tq)
                    if qty == 0.0:
                        avg_cost = 0.0

        # 날짜 정렬 (날짜 형식은 최신순 정렬, 임대료/레버리지 등 텍스트는 맨 아래로)
        # 공모주 실현손익 추가
        cur = db.cursor()
        cur.execute("""
            SELECT listing_date, name, (realized_pnl - COALESCE(fee,0)) AS pnl, fee
            FROM ipo
            WHERE SUBSTRING(listing_date, 1, 7) = %s AND realized_pnl != 0
        """, (ym,))
        for r in cur.fetchall():
            fee_amt = int(r[3] or 0)
            res.append({
                'date': r[0],
                'name': f"{r[1]} (공모주 익절)",
                'amount': int(r[2] or 0),
                'memo': f"수수료 {fee_amt:,}원 차감" if fee_amt else ''
            })
        cur.close()

        # 코인 매도 실현손익 추가
        try:
            cur = db.cursor()
            cur.execute("""
                SELECT sell_date::text, name, pnl, memo
                FROM crypto_sell
                WHERE TO_CHAR(sell_date, 'YYYY-MM') = %s AND pnl != 0
            """, (ym,))
            for r in cur.fetchall():
                res.append({
                    'date': r[0],
                    'name': f"{r[1]} (코인 익절)",
                    'amount': int(r[2] or 0),
                    'memo': r[3] or ''
                })
            cur.close()
        except Exception:
            pass

        def sort_key(x):
            d = str(x['date'] or '')
            if len(d) == 10 and d[4] == '-' and d[7] == '-':
                return (1, d)
            return (0, d)
        res.sort(key=sort_key, reverse=True)
    elif ttype == 'expense':
        cur = db.cursor()
        cur.execute("SELECT date, name, amount, category FROM budget WHERE to_char(date::date, 'YYYY-MM') = %s", (ym,))
        b = cur.fetchall()
        cur.close()
        cur = db.cursor()
        cur.execute("SELECT date, name, amount, category FROM card_tx WHERE to_char(date::date, 'YYYY-MM') = %s AND budget_id IS NULL", (ym,))
        c = cur.fetchall()
        cur.close()
        cur = db.cursor()
        cur.execute("SELECT '매월' as date, name, monthly_payment as amount, institution as category FROM loans")
        l = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in b + c + l]
        # 날짜 정렬 (최신순, '매월' 등 텍스트 날짜는 맨 아래로)
        def sort_key_exp(x):
            d = str(x['date'] or '')
            if len(d) == 10 and d[4] == '-' and d[7] == '-':
                return (1, d)
            return (0, d)
        res.sort(key=sort_key_exp, reverse=True)
    elif ttype == 'cash':
        cur = db.cursor()
        cur.execute("SELECT '현금' as date, name, amount, memo FROM cash_deposits")
        c = cur.fetchall()
        cur.close()
        cur = db.cursor()
        cur.execute("SELECT '목표' as date, name, current_amount as amount, memo FROM goals WHERE name != '자본주의테크트리'")
        g = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in c + g]
    elif ttype == 'stocks':
        ex_rate = get_current_exchange_rate()
        cur = db.cursor()
        cur.execute("""
        SELECT s.name, s.ticker, s.current_price, s.qty_override, s.avg_price_override,
        COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0) THEN
            (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                  WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
            ELSE 0 END), 0) AS post_anchor_qty,
        COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
        COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
        FROM stocks s
        LEFT JOIN stock_tx t ON t.stock_id = s.id
        GROUP BY s.id
        """)
        s_rows = cur.fetchall()
        cur.close()
        for r in s_rows:
            qty, _avg, _qf, _af = _eff_position(float(r['buy_qty'] - r['sell_qty']), 0.0, r)
            if qty > 0:
                eval_amt = round(qty * float(r['current_price'] or 0))
                mul = ex_rate if is_foreign_ticker(r['ticker']) else 1
                res.append({'date': '주식', 'name': r['name'], 'amount': float(eval_amt * mul), 'memo': r['ticker']})

        cur = db.cursor()
        cur.execute("""
        SELECT e.name, e.ticker, e.current_price, e.qty_override, e.avg_price_override,
        COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0) THEN
            (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                  WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
            ELSE 0 END), 0) AS post_anchor_qty,
        COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0) AS buy_qty,
        COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS sell_qty
        FROM etf e
        LEFT JOIN etf_tx t ON t.etf_id = e.id
        GROUP BY e.id
        """)
        e_rows = cur.fetchall()
        cur.close()
        for r in e_rows:
            qty, _avg, _qf, _af = _eff_position(float(r['buy_qty'] - r['sell_qty']), 0.0, r)
            if qty > 0:
                eval_amt = round(qty * float(r['current_price'] or 0))
                mul = ex_rate if is_foreign_ticker(r['ticker']) else 1
                res.append({'date': 'ETF', 'name': r['name'], 'amount': float(eval_amt * mul), 'memo': r['ticker']})
    elif ttype == 'real_estate':
        # 각 매물별 시세 - 최신 보증금(부채) 계산
        cur = db.cursor()
        cur.execute("""
        SELECT r.name, r.current_price, 
        COALESCE((SELECT deposit FROM tenant_contracts WHERE real_estate_id = r.id ORDER BY id DESC LIMIT 1), 0) as tenant_dep,
        r.memo
        FROM real_estate r
        """)
        rows = cur.fetchall()
        cur.close()
        res = [{'date': '부동산', 'name': r[0], 'amount': r[1] - r[2], 'memo': f"시세:{r[1]:,} / 보증금:-{r[2]:,}"} for r in rows]
        # 거주 보증금 추가 (내가 낸 돈이므로 자산)
        cur = db.cursor()
        cur.execute("SELECT address, deposit FROM residence")
        res_dep = cur.fetchall()
        cur.close()
        for rd in res_dep:
            res.append({'date': '거주보증금', 'name': rd[0], 'amount': rd[1], 'memo': '내가 낸 보증금'})
    elif ttype == 'crypto':
        cur = db.cursor()
        cur.execute("SELECT '코인' as date, name, quantity * current_price as amount, symbol as memo FROM crypto")
        rows = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in rows]
    elif ttype == 'pension':
        _sync_pension_accounts(db)
        cur = db.cursor()
        cur.execute("SELECT pension_type as date, name, accumulated as amount, institution as memo FROM pension")
        rows = cur.fetchall()
        cur.close()
        res = [{'date': r[0], 'name': r[1], 'amount': r[2], 'memo': r[3]} for r in rows]

    db.close()
    return jsonify(res)


# ── API: 월별 결산 ───────────────────────────────────────────
@app.route('/api/monthly-summary')
def api_monthly_summary():
    db = get_db()
    year = request.args.get('year', date.today().strftime('%Y'))

    months = []
    for m in range(1, 13):
        ym = f"{year}-{m:02d}"
        # 미래 날짜의 수입(반복 수입 사전 등록분)은 해당 날짜가 돼야만 집계
        cur = db.cursor()
        cur.execute(
        "SELECT COALESCE(SUM(amount),0) as t FROM income"
        " WHERE to_char(date::date, 'YYYY-MM') = %s AND date <= CURRENT_DATE", (ym,)
        )
        inc = cur.fetchone()['t']
        cur.close()
        cur = db.cursor()
        cur.execute(
        "SELECT COALESCE(SUM(amount),0) as t FROM budget WHERE to_char(date::date, 'YYYY-MM') = %s", (ym,)
        )
        exp = cur.fetchone()['t']
        cur.close()
        cur = db.cursor()
        cur.execute(
        "SELECT COALESCE(SUM(amount),0) as t FROM card_tx WHERE to_char(date::date, 'YYYY-MM') = %s AND budget_id IS NULL", (ym,)
        )
        card = cur.fetchone()['t']
        cur.close()
        months.append({
            'month':   ym,
            'income':  inc,
            'expense': exp + card,
            'saving':  inc - (exp + card),
        })

    db.close()
    return jsonify(months)


# ── 카드 엑셀 가져오기 ───────────────────────────────────────
_HINTS = {
    'date':        ['이용일', '이용일시', '거래일', '거래일자', '이용일자', '날짜', '결제일', '승인일', '사용일', '거래 일시'],
    'name':        ['이용가맹점', '가맹점명', '상호명', '가맹점', '이용처', '거래처', '내용', '적요', '사용처', '거래내용'],
    'amount':      ['이용금액', '결제금액', '거래금액', '금액', '승인금액', '사용금액', '국내이용금액'],
    'installment': ['할부', '할부개월', '할부개월수', '분할', '할부기간'],
    'category':    ['업종', '카테고리', '이용구분', '업종명', '분류'],
}

def _detect_header(rows):
    all_hints = [h for hs in _HINTS.values() for h in hs]
    best, idx = 0, 0
    for i, row in enumerate(rows[:15]):
        score = sum(1 for c in row if any(h in str(c) for h in all_hints))
        if score > best:
            best, idx = score, i
    return idx

def _detect_mapping(headers):
    m = {}
    for field, hints in _HINTS.items():
        for h in headers:
            if any(hint in str(h) for hint in hints):
                m[field] = h; break
    return m

def _parse_date(val):
    if val is None: return None
    if hasattr(val, 'strftime'): return val.strftime('%Y-%m-%d')
    s = str(val).strip().split(' ')[0].split('T')[0]
    m = re.match(r'(\d{4})[-./](\d{1,2})[-./](\d{1,2})', s)
    if m: return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r'^(\d{4})(\d{2})(\d{2})$', s)
    if m: return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None

def _parse_amount(val):
    if val is None: return 0
    if isinstance(val, (int, float)): return int(abs(val))
    try: return int(abs(float(str(val).replace(',', '').replace(' ', ''))))
    except: return 0

def _parse_file(file_bytes, filename):
    rows = []
    name = filename.lower()
    if name.endswith('.csv'):
        for enc in ['utf-8-sig', 'cp949', 'euc-kr', 'utf-8']:
            try:
                text = file_bytes.decode(enc)
                rows = [[str(c).strip() for c in r]
                        for r in csv.reader(io.StringIO(text)) if any(c for c in r)]
                break
            except: continue
    elif name.endswith('.xls'):
        if not HAS_XLRD:
            return [], []
        wb = xlrd.open_workbook(file_contents=file_bytes)
        ws = wb.sheet_by_index(0)
        for i in range(ws.nrows):
            row_vals = []
            for j in range(ws.ncols):
                cell = ws.cell(i, j)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        t = xlrd.xldate.xldate_as_tuple(cell.value, wb.datemode)
                        row_vals.append(datetime(*t[:6]))
                    except:
                        row_vals.append(cell.value)
                else:
                    row_vals.append(cell.value)
            if any(v is not None and str(v).strip() for v in row_vals):
                rows.append(row_vals)
    else:  # .xlsx
        if not HAS_OPENPYXL:
            return [], []
        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
            ws = wb.active
            rows = [[cell.value for cell in row] for row in ws.iter_rows()
                    if any(c.value is not None for c in row)]
        except Exception:
            return [], []
    if not rows: return [], []
    hi = _detect_header(rows)
    headers = [str(h).strip() if h is not None else f'컬럼{i}' for i, h in enumerate(rows[hi])]
    data    = [list(row) for row in rows[hi+1:]
               if any(v is not None and str(v).strip() for v in row)]
    return headers, data


@app.route('/api/card-excel/preview', methods=['POST'])
def api_card_excel_preview():
    f = request.files.get('file')
    if not f: return jsonify({'error': '파일이 없습니다'}), 400
    headers, data = _parse_file(f.read(), f.filename)
    if not headers: return jsonify({'error': '파일을 읽을 수 없습니다. xlsx 또는 csv를 올려주세요.'}), 400
    sample = [
        {h: (str(row[i]).strip() if i < len(row) and row[i] is not None else '')
         for i, h in enumerate(headers)}
        for row in data[:5]
    ]
    all_rows = [
        [(str(row[i]).strip() if i < len(row) and row[i] is not None else '') if not hasattr(row[i] if i < len(row) else None, 'strftime')
         else (row[i].strftime('%Y-%m-%d') if i < len(row) and row[i] is not None else '')
         for i in range(len(headers))]
        for row in data
    ]
    return jsonify({'headers': headers, 'mapping': _detect_mapping(headers),
                    'sample': sample, 'total': len(data), 'all_rows': all_rows})


@app.route('/api/card-excel/mapping/<int:card_id>', methods=['GET', 'POST'])
def api_card_excel_mapping(card_id):
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT mapping FROM card_mappings WHERE card_id=%s", (card_id,))
        row = cur.fetchone()
        cur.close()
        db.close()
        return jsonify(json.loads(row['mapping']) if row else {})
    cur = db.cursor()
    cur.execute("INSERT INTO card_mappings (card_id, mapping) VALUES (%s, %s) ON CONFLICT (card_id) DO UPDATE SET mapping = EXCLUDED.mapping",
    (card_id, json.dumps(request.json or {})))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/card-excel/import', methods=['POST'])
def api_card_excel_import():
    data     = request.json or {}
    card_id  = data.get('card_id')
    mapping  = data.get('mapping', {})
    headers  = data.get('headers', [])
    all_rows = data.get('all_rows', [])
    if not card_id or not mapping.get('date') or not mapping.get('amount'):
        return jsonify({'error': '카드, 날짜, 금액 컬럼은 필수입니다'}), 400

    hi = {h: i for i, h in enumerate(headers)}
    def get(row, col): return row[hi[col]] if col and col in hi and hi[col] < len(row) else ''

    db = get_db()
    inserted = skipped = duplicate = 0
    for row in all_rows:
        date_str = _parse_date(get(row, mapping['date']))
        amount   = _parse_amount(get(row, mapping['amount']))
        name     = str(get(row, mapping.get('name', '')) or '').strip()
        inst     = _parse_amount(get(row, mapping.get('installment', ''))) or 1
        category = str(get(row, mapping.get('category', '')) or '').strip()
        if not date_str or amount <= 0: skipped += 1; continue
        tmp_cur = db.cursor()
        tmp_cur.execute("SELECT id FROM card_tx WHERE card_id=%s AND date=%s AND name=%s AND amount=%s",
        (card_id, date_str, name, amount))
        exists = tmp_cur.fetchone()
        tmp_cur.close()
        if exists:
            duplicate += 1; continue
        # 카테고리가 없으면 힌트 자동 적용
        if not category and name:
            category = _get_category_hint(db, name)
        cur = db.cursor()
        cur.execute("INSERT INTO card_tx (card_id,date,name,category,amount,installment) VALUES (%s,%s,%s,%s,%s,%s)",
        (card_id, date_str, name, category, amount, inst))
        cur.close()
        inserted += 1
    db.commit(); db.close()
    return jsonify({'ok': True, 'inserted': inserted, 'skipped': skipped, 'duplicate': duplicate})


# ── API: 카테고리 자동 힌트 ──────────────────────────────────
def _get_category_hint(db, name):
    """가맹점명으로 카테고리 추천 (히스토리 → 키워드 규칙 순)"""
    name = (name or '').strip()
    if not name:
        return ''
    # 1. 히스토리: 동일 가맹점의 가장 최근 카테고리
    cur = db.cursor()
    cur.execute(
    "SELECT category FROM card_tx WHERE name=%s AND category IS NOT NULL AND category!='' "
    "ORDER BY date DESC LIMIT 1", (name,)
    )
    row = cur.fetchone()
    cur.close()
    if row:
        return row['category']
    # 2. 키워드 규칙 (긴 키워드 우선)
    cur = db.cursor()
    cur.execute(
    "SELECT keyword, category FROM card_category_rules ORDER BY LENGTH(keyword) DESC"
    )
    rules = cur.fetchall()
    cur.close()
    name_lower = name.lower()
    for rule in rules:
        if rule['keyword'].lower() in name_lower:
            return rule['category']
    return ''


@app.route('/api/card-category-hint')
def api_card_category_hint():
    name = request.args.get('name', '').strip()
    if not name:
        return jsonify({'category': ''})
    db = get_db()
    category = _get_category_hint(db, name)
    db.close()
    return jsonify({'category': category})


@app.route('/api/card-category-rules', methods=['GET', 'POST'])
def api_card_category_rules():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM card_category_rules ORDER BY keyword")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute("INSERT INTO card_category_rules (keyword, category) VALUES (%s, %s)",
    (d.get('keyword', ''), d.get('category', '')))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/categories', methods=['GET', 'POST'])
def api_categories():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM categories ORDER BY sort_order, name")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute("SELECT COALESCE(MAX(sort_order), -1) FROM categories")
    max_order = cur.fetchone()[0]
    cur.close()
    cur = db.cursor()
    cur.execute("INSERT INTO categories (name, sort_order) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
    (d.get('name', '').strip(), max_order + 1))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/categories/<int:rid>', methods=['PUT', 'DELETE'])
def api_categories_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM categories WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("UPDATE categories SET name=%s WHERE id=%s", (d.get('name', '').strip(), rid))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/card-category-rules/<int:rid>', methods=['PUT', 'DELETE'])
def api_card_category_rules_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM card_category_rules WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("UPDATE card_category_rules SET keyword=%s, category=%s WHERE id=%s",
    (d.get('keyword', ''), d.get('category', ''), rid))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


# ── API: 자금 그룹 ────────────────────────────────────────────
def _get_fund_group_hint(db, name):
    """가맹점명으로 자금 그룹 추천 (히스토리 → 키워드 규칙 순)"""
    name = (name or '').strip()
    if not name:
        return None
    # 1. 히스토리: 동일 가맹점의 가장 최근 자금 그룹
    cur = db.cursor()
    cur.execute(
    "SELECT fund_group_id FROM card_tx WHERE name=%s AND fund_group_id IS NOT NULL "
    "ORDER BY date DESC LIMIT 1", (name,)
    )
    row = cur.fetchone()
    cur.close()
    if row:
        return row['fund_group_id']
    # 2. 키워드 규칙 (긴 키워드 우선)
    cur = db.cursor()
    cur.execute(
    "SELECT keyword, fund_group_id FROM fund_group_rules ORDER BY LENGTH(keyword) DESC"
    )
    rules = cur.fetchall()
    cur.close()
    name_lower = name.lower()
    for rule in rules:
        if rule['keyword'].lower() in name_lower:
            return rule['fund_group_id']
    return None


@app.route('/fund-management')
def fund_management():
    return render_template('fund_management.html')


@app.route('/api/fund-groups', methods=['GET', 'POST'])
def api_fund_groups():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT * FROM fund_groups ORDER BY sort_order, name")
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute("SELECT COALESCE(MAX(sort_order), -1) FROM fund_groups")
    max_order = cur.fetchone()[0]
    cur.close()
    cur = db.cursor()
    cur.execute("INSERT INTO fund_groups (name, sort_order) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
    (d.get('name', '').strip(), max_order + 1))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/fund-groups/<int:rid>', methods=['PUT', 'DELETE'])
def api_fund_groups_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM fund_groups WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("UPDATE fund_groups SET name=%s WHERE id=%s", (d.get('name', '').strip(), rid))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/fund-group-rules', methods=['GET', 'POST'])
def api_fund_group_rules():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute(
        "SELECT r.*, g.name as fund_group_name FROM fund_group_rules r "
        "LEFT JOIN fund_groups g ON r.fund_group_id = g.id ORDER BY r.keyword"
        )
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute("INSERT INTO fund_group_rules (keyword, fund_group_id) VALUES (%s, %s)",
    (d.get('keyword', ''), d.get('fund_group_id')))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/fund-group-rules/<int:rid>', methods=['PUT', 'DELETE'])
def api_fund_group_rules_detail(rid):
    db = get_db()
    if request.method == 'DELETE':
        cur = db.cursor()
        cur.execute("DELETE FROM fund_group_rules WHERE id=%s", (rid,))
        cur.close()
        db.commit(); db.close()
        return jsonify({'ok': True})
    d = request.json or {}
    cur = db.cursor()
    cur.execute("UPDATE fund_group_rules SET keyword=%s, fund_group_id=%s WHERE id=%s",
    (d.get('keyword', ''), d.get('fund_group_id'), rid))
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True})


@app.route('/api/monthly-fund-budgets', methods=['GET', 'POST'])
def api_monthly_fund_budgets():
    db = get_db()
    if request.method == 'GET':
        year  = request.args.get('year')
        month = request.args.get('month')
        cur = db.cursor()
        cur.execute(
        "SELECT b.*, g.name as fund_group_name FROM monthly_fund_budgets b "
        "LEFT JOIN fund_groups g ON b.fund_group_id = g.id "
        "WHERE b.year=%s AND b.month=%s ORDER BY g.sort_order, g.name",
        (year, int(month))
        )
        rows = cur.fetchall()
        cur.close()
        db.close()
        return jsonify(rows_to_list(rows))
    d = request.json or {}
    cur = db.cursor()
    cur.execute(
    "INSERT INTO monthly_fund_budgets (fund_group_id, year, month, budget_amount) VALUES (%s,%s,%s,%s) "
    "ON CONFLICT(fund_group_id, year, month) DO UPDATE SET budget_amount=excluded.budget_amount",
    (d.get('fund_group_id'), d.get('year'), d.get('month'), d.get('budget_amount', 0))
    )
    cur.close()
    db.commit(); db.close()
    return jsonify({'ok': True}), 201


@app.route('/api/fund-summary')
def api_fund_summary():
    year  = request.args.get('year')
    month = request.args.get('month')
    db = get_db()
    # 자금 그룹별 실제 지출 집계
    cur = db.cursor()
    cur.execute(
    "SELECT g.id, g.name, g.sort_order, COALESCE(SUM(t.amount), 0) as actual "
    "FROM fund_groups g "
    "LEFT JOIN card_tx t ON t.fund_group_id = g.id "
    "  AND to_char(t.date::date, 'YYYY') = %s AND to_char(t.date::date, 'MM') = %s "
    "GROUP BY g.id ORDER BY g.sort_order, g.name",
    (year, month.zfill(2))
    )
    actuals = cur.fetchall()
    cur.close()
    cur = db.cursor()
    cur.execute(
    "SELECT fund_group_id, budget_amount FROM monthly_fund_budgets WHERE year=%s AND month=%s",
    (year, int(month))
    )
    budgets = {r['fund_group_id']: r['budget_amount'] for r in cur.fetchall()}
    cur.close()
    db.close()
    result = []
    for row in actuals:
        result.append({
            'id': row['id'],
            'name': row['name'],
            'actual': row['actual'],
            'budget': budgets.get(row['id'], 0),
        })
    return jsonify(result)


@app.route('/api/card-tx/auto-fund-group', methods=['POST'])
def api_card_tx_auto_fund_group():
    data    = request.json or {}
    card_id = data.get('card_id')
    year    = data.get('year')
    month   = data.get('month')

    db = get_db()
    query  = "SELECT id, name FROM card_tx WHERE fund_group_locked = 0"
    params = []
    if card_id:
        query += " AND card_id = %s"; params.append(card_id)
    if year and month:
        query += " AND to_char(date::date, 'YYYY') = %s AND to_char(date::date, 'MM') = %s"
        params += [year, month.zfill(2)]

    cur = db.cursor()
    cur.execute(query, params)
    rows = cur.fetchall()
    cur.close()
    updated = 0
    for row in rows:
        hint = _get_fund_group_hint(db, row['name'])
        if hint:
            cur = db.cursor()
            cur.execute("UPDATE card_tx SET fund_group_id=%s WHERE id=%s", (hint, row['id']))
            cur.close()
            updated += 1
    db.commit()
    db.close()
    return jsonify({'ok': True, 'updated': updated})


@app.route('/api/fund-group-hint')
def api_fund_group_hint():
    name = request.args.get('name', '').strip()
    if not name:
        return jsonify({'fund_group_id': None})
    db = get_db()
    fund_group_id = _get_fund_group_hint(db, name)
    db.close()
    return jsonify({'fund_group_id': fund_group_id})


# ── 설정 및 동기화 페이지 ─────────────────────────────────────
@app.route('/settings')
def settings_page():
    return render_template('settings.html')


@app.route('/sync')
def sync_page():
    return redirect('/settings')


@app.route('/api/settings', methods=['GET', 'POST'])
def api_general_settings():
    db = get_db()
    if request.method == 'GET':
        cur = db.cursor()
        cur.execute("SELECT key, value FROM app_settings WHERE key IN ('settings_happiness', 'settings_goals', 'settings_vision_board', 'settings_popup_config')")
        rows = cur.fetchall()
        cur.close()
        db.close()
        
        # Defaults
        res = {
            'settings_happiness': [],
            'settings_goals': {},
            'settings_vision_board': '',
            'settings_popup_config': {'happiness_enabled': True, 'vision_enabled': True, 'goals_enabled': True}
        }
        for r in rows:
            key, val = r['key'], r['value']
            if val:
                try:
                    if key in ('settings_happiness', 'settings_goals', 'settings_popup_config'):
                        res[key] = json.loads(val)
                    else:
                        res[key] = val
                except Exception:
                    res[key] = val
        return jsonify(res)
    else:
        data = request.json
        cur = db.cursor()
        for key in ('settings_happiness', 'settings_goals', 'settings_vision_board', 'settings_popup_config'):
            if key in data:
                val = data[key]
                if key in ('settings_happiness', 'settings_goals', 'settings_popup_config'):
                    val_str = json.dumps(val)
                else:
                    val_str = val
                
                cur.execute("SELECT 1 FROM app_settings WHERE key=%s", (key,))
                if cur.fetchone():
                    cur.execute("UPDATE app_settings SET value=%s WHERE key=%s", (val_str, key))
                else:
                    cur.execute("INSERT INTO app_settings (key, value) VALUES (%s, %s)", (key, val_str))
        cur.close()
        db.commit()
        db.close()
        return jsonify({'ok': True})


SOURCE_FILES = [
    'app.py', 'database.py', 'requirements.txt',
    'templates/base.html', 'templates/dashboard.html',
    'templates/income.html', 'templates/budget.html',
    'templates/cards.html', 'templates/investments.html',
    'templates/realestate.html', 'templates/loans.html',
    'templates/pension.html', 'templates/goals.html',
    'templates/monthly.html', 'templates/settings.html',
    'templates/fund_management.html', 'templates/quick_entry.html',
    'static/css/style.css', 'static/js/common.js', 'static/js/dashboard.js',
]

@app.route('/api/export-source')
def api_export_source():
    import base64
    files = {}
    base = os.path.dirname(os.path.abspath(__file__))
    for rel in SOURCE_FILES:
        path = os.path.join(base, rel.replace('/', os.sep))
        if os.path.exists(path):
            with open(path, 'rb') as f:
                files[rel] = base64.b64encode(f.read()).decode()
    return jsonify({'files': files})


@app.route('/api/compare-source', methods=['POST'])
def api_compare_source():
    import base64
    files = (request.json or {}).get('files', {})
    if not files:
        return jsonify({'error': '내용이 없습니다'}), 400
    base_dir = os.path.dirname(os.path.abspath(__file__))
    result = []
    for rel, b64 in files.items():
        dest = os.path.join(base_dir, rel.replace('/', os.sep))
        incoming = base64.b64decode(b64)
        if os.path.exists(dest):
            with open(dest, 'rb') as f:
                current = f.read()
            status = 'same' if incoming == current else 'changed'
        else:
            status = 'new'
        result.append({'file': rel, 'status': status, 'size': len(incoming)})
    return jsonify(result)


@app.route('/api/import-source', methods=['POST'])
def api_import_source():
    import base64
    files = (request.json or {}).get('files', {})
    if not files:
        return jsonify({'error': '내용이 없습니다'}), 400
    base = os.path.dirname(os.path.abspath(__file__))
    for rel, b64 in files.items():
        dest = os.path.join(base, rel.replace('/', os.sep))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'wb') as f:
            f.write(base64.b64decode(b64))
    return jsonify({'ok': True, 'count': len(files)})


@app.route('/api/export-text')
def api_export_text():
    return jsonify({'error': 'PostgreSQL 환경에서는 텍스트 백업 기능을 지원하지 않습니다.'}), 501


@app.route('/api/import-text', methods=['POST'])
def api_import_text():
    return jsonify({'error': 'PostgreSQL 환경에서는 텍스트 복구 기능을 지원하지 않습니다.'}), 501


# ── API: 전체 백업 / 복구 ────────────────────────────────────

# 외래키 의존성을 고려한 삭제 순서 (자식 → 부모)
_BACKUP_DELETE_ORDER = [
    'card_tx', 'card_mappings', 'card_category_rules',
    'account_transfers', 'account_cash_tx', 'account_year_snapshots', 'stock_tx', 'etf_tx', 'invest_accounts', 'realized_pnl_archive',
    'tenant_contracts', 'property_costs',
    'fund_group_rules', 'monthly_fund_budgets',
    'asset_snapshots', 'sold_real_estate',
    'income', 'budget', 'budget_recurring', 'crypto', 'loans', 'pension', 'goals',
    'cash_deposits', 'residence',
    'stocks', 'etf', 'real_estate', 'card_info',
    'fund_groups', 'categories', 'budget_categories', 'budget_category_rules',
    'stock_categories', 'app_settings',
]
# 삽입 순서 (부모 → 자식)
_BACKUP_INSERT_ORDER = [
    'categories', 'budget_categories', 'budget_category_rules',
    'stock_categories', 'card_info', 'fund_groups',
    'invest_accounts', 'realized_pnl_archive', 'account_transfers', 'account_year_snapshots',
    'stocks', 'etf', 'real_estate',
    'budget_recurring',
    'income', 'budget', 'crypto', 'loans', 'pension', 'goals',
    'cash_deposits', 'residence', 'app_settings', 'asset_snapshots', 'sold_real_estate',
    'card_tx', 'card_mappings', 'card_category_rules',
    'stock_tx', 'etf_tx', 'account_cash_tx',
    'tenant_contracts', 'property_costs',
    'fund_group_rules', 'monthly_fund_budgets',
]


@app.route('/api/backup')
def api_backup():
    """전체 테이블 데이터를 JSON 파일로 다운로드"""
    import decimal, traceback

    def _safe(v):
        """psycopg2 반환값을 JSON 직렬화 가능한 타입으로 변환"""
        if v is None:
            return None
        if isinstance(v, (datetime, date)):
            return v.isoformat()
        if isinstance(v, decimal.Decimal):
            return float(v)
        if isinstance(v, memoryview):
            return v.tobytes().decode('utf-8', errors='replace')
        return v

    db = get_db()
    backup = {'version': '1.0', 'exported_at': datetime.now().isoformat(), 'tables': {}}
    try:
        for table in _BACKUP_INSERT_ORDER:
            cur = db.cursor()
            try:
                cur.execute(f"SELECT * FROM {table}")
                rows = cur.fetchall()
                backup['tables'][table] = [
                    {k: _safe(v) for k, v in dict(row).items()}
                    for row in rows
                ]
            except Exception:
                backup['tables'][table] = []
            finally:
                cur.close()
    except Exception as e:
        db.close()
        return jsonify({'error': traceback.format_exc()}), 500
    finally:
        try:
            db.close()
        except Exception:
            pass

    filename = f"money_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(
        json.dumps(backup, ensure_ascii=False, indent=2),
        mimetype='application/json',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


@app.route('/api/restore', methods=['POST'])
def api_restore():
    """업로드된 JSON 백업 파일로 전체 데이터 복구"""
    import traceback
    if 'file' not in request.files:
        return jsonify({'error': '파일이 없습니다.'}), 400
    f = request.files['file']
    if not f.filename.endswith('.json'):
        return jsonify({'error': 'JSON 파일만 업로드할 수 있습니다.'}), 400

    try:
        backup = json.loads(f.read().decode('utf-8'))
    except Exception:
        return jsonify({'error': '파일 파싱 실패: 올바른 JSON 형식이 아닙니다.'}), 400

    if backup.get('version') != '1.0' or 'tables' not in backup:
        return jsonify({'error': '지원하지 않는 백업 형식입니다.'}), 400

    db = get_db()
    try:
        cur = db.cursor()
        # 자식 → 부모 순서로 삭제
        for table in _BACKUP_DELETE_ORDER:
            try:
                cur.execute(f"DELETE FROM {table}")
            except Exception:
                db.rollback()
        cur.close()

        tables = backup['tables']
        for table in _BACKUP_INSERT_ORDER:
            rows = tables.get(table, [])
            if not rows:
                continue
            cols = list(rows[0].keys())
            col_str = ', '.join(f'"{c}"' for c in cols)
            placeholders = ', '.join(['%s'] * len(cols))
            cur = db.cursor()
            for row in rows:
                vals = [row.get(c) for c in cols]
                cur.execute(
                    f"INSERT INTO {table} ({col_str}) VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                    vals
                )
            cur.close()

            # 시퀀스 리셋 (id 컬럼이 있는 테이블)
            if rows and 'id' in rows[0]:
                cur = db.cursor()
                try:
                    cur.execute(
                        f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
                    )
                except Exception:
                    pass
                cur.close()

        db.commit()
        _ensure_and_sync_deposit_row(db)     # 복구 후 현금관리 '예수금' 행을 원장 합계에 맞춘다
        total = sum(len(v) for v in tables.values())
        return jsonify({'ok': True, 'restored_rows': total})
    except Exception as e:
        db.rollback()
        return jsonify({'error': f'복구 실패: {traceback.format_exc()}'}), 500
    finally:
        db.close()


@app.route('/api/reset', methods=['POST'])
def api_reset():
    """모든 테이블의 데이터를 삭제 (초기화)"""
    import traceback
    db = get_db()
    try:
        cur = db.cursor()
        for table in _BACKUP_DELETE_ORDER:
            try:
                cur.execute(f"DELETE FROM {table}")
            except Exception:
                db.rollback()
        db.commit()
        cur.close()
        return jsonify({'ok': True})
    except Exception as e:
        db.rollback()
        return jsonify({'error': f'초기화 실패: {traceback.format_exc()}'}), 500
    finally:
        db.close()


@app.route('/api/bond-rate')
def api_bond_rate():
    """국민주택채권 할인율 자동 조회 (우리은행 경유)"""
    import re as _re
    from datetime import datetime as _dt
    now = _dt.now()
    year = str(now.year)
    month = f'{now.month:02d}'

    url = 'https://svc.wooribank.com/svc/Dream?withyou=HBNHB0087'
    hdrs = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': url,
    }
    try:
        resp = http_req.post(url, headers=hdrs,
                             data={'MODE': '1', 'BSDT_YM': year + month,
                                   'STD_YEAR': year, 'STD_MONTH': month},
                             timeout=15)
        resp.raise_for_status()
        text = resp.text

        rows = _re.findall(
            r'<tr[^>]*class="tableline"[^>]*>(.*?)</tr>', text, _re.DOTALL)
        records = []
        for row in rows:
            tds = _re.findall(r'<td[^>]*>(.*?)</td>', row, _re.DOTALL)
            tds = [_re.sub(r'<[^>]+>', '', td).strip() for td in tds]
            if len(tds) >= 4:
                try:
                    records.append({
                        'date':          tds[0],
                        'sell_price':    tds[1],
                        'yield_rate':    float(tds[2]),
                        'discount_rate': round(float(tds[3]), 2),
                    })
                except ValueError:
                    pass

        if not records:
            return jsonify({'error': '데이터를 찾을 수 없습니다.'}), 404

        latest = records[-1]
        return jsonify({'ok': True, 'records': records, 'latest': latest})
    except Exception as e:
        return jsonify({'error': str(e)}), 500





# ── API: 상세 자산 목록 (계산기용) ──────────────────────────────
@app.route('/api/assets-detailed')
def api_assets_detailed():
    try:
        db = get_db()
        cur = db.cursor()
        ex_rate = get_current_exchange_rate()
        _refresh_usd_cash_amounts(db, ex_rate)

        # 주식 (수량은 stock_tx 기반 계산)
        # 강제 지정 수량(qty_override)도 잡아내야 하므로 HAVING 대신 파이썬에서 0 이하를 걸러낸다
        cur.execute("""
            SELECT s.name, s.ticker, s.current_price, s.qty_override, s.avg_price_override,
                COALESCE(SUM(CASE WHEN t.id > COALESCE(s.override_anchor_tx_id, 0) THEN
                    (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                          WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                    ELSE 0 END), 0) AS post_anchor_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0)
              - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS qty
            FROM stocks s
            LEFT JOIN stock_tx t ON t.stock_id = s.id
            GROUP BY s.id, s.name, s.ticker, s.current_price, s.qty_override, s.avg_price_override, s.override_anchor_tx_id
        """)
        stocks = []
        for r in cur.fetchall():
            qty, _avg, _qf, _af = _eff_position(float(r['qty'] or 0), 0.0, r)
            if qty <= 0:
                continue
            val = float(r['current_price'] or 0) * qty
            ticker = str(r['ticker'] or '')
            is_foreign = is_foreign_ticker(ticker)
            if is_foreign: val *= ex_rate
            stocks.append({'name': r['name'] or '이름없음', 'val': round(val)})

        # ETF (수량은 etf_tx 기반 계산)
        cur.execute("""
            SELECT e.name, e.ticker, e.current_price, e.qty_override, e.avg_price_override,
                COALESCE(SUM(CASE WHEN t.id > COALESCE(e.override_anchor_tx_id, 0) THEN
                    (CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity
                          WHEN t.tx_type IN ('sell','매도') THEN -t.quantity ELSE 0 END)
                    ELSE 0 END), 0) AS post_anchor_qty,
                COALESCE(SUM(CASE WHEN t.tx_type IN ('buy','매수') THEN t.quantity ELSE 0 END), 0)
              - COALESCE(SUM(CASE WHEN t.tx_type IN ('sell','매도') THEN t.quantity ELSE 0 END), 0) AS qty
            FROM etf e
            LEFT JOIN etf_tx t ON t.etf_id = e.id
            GROUP BY e.id, e.name, e.ticker, e.current_price, e.qty_override, e.avg_price_override, e.override_anchor_tx_id
        """)
        etfs = []
        for r in cur.fetchall():
            qty, _avg, _qf, _af = _eff_position(float(r['qty'] or 0), 0.0, r)
            if qty <= 0:
                continue
            val = float(r['current_price'] or 0) * qty
            ticker = str(r['ticker'] or '')
            is_foreign = is_foreign_ticker(ticker)
            if is_foreign: val *= ex_rate
            etfs.append({'name': r['name'] or '이름없음', 'val': round(val)})

        # 코인
        cur.execute("SELECT name, current_price * quantity as val FROM crypto WHERE quantity > 0")
        crypto = [{'name': r['name'] or '이름없음', 'val': round(float(r['val'] or 0))} for r in cur.fetchall()]

        # 현금/예금 + 거주보증금
        cur.execute("SELECT name, amount as val FROM cash_deposits WHERE amount > 0")
        cash = [{'name': r['name'] or '이름없음', 'val': round(float(r['val'] or 0))} for r in cur.fetchall()]
        
        cur.execute("SELECT address, deposit as val FROM residence WHERE deposit > 0")
        residence = [{'name': "[거주] " + (r['address'] or '보증금'), 'val': round(float(r['val'] or 0))} for r in cur.fetchall()]

        # 부동산 (세입자 보증금 차감하여 순가치 계산)
        cur.execute("""
            SELECT re.id, re.name, re.current_price,
                COALESCE(SUM(tc.deposit), 0) AS total_deposit
            FROM real_estate re
            LEFT JOIN tenant_contracts tc ON tc.real_estate_id = re.id
            GROUP BY re.id, re.name, re.current_price
        """)
        re_list = []
        for r in cur.fetchall():
            price   = round(float(r['current_price'] or 0))
            deposit = round(float(r['total_deposit'] or 0))
            re_list.append({
                'name':          r['name'] or '이름없음',
                'val':           price,
                'deposit':       deposit,
                'net_val':       price - deposit,
            })

        # 연금
        _sync_pension_accounts(db)
        cur.execute("SELECT name, accumulated as val FROM pension WHERE accumulated > 0")
        pension = [{'name': r['name'] or '이름없음', 'val': round(float(r['val'] or 0))} for r in cur.fetchall()]

        # 세입자 보증금 (사적 레버리지 — 순자산 차감 항목)
        cur.execute("""
            SELECT re.name as re_name, tc.contract_type, tc.deposit
            FROM tenant_contracts tc
            JOIN real_estate re ON re.id = tc.real_estate_id
            WHERE tc.deposit > 0
        """)
        tenant_deposits = [
            {'name': f"[{r['contract_type']}] {r['re_name']}", 'val': round(float(r['deposit'] or 0))}
            for r in cur.fetchall()
        ]

        cur.close()
        db.close()

        return jsonify({
            '주식+ETF': stocks + etfs,  # 테크트리·대시보드 파이차트와 동일 기준
            '코인': crypto,
            '현금/예금': cash + residence,
            '부동산': re_list,
            '연금': pension,
            '_tenant_deposits': tenant_deposits,
        })
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500

if __name__ == '__main__':
    init_db()
    app.run(debug=True, port=5000)
