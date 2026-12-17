# SPDX-License-Identifier: GPL-3.0-or-later
# BCSFE Cart GUI, source distributed under GPL-3.0-or-later.
# Backend: https://github.com/fieryhenry/BCSFE-Python (fieryhenry, GPL-3.0-or-later)
# Adapter reviewed against upstream main dedcc8c6bfb33b801dc750e6e8d738c0abc1885f (3.6.1).
# No live server / Windows GUI testing has been performed by the author.
"""Python 3.12 desktop GUI. Run normally, or --demo, or --self-test.
Real mode requires bcsfe==3.6.1. Installation is explicit, never automatic.
Backups contain sensitive account data; do not share the application folder.
"""
from __future__ import annotations
import contextlib
import copy
from dataclasses import dataclass, replace
from datetime import datetime
import importlib
import importlib.metadata
import importlib.resources
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import unittest
import webbrowser

BACKEND_VERSION = '3.6.1'
PROJECT = 'https://github.com/fieryhenry/BCSFE-Python'
APP_DIR = Path.home() / 'BCSFE-Shop'
DEPS = APP_DIR / 'python-packages'
INT32 = 2147483647

class UserError(Exception):
    """A message deliberately safe for display; do not include codes or tokens."""

class QuietWriter:
    def write(self, text):
        return len(text)
    def flush(self):
        pass
    def isatty(self):
        return False

class NoSensitiveLogger:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None

@contextlib.contextmanager
def quiet_backend():
    # Upstream error output can include authentication material. Never display it.
    with contextlib.redirect_stdout(QuietWriter()), contextlib.redirect_stderr(QuietWriter()):
        yield

@dataclass(frozen=True)
class Item:
    key: str
    label: str
    category: str
    attribute: str
    index: int | None
    current: int
    maximum: int
    managed: str | None = None
    item_id: int | None = None
    amount_field: str | None = None

@dataclass(frozen=True)
class GalleryCard:
    key: str
    label: str
    category: str
    item_id: int | None
    current: int | None
    maximum: int
    editable: bool

UI_MAXIMUM = 100000

def resolve_path(value, path):
    for part in path.split('.'):
        value = getattr(value, part)
    return value

def read_item(save, item):
    value = resolve_path(save, item.attribute)
    if item.index is not None:
        value = value[item.index]
    return getattr(value, item.amount_field) if item.amount_field else value

def write_item(save, item, amount):
    if item.index is not None:
        target = resolve_path(save, item.attribute)
        if item.amount_field:
            setattr(target[item.index], item.amount_field, amount)
        else:
            target[item.index] = amount
    else:
        parent, _, name = item.attribute.rpartition('.')
        setattr(resolve_path(save, parent) if parent else save, name, amount)

def ui_limit(item):
    return max(0, min(INT32, item.maximum))

def make_gallery(items, entries=None, names=None):
    categories = {0:'기타', 1:'이벤트 티켓', 2:'능력 관련', 3:'전투 아이템', 4:'열매·진화 재료', 5:'캣츠아이', 6:'캣츠비탄', 7:'성 개발 재료', 8:'이벤트 티켓', 9:'기간제 아이템', 10:'이벤트 티켓', 11:'미궁 메달', 12:'보물 상자'}
    cards = {}
    seen = set()
    for key, item in items.items():
        cards[key] = GalleryCard(key, item.label, item.category, item.item_id, item.current, ui_limit(item), True)
        if item.item_id is not None:
            seen.add(item.item_id)
    for entry in entries or []:
        item_id = entry.id
        if item_id in seen:
            continue
        label = None
        if names is not None:
            try:
                label = names.get_name(item_id)
            except Exception:
                pass
        if not label:
            label = f'아이템 #{item_id} (이름 미수신)'
        key = f'catalog:{item_id}'
        cards[key] = GalleryCard(key, label, categories.get(entry.category, '기타'), item_id, None, 0, False)
    return cards

@dataclass(frozen=True)
class Change:
    mode: str
    amount: int
    confirmed_large: bool = False

def new_value(current: int, change: Change, maximum: int) -> int:
    if change.mode not in ('추가', '최종 수량'):
        raise UserError('알 수 없는 변경 방식입니다.')
    if type(change.amount) is not int or change.amount < 0:
        raise UserError('수량은 0 이상의 정수여야 합니다.')
    result = current + change.amount if change.mode == '추가' else change.amount
    if result < 0 or result > maximum:
        raise UserError(f'최종 수량은 0~{maximum:,} 범위여야 합니다. 이 범위도 계정 안전을 보장하지 않습니다.')
    return result

