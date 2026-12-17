# SPDX-License-Identifier: GPL-3.0-or-later
"""Personal single-owner hosted API. Never run multiple workers or replicas.
No live game service testing has been performed. Default mode is DEMO.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import threading
import time
from collections import deque
from types import SimpleNamespace

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from adapter import DesktopAPI
from catfood_backend import Backend, Item, read_item, write_item, new_value, INT32, UserError

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv('PRIVATE_DATA_DIR', str(ROOT / 'private-data'))).resolve()
PASSWORD = os.getenv('APP_PASSWORD', '')
REQUIRE_PW = bool(PASSWORD)
if REQUIRE_PW and len(PASSWORD) < 16:
    raise RuntimeError('APP_PASSWORD must be at least 16 characters (or leave it unset to disable the password).')
PW_HASH = hashlib.sha256(PASSWORD.encode()).digest()
del PASSWORD
LIVE = os.getenv('ENABLE_LIVE', '0') == '1'
COOKIE_SECURE = os.getenv('COOKIE_SECURE', '1') != '0'
TTL = 3600
LOCK = threading.Lock()
ACTIVE = None
ATTEMPTS = deque(maxlen=12)
os.umask(0o077)
DATA.mkdir(parents=True, exist_ok=True)
# Private ephemeral work directories only. Restart drops in-memory state.
for old in DATA.glob('session-*'):
    if old.is_dir() and not old.is_symlink():
        shutil.rmtree(old)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

class DemoBackend:
    def __init__(self, folder):
        self.folder = folder
        self.save = None
        self.items = {}
        self.receipt = None
        self.uncertain = False
        self.last_backup = None

    def download(self, transfer, pin, country):
        self.save = SimpleNamespace(catfood=3000, xp=10000, np=0)
        self.items = {key: Item(key, label, '테스트 재화', key, None, getattr(self.save,key), maximum, item_id=item_id)
                      for key,label,item_id,maximum in [('catfood','통조림',22,45000),('xp','XP',6,INT32),('np','NP',7,INT32)]}

    def make_candidate(self, cart):
        if self.save is None:
            raise UserError('먼저 모의 세이브를 불러오세요.')
        for key, change in cart.items():
            if key not in self.items:
                raise UserError('모의 지원 항목이 아닙니다.')
            new_value(self.items[key].current, change, INT32)
        return self.save

    def upload(self, cart):
        self.make_candidate(cart)
        for key, change in cart.items():
            item = self.items[key]
            write_item(self.save, item, item.current + change.amount)
        self.receipt = ('DEMO-NOT-A-GAME-CODE', 'DEMO')
        return self.receipt

class WebAdapter(DesktopAPI):
    def __init__(self, backend):
        super().__init__(backend)
        self.approved = False
    def _confirm(self, title, message):
        return self.approved


def origin_check(request):
    allowed = {request.url.scheme + '://' + request.url.netloc}
    configured = os.getenv('APP_ORIGIN', '').rstrip('/')
    render_origin = os.getenv('RENDER_EXTERNAL_URL', '').rstrip('/')
    railway_domain = os.getenv('RAILWAY_PUBLIC_DOMAIN', '').strip()
    if railway_domain:
        allowed.add('https://' + railway_domain)
    if configured:
        allowed.add(configured)
    if render_origin:
        allowed.add(render_origin)
    if request.headers.get('origin') not in allowed:
        raise HTTPException(403, '허용되지 않은 사이트의 요청입니다. APP_ORIGIN 설정을 확인하세요.')


def purge():
    global ACTIVE
    if ACTIVE and ACTIVE['expires'] < time.monotonic():
        shutil.rmtree(ACTIVE['folder'], ignore_errors=True)
        ACTIVE = None


def session(request, mutate=False):
    purge()
    sid = request.cookies.get('nyanko_session', '')
    if not ACTIVE or not sid or not hmac.compare_digest(sid, ACTIVE['sid']):
        raise HTTPException(401, '로그인이 만료됐습니다. 다시 로그인하세요. 서버 재시작 시 작업도 사라집니다.')
    if mutate:
        csrf = request.headers.get('x-csrf-token','')
        if not csrf or not hmac.compare_digest(csrf, ACTIVE['csrf']):
            raise HTTPException(403, '보안 토큰이 일치하지 않습니다. 새로고침하고 로그인하세요.')
    ACTIVE['expires'] = time.monotonic() + TTL
    return ACTIVE


async def body(request):
    origin_check(request)
    raw = await request.body()
    if len(raw)>16384:
        raise HTTPException(413, '요청이 너무 큽니다.')
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(400, '올바른 JSON을 보내세요.') from None
    if not isinstance(result, dict):
        raise HTTPException(400, '잘못된 요청입니다.')
    return result


@app.middleware('http')
async def guards(request: Request, call_next):
    # Limit streamed bodies too; do not log account fields or exception bodies.
    if request.method in ('POST', 'PUT', 'PATCH'):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 16384:
                return JSONResponse({'detail':'요청이 너무 큽니다.'}, status_code=413)
        # Starlette's cached request replays this validated body downstream.
        request._body = bytes(raw)
    try:
        response = await call_next(request)
    except Exception:
        response = JSONResponse({'detail':'서버 처리 실패. 업로드 중이었다면 재전송하지 말고 결과 코드를 확인하세요.'}, status_code=500)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Frame-Options'] = 'DENY'
    return response


def worker_post(function):
    async def wrapped(request: Request):
        data = await body(request)
        return await run_in_threadpool(function, request, data)
    wrapped.__name__ = function.__name__
    return wrapped


@app.get('/api/health')
def health():
    return {'ok':True, 'mode':'LIVE' if LIVE else 'DEMO', 'live_verified':False}


@app.post('/api/login')
@worker_post
def login(request, data):
    global ACTIVE
    password = data.get('password')
    with LOCK:
        now = time.monotonic()
        while ATTEMPTS and now - ATTEMPTS[0] > 60:
            ATTEMPTS.popleft()
        if len(ATTEMPTS) >= 6:
            raise HTTPException(429,'로그인 시도가 많습니다. 1분 뒤 다시 시도하세요.')
        ATTEMPTS.append(now)
        if REQUIRE_PW and (not isinstance(password,str) or len(password)>512 or not hmac.compare_digest(hashlib.sha256(password.encode()).digest(), PW_HASH)):
            raise HTTPException(401,'비밀번호가 맞지 않습니다.')
        purge()
        if ACTIVE:
            if request.cookies.get('nyanko_session') != ACTIVE['sid']:
                raise HTTPException(409,'개인용 단일 작업입니다. 기존 브라우저에서 로그아웃하거나 세션 만료 후 접속하세요.')
        else:
            folder = DATA / ('session-' + secrets.token_hex(16))
            folder.mkdir(mode=0o700)
            backend = Backend(folder) if LIVE else DemoBackend(folder)
            ACTIVE = {'sid':secrets.token_urlsafe(32),'csrf':secrets.token_urlsafe(32),'folder':folder,
                      'expires':now+TTL,'api':WebAdapter(backend),'preview':None}
        response = JSONResponse({'ok':True,'csrf':ACTIVE['csrf'],'mode':'LIVE' if LIVE else 'DEMO',
                                 'message':'실서버 요청 모드 / 호환성 미검증' if LIVE else '모의 테스트 전용 / 실제 계정 코드를 입력하지 마세요.'})
        response.set_cookie('nyanko_session',ACTIVE['sid'],max_age=TTL,httponly=True,secure=COOKIE_SECURE,samesite='strict',path='/api')
        return response


@app.get('/api/status')
def status(request: Request):
    with LOCK:
        s=session(request)
        result=s['api'].status()
        result.update(mode='LIVE' if LIVE else 'DEMO', csrf=s['csrf'])
        result['message']='호스팅 Python API 연결됨 · '+('실서버 요청 모드 / 게임 호환성 미검증' if LIVE else '모의 모드 / 실게임 미연결')
        return result


@app.post('/api/load')
@worker_post
def load(request, data):
    with LOCK:
        s=session(request,True)
        if data.get('confirmed') is not True:
            raise HTTPException(400,'다운로드 위험 확인이 필요합니다.')
        api=s['api']; api.approved=True
        try:
            result=api.load_save(data.get('transfer_code'), data.get('confirmation_code'), data.get('country'))
            if not LIVE and result.get('ok'):
                result['message']='모의 데이터 3종을 불러왔습니다. 실제 게임에 접속하지 않았습니다.'
            return result
        finally:
            api.approved=False


@app.post('/api/preview')
@worker_post
def preview(request, data):
    with LOCK:
        s=session(request,True); api=s['api']; rows=data.get('rows')
        s['preview']=None
        if not isinstance(rows,list) or not 1<=len(rows)<=107:
            raise HTTPException(400,'항목은 1~107종이어야 합니다.')
        summary=[]; seen=set()
        try:
            for row in rows:
                if not isinstance(row,dict) or set(row) != {'id','add_quantity'}:
                    raise UserError('잘못된 장바구니입니다.')
                item_id=row['id']
                if type(item_id) is not int or item_id in seen:
                    raise UserError('중복 또는 잘못된 아이템 ID입니다.')
                seen.add(item_id)
                item,target=api._quantity(row['add_quantity'],item_id)
                summary.append(f'{item.label}: {item.current:,} + {row["add_quantity"]:,} = {target:,}')
        except UserError as exc:
            return {'ok':False,'message':str(exc)}
        token=secrets.token_urlsafe(32)
        s['preview']={'token':token,'rows':rows,'expires':time.monotonic()+120}
        return {'ok':True,'token':token,'summary':summary,'mode':'LIVE' if LIVE else 'DEMO'}


@app.post('/api/commit')
@worker_post
def commit(request, data):
    with LOCK:
        s=session(request,True); p=s['preview']
        token=data.get('token')
        if not p or p['expires']<time.monotonic() or not isinstance(token,str) or not hmac.compare_digest(token,p['token']):
            raise HTTPException(409,'미리보기 확인이 만료되었거나 이미 사용됐습니다. 자동 재전송하지 않습니다.')
        if data.get('confirmed') is not True or data.get('warnings_accepted') is not True:
            raise HTTPException(400,'변경 위험과 최종 업로드 확인이 필요합니다.')
        s['preview']=None  # Consume BEFORE upload; no transparent retries.
        api=s['api']; api.approved=True
        try:
            result=api.apply_cart(p['rows'])
            if not LIVE and result.get('ok'):
                result['message']='모의 처리 완료. 실제 계정/게임에 반영하지 않았습니다. DEMO 코드는 사용할 수 없습니다.'
            return result
        finally:
            api.approved=False


@app.post('/api/receipt')
@worker_post
def receipt(request, data):
    with LOCK:
        return session(request,True)['api'].recover_receipt()


@app.post('/api/backup')
@worker_post
def backup(request, data):
    with LOCK:
        s=session(request,True)
        path=s['api']._backend.last_backup
        if not LIVE or not path or not Path(path).is_file():
            raise HTTPException(404,'보관된 실제 세이브 백업이 없습니다.')
        if not Path(path).resolve().is_relative_to(s['folder'].resolve()):
            raise HTTPException(403,'잘못된 백업 경로입니다.')
        return FileResponse(path,media_type='application/octet-stream',filename='private_save_backup.sav')


@app.post('/api/logout')
@worker_post
def logout(request, data):
    global ACTIVE
    with LOCK:
        s=session(request,True)
        shutil.rmtree(s['folder'],ignore_errors=True)
        ACTIVE=None
        response=JSONResponse({'ok':True,'message':'서버 임시 작업을 삭제했습니다.'})
        response.delete_cookie('nyanko_session',path='/api')
        return response


@app.get('/')
def index():
    return FileResponse(ROOT/'site/index.html',media_type='text/html')
