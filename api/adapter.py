# SPDX-License-Identifier: GPL-3.0-or-later
"""Run on user's Windows PC: py -3.12 desktop_app.py
Local native webview + HTML/JavaScript bridge. No HTTP server is started here.
The author has not tested live game service compatibility or Windows GUI.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parent
SHELL_DEPS = Path.home() / 'BCSFE-Shop' / 'webview-packages'
if not getattr(sys, 'frozen', False) and SHELL_DEPS.is_dir():
    sys.path.insert(0, str(SHELL_DEPS))
from catfood_backend import Backend, Change, UserError, DEPS, APP_DIR, BACKEND_VERSION, INT32, ui_limit

class DesktopAPI:
    def __init__(self, backend=None):
        self._backend = backend if backend is not None else Backend()
        self._window = None
        self._lock = threading.Lock()

    def _confirm(self, title, message):
        return bool(self._window and self._window.create_confirmation_dialog(title, message))

    def _run(self, function):
        if not self._lock.acquire(blocking=False):
            return {'ok': False, 'message': '다른 작업이 진행 중입니다. 잠시 기다려 주세요.'}
        try:
            return {'ok': True, **function()}
        except UserError as error:
            return {'ok': False, 'message': str(error)}
        except Exception as error:
            return {'ok': False, 'message': f'작업 실패 ({type(error).__name__}). 코드·토큰 보호를 위해 원본 오류 내용은 표시하지 않습니다. 백업과 게임의 전송 상태를 확인하세요.'}
        finally:
            self._lock.release()

    def _state(self):
        items = [{'id': item.item_id, 'name': item.label, 'current': item.current, 'maximum': ui_limit(item)}
                 for item in self._backend.items.values() if item.item_id is not None and item.item_id not in {23,196,204,231,235}]
        food = next((item for item in items if item['id'] == 22), None)
        return {'connected': self._backend.save is not None and bool(items), 'current': food['current'] if food else None,
                'maximum': food['maximum'] if food else None, 'uploaded': self._backend.receipt is not None,
                'uncertain': self._backend.uncertain, 'supported_ids': [item['id'] for item in items], 'items': items}


    def status(self):
        # Avoid reading partially updated state while a worker owns the backend.
        return self._run(lambda: {'state': self._state(), 'message': 'HTML ↔ Python 연결 완료. 게임 연결은 세이브 불러오기로 확인합니다.'})

    def load_save(self, transfer_code, confirmation_code, country):
        def action():
            if not isinstance(transfer_code, str) or not isinstance(confirmation_code, str):
                raise UserError('코드는 문자열로 입력하세요.')
            if not transfer_code.strip() or not confirmation_code.strip():
                raise UserError('이어하기 코드와 인증번호를 모두 입력하세요.')
            if len(transfer_code) > 256 or len(confirmation_code) > 256:
                raise UserError('입력 코드가 너무 깁니다.')
            if country not in ('kr', 'en', 'jp', 'tw'):
                raise UserError('국가 코드를 확인하세요.')
            if self._backend.save is not None:
                raise UserError('이미 불러온 세이브가 있습니다. 계정을 바꾸려면 재실행하세요.')
            if not self._confirm('실제 세이브 불러오기', '본인 계정만 사용하세요. 서버 다운로드로 코드가 소모되거나 전송 상태가 변경될 수 있습니다.\n비암호화 백업에 계정 정보가 포함될 수 있습니다. 계정 제한·손상 위험을 이해하고 진행할까요?'):
                raise UserError('불러오기를 취소했습니다.')
            self._backend.download(transfer_code.strip(), confirmation_code.strip(), country)
            return {'state': self._state(), 'message': '실제 세이브를 불러왔습니다. 아직 수량을 수정하거나 업로드하지 않았습니다.'}
        return self._run(action)

    def _quantity(self, quantity, item_id=22):
        if type(quantity) is not int or not 1 <= quantity <= INT32:
            raise UserError('추가량은 1~2,147,483,647 정수여야 합니다.')
        if type(item_id) is not int or item_id in {23,196,204,231,235}:
            raise UserError('구 아이템 또는 잘못된 ID입니다.')
        if self._backend.save is None:
            raise UserError('먼저 실제 세이브를 불러오세요.')
        if self._backend.receipt is not None or self._backend.uncertain:
            raise UserError('이미 전송했거나 결과가 불확실하여 재전송을 차단했습니다.')
        matches = [item for item in self._backend.items.values() if item.item_id == item_id]
        if len(matches) != 1:
            raise UserError(f'아이템 {item_id}: 지원 미확인. 저장 위치를 임의로 추측하지 않습니다.')
        item = matches[0]
        target = item.current + quantity
        hard_max = 32767 if item.attribute == 'leadership' else INT32
        if target > hard_max:
            raise UserError(f'{item.label}: 저장 숫자 형식의 한도 {hard_max:,}를 넘습니다. 이 값은 경고로 해제할 수 없습니다.')
        return item, target


    def preview(self, quantity, item_id=22):
        def action():
            item, target = self._quantity(quantity, item_id)
            return {'current': item.current, 'add_quantity': quantity, 'target': target,
                    'large': quantity >= 100000 or target >= 100000 or target > ui_limit(item), 'maximum': ui_limit(item)}
        return self._run(action)


    def apply_cart(self, rows):
        def action():
            if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
                raise UserError('장바구니 항목은 1~500종이어야 합니다.')
            cart = {}; summary = []; seen = set(); large = False
            for row in rows:
                if not isinstance(row, dict): raise UserError('잘못된 장바구니 항목입니다.')
                item_id = row.get('id')
                if type(item_id) is not int or item_id in seen: raise UserError('중복 또는 잘못된 아이템 ID입니다.')
                seen.add(item_id)
                quantity = row.get('add_quantity')
                item, target = self._quantity(quantity, item_id)
                needs_warning = (quantity >= 100000 or target >= 100000 or target > ui_limit(item)
                                 or item.attribute in ('platinum_tickets', 'platinum_shards')
                                 or (item.attribute == 'catfruit' and getattr(self._backend.save, 'game_version', 160000) < 110400))
                large = large or needs_warning
                cart[item.key] = Change('추가', quantity, confirmed_large=needs_warning)
                summary.append(f'{item.label}: {item.current:,} + {quantity:,} = {target:,}' + (f' [에디터 설정값 {ui_limit(item):,} 초과]' if target > ui_limit(item) else ''))
            # Validate ALL changes and coupled constraints before a server request.
            self._backend.make_candidate(cart)
            text = '\n'.join(summary[:12])
            if len(summary) > 12: text += f'\n외 {len(summary)-12}종'
            if large and not self._confirm('설정 한도 초과 / 대량 변경 경고', text + '\n에디터 권장 수량 초과·대량 변경 또는 플래티넘 티켓/조각 등 별도 경고 항목입니다. 설정값 초과는 동의 후 진행합니다. 서버 거부·계정 제한·손상 위험이 있습니다. 동의해도 실제 반영은 보장되지 않습니다. 계속할까요?'):
                raise UserError('대량 변경을 취소했습니다.')
            if not self._confirm('실제 서버 업로드 최종 확인', text + '\n백업 후 서버로 전송합니다. 새 코드를 게임에서 이어받아야 반영됩니다. 진행할까요?'):
                raise UserError('업로드를 취소했습니다.')
            codes = self._backend.upload(cart)
            return {'state': self._state(), 'transfer_code': codes[0], 'confirmation_code': codes[1],
                    'message': '서버가 새 코드를 반환했습니다. 게임에서 이어받으세요. 실제 게임 반영은 아직 미확인입니다.'}
        return self._run(action)


    def recover_receipt(self):
        # Allows code recovery after a JS/UI refresh without resubmitting an upload.
        def action():
            codes = self._backend.receipt
            if codes is None:
                raise UserError('이 실행에서 확인된 새 코드가 없습니다.')
            return {'transfer_code': codes[0], 'confirmation_code': codes[1], 'state': self._state()}
        return self._run(action)