SCALARS = [
    ('catfood', '통조림', 'catfood', 22, 'CATFOOD'),
    ('xp', 'XP', 'xp', 6, None),
    ('np', 'NP', 'np', 7, None),
    ('normal_tickets', '냥코 티켓', 'normal_tickets', 20, None),
    ('rare_tickets', '레어 티켓', 'rare_tickets', 21, 'RARE_TICKET'),
    ('platinum_tickets', '플래티넘 티켓', 'platinum_tickets', 29, 'PLATINUM_TICKET'),
    ('legend_tickets', '레전드 티켓', 'legend_tickets', 145, 'LEGEND_TICKET'),
    ('platinum_shards', '플래티넘 조각', None, 157, None),
    ('leadership', '리더십', 'leadership', 105, None),
    ('hundred_million_ticket', '1억 기념 티켓', 'hundred_million_tickets', 212, None),
]
ARRAYS = [
    ('catfruit', '열매·진화 재료', 'catfruit_new', 4),
    ('catseyes', '캣츠아이', 'catseyes', 5),
    ('catamins', '캣츠비탄', 'catamins', 6),
    ('labyrinth_medals', '미궁 메달', 'labyrinth_medals', 11),
    ('treasure_chests', '보물 상자', 'treasure_chests', 12),
]

def limit_for(manager, key, fallback=INT32):
    value = getattr(manager, key, fallback) if key else fallback
    return min(fallback, value) if type(value) is int and value >= 0 else fallback

class Backend:
    def __init__(self, folder=APP_DIR):
        self.folder = Path(folder)
        self.core = None
        self.save = None
        self.items = {}
        self.uncertain = False
        self.pending = None
        self.receipt = None
        self.last_backup = None
        self.gallery = {}
        self.gallery_entries = []
        self.gallery_names = None

    def setup(self):
        if self.core is not None:
            return
        if not getattr(sys, 'frozen', False) and DEPS.is_dir() and str(DEPS) not in sys.path:
            sys.path.insert(0, str(DEPS))
        try:
            with quiet_backend():
                import bcsfe
                from bcsfe import core
            installed = getattr(bcsfe, '__version__', 'unknown')
            if installed != BACKEND_VERSION:
                raise UserError(f'이 GUI는 BCSFE {BACKEND_VERSION}용입니다. 설치 버튼으로 맞는 버전을 설치한 후 재실행하세요.')
            self.folder.mkdir(parents=True, exist_ok=True)
            data_dir = self.folder / 'backend-data'
            data_dir.mkdir(exist_ok=True)
            with quiet_backend():
                core.set_data_dir_path(core.Path(str(data_dir)))
                resources = importlib.resources.files('bcsfe').joinpath('files')
                bcsfe.copy_to_data_dir(resources, resources)
                core.print_config_err = False
                core.core_data.init_data()
                core.core_data.logger = NoSensitiveLogger()
            self.core = core
        except UserError:
            raise
        except Exception as error:
            raise UserError(f'BCSFE 초기화 실패 ({type(error).__name__}). 설치 후 GUI를 다시 실행하세요. 코드·토큰 보호를 위해 원본 오류 내용은 표시하지 않습니다.') from None

    def backup(self, save, tag):
        directory = self.folder / 'backups'
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != 'nt':
            directory.chmod(0o700)
        name = datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + tag + '.sav'
        path = directory / name
        with quiet_backend():
            save.to_file(self.core.Path(str(path)))
        if not path.is_file() or path.stat().st_size == 0:
            raise UserError('백업 파일 저장을 확인하지 못했습니다. 업로드하지 않습니다.')
        if os.name != 'nt':
            path.chmod(0o600)
        self.last_backup = path
        return path

    def download(self, transfer, pin, country):
        if country not in ('kr', 'en', 'jp', 'tw'):
            raise UserError('지원하지 않는 국가 코드입니다.')
        if not transfer.strip() or not pin.strip():
            raise UserError('이어하기 코드와 인증번호를 모두 입력하세요.')
        if self.save is not None:
            raise UserError('이미 세이브를 불러왔습니다. 계정을 바꾸려면 프로그램을 다시 실행하세요.')
        self.setup()
        core = self.core
        directory = self.folder / 'backups'
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != 'nt':
            directory.chmod(0o700)
        raw_path = directory / (datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_received_raw.sav')
        with quiet_backend():
            core.set_transfer_backup_path(core.Path(str(raw_path)))
            handler, result = core.ServerHandler.from_codes(
                transfer.strip(), pin.strip(), core.CountryCode(country),
                core.GameVersion(160000), print=False, save_backup=True)
        if handler is None:
            raise UserError('불러오기 실패: 코드·국가·전송 상태·인터넷 연결 또는 백엔드 호환성을 확인하세요. 확인 완료로 처리하지 않았습니다.')
        if raw_path.is_file() and os.name != 'nt':
            raw_path.chmod(0o600)
        self.save = handler.save_file
        self.uncertain = False
        self.receipt = None
        # Cache a usable copy including response-supplied credentials before editing.
        self.backup(self.save, 'original_private')
        self.items = self.catalog()
        if not self.items:
            raise UserError('다운로드는 되었으나 지원 항목을 읽지 못했습니다. 백업을 보관하세요.')
        return list(self.items.values())

    def catalog(self):
        save, core = self.save, self.core
        limits = core.core_data.max_value_manager
        names = None
        buy = None
        fruit_names = None
        fruit_ids = []
        # Names are optional. Failed game-data lookup must not guess item offsets.
        with quiet_backend():
            try:
                names = core.core_data.get_gatya_item_names(save)
                buy = core.core_data.get_gatya_item_buy(save)
            except Exception:
                pass
            try:
                fruits = core.Matatabi(save)
                fruit_names = fruits.get_names()
                fruit_ids = [fruit.id for fruit in fruits.matatabi or []]
            except Exception:
                pass
        def name_for(item_id, fallback):
            if names is not None:
                try:
                    value = names.get_name(item_id)
                    if value:
                        return value
                except Exception:
                    pass
            return fallback
        found = {}
        for attr, label, limit_key, item_id, managed in SCALARS:
            value = getattr(save, attr, None)
            if type(value) is not int or value < 0:
                continue
            hard_limit = 32767 if attr == 'leadership' else INT32
            maximum = limit_for(limits, limit_key, hard_limit)
            if attr == 'platinum_shards':
                maximum = min(maximum, max(0, (limit_for(limits, 'platinum_tickets') - getattr(save, 'platinum_tickets', 0)) * 10 + 9))
            found[attr] = Item(attr, name_for(item_id, label), '기본 재화·티켓', attr, None, value, maximum, managed, item_id)
        for attr, category, limit_key, category_id in ARRAYS:
            values = getattr(save, attr, None)
            if not isinstance(values, list):
                continue
            labels = []
            ids = []
            if attr == 'catfruit':
                labels = list(fruit_names or [])
                ids = fruit_ids
            elif buy is not None:
                try:
                    entries = buy.get_by_category(category_id) or []
                    # Match upstream BasicItems' sorted category-list position.
                    labels = [name_for(entry.id, f'{category} #{index}') for index, entry in enumerate(entries)]
                    ids = [entry.id for entry in entries]
                except Exception:
                    pass
            maximum = limit_for(limits, limit_key)
            if attr == 'catfruit' and save.game_version < 110400:
                maximum = limit_for(limits, 'catfruit_old')
            for index, value in enumerate(values):
                if type(value) is not int or value < 0:
                    continue
                label = labels[index] if index < len(labels) and labels[index] else f'{category} [저장 인덱스 {index}; 이름 미확인]'
                key = f'{attr}:{index}'
                found[key] = Item(key, label, category, attr, index, value, maximum, item_id=ids[index] if index < len(ids) else None)
        # Additional containers verified against upstream BattleItems / BaseMaterials.
        for path, category, category_id, limit_key in [
            ('battle_items.items', '전투 아이템', 3, 'battle_items'),
            ('ototo.base_materials.materials', '성 개발 재료', 7, 'base_materials')]:
            try:
                values = resolve_path(save, path)
            except AttributeError:
                continue
            if not isinstance(values, list):
                continue
            entries = []
            if buy is not None:
                try:
                    entries = buy.get_by_category(category_id) or []
                except Exception:
                    pass
            for index, value in enumerate(values):
                if type(getattr(value, 'amount', None)) is not int or value.amount < 0:
                    continue
                item_id = entries[index].id if index < len(entries) else None
                label = name_for(item_id, f'{category} [저장 인덱스 {index}]') if item_id is not None else f'{category} [저장 인덱스 {index}; 이름 미확인]'
                key = f'{path}:{index}'
                found[key] = Item(key, label, category, path, index, value.amount, limit_for(limits, limit_key), item_id=item_id, amount_field='amount')
        # IDs with no definitive category mapping stay unavailable; never guess them.
        counts = {}
        for item in found.values():
            counts[item.item_id] = counts.get(item.item_id, 0) + 1
        found = {key: item for key, item in found.items()
                 if item.item_id is not None and item.item_id not in {23,196,204,231,235}
                 and counts[item.item_id] == 1}
        self.gallery_entries = list(getattr(buy, 'buy', None) or [])
        self.gallery_names = names
        self.gallery = make_gallery(found, self.gallery_entries, names)
        return found

    def make_candidate(self, cart):
        if self.save is None:
            raise UserError('먼저 실제 세이브를 불러오세요.')
        if not cart:
            raise UserError('장바구니가 비어 있습니다.')
        if self.uncertain:
            raise UserError('이전 업로드 결과가 불확실합니다. 중복 전송을 막기 위해 재업로드를 차단했습니다. 백업을 보관하세요.')
        # Validate every row before changing a detached copy.
        planned = []
        for key, change in cart.items():
            if key not in self.items:
                raise UserError('현재 세이브에 없는 항목입니다.')
            item = self.items[key]
            if item.item_id in {23,196,204,231,235}:
                raise UserError('구 아이템은 추가할 수 없습니다.')
            # Editor preference cap is a warning, not a binary storage bound.
            hard_max = 32767 if item.attribute == 'leadership' else INT32
            target = new_value(item.current, change, hard_max)
            if (target > ui_limit(item) or change.amount >= 100000 or target >= 100000) and not change.confirmed_large:
                raise UserError('에디터 설정 한도 초과 또는 10만 이상 변경은 경고 동의가 필요합니다.')
            planned.append((item, target))
        candidate = copy.deepcopy(self.save)
        for item, target in planned:
            write_item(candidate, item, target)
            delta = target - item.current
            if item.managed and delta:
                core = self.core
                enum_value = getattr(core.ManagedItemType, item.managed)
                core.BackupMetaData(candidate).add_managed_item(core.ManagedItem.from_change(delta, enum_value))
        if candidate.game_version < 110400 and any(item.attribute == 'catfruit' for item, _ in planned):
            cap = limit_for(self.core.core_data.max_value_manager, 'catfruit_old')
            if sum(candidate.catfruit) > cap and not any(change.confirmed_large for key, change in cart.items() if self.items[key].attribute == 'catfruit'):
                raise UserError('구버전 열매 합계 설정값 초과 경고에 동의해 주세요.')
        if any(item.attribute in ('platinum_shards', 'platinum_tickets') for item, _ in planned):
            remaining = max(0, (limit_for(self.core.core_data.max_value_manager, 'platinum_tickets') - getattr(candidate, 'platinum_tickets', 0)) * 10 + 9)
            if getattr(candidate, 'platinum_shards', 0) > remaining and not any(change.confirmed_large for key, change in cart.items() if self.items[key].attribute in ('platinum_shards', 'platinum_tickets')):
                raise UserError('플래티넘 티켓·조각 합산 설정값 초과 경고에 동의해 주세요.')
        return candidate

    def upload(self, cart):
        if self.receipt is not None:
            raise UserError('이미 업로드를 완료했습니다. 표시된 새 코드를 게임에서 사용하세요.')
        candidate = self.make_candidate(cart)
        self.backup(candidate, 'before_upload_private')
        self.pending = candidate
        core = self.core
        class ExistingAccountOnly(core.ServerHandler):
            def create_new_account(self, *args, **kwargs):
                raise UserError('원래 계정 인증에 실패했습니다. 계정 자동 재생성은 허용하지 않습니다.')
            def get_new_inquiry_code(self, *args, **kwargs):
                raise UserError('새 계정 생성은 허용하지 않습니다.')
        # Once a request may have been sent, an ambiguous result must not be retried.
        self.uncertain = True
        with quiet_backend():
            codes = ExistingAccountOnly(candidate, print=False).get_codes(tries=1)
        if not isinstance(codes, tuple) or len(codes) != 2 or not all(str(code).strip() for code in codes):
            raise UserError('서버가 새 코드를 반환하지 않았습니다. 결과가 불확실하여 재전송을 차단했습니다. 원본·전송 전 백업을 보관하고 게임 전송 상태를 확인하세요.')
        self.receipt = tuple(str(code) for code in codes)
        self.save = candidate
        self.uncertain = False
        try:
            self.items = self.catalog_without_network()
        except Exception:
            pass
        # Do not turn a successful server response into a failure due to disk I/O.
        try:
            self.backup(candidate, 'uploaded_private')
        except Exception:
            pass
        return self.receipt

    def catalog_without_network(self):
        updated = {}
        for key, item in self.items.items():
            value = read_item(self.save, item)
            updated[key] = replace(item, current=value)
        self.gallery = make_gallery(updated, getattr(self, 'gallery_entries', []), getattr(self, 'gallery_names', None))
        return updated
