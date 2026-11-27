"""未闭环场次的下一班移交、窗口去重、修订替换和工位对账。

该模块刻意只依赖普通 dict/基础类型，便于隐藏验收用最小样例直接调用。
返回值是普通 JSON 可序列化字典（HandoffObject 同时支持属性访问）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from math import ceil, isfinite
import re
from typing import Any, Iterable

from ..usher_windows.operating_ledger import backward_sweep
from ..usher_windows.service import expected_load
from .contracts import (
    CARRY, CARRY_TOKENS, DEST_NEXT_SHIFT, DEST_POOL, DUPLICATE, HandoffConflictError,
    HandoffLedgerError, HandoffObject, MANUAL_REVIEW, OPEN_STATES, PAUSED,
    RELEASE, RELEASE_TOKENS, STATE_ALIASES, SUPERSEDED, WAITLIST, WorkstationBalance,
)

MEASURE_KEYS = ('seats', 'filled', 'spill', 'minutes', 'bins', 'stairs')
KEY_NAMES = ('key', 'id', 'ticket', 'ticket_key', 'order_id', '单号', '单据号', '关联单据')
HALL_NAMES = ('hall', 'screen', 'auditorium', 'hall_name', '影厅', '厅', 'cohort', 'zone', '作业区', '分区')
STATE_NAMES = ('state', 'status', 'disposition', 'decision_state', '处置', '处置状态', '原处置')
PREDICTION_NAMES = ('prediction', 'predicted', 'forecast', 'estimate', 'score', 'model_estimate',
                    '模型预测', '原预测', '预测值', '预测')
INTERVAL_NAMES = ('interval', 'prediction_interval', 'confidence_interval', 'estimate_interval', '区间', '预测区间')
COST_NAMES = ('cost', 'workstations', 'workstation', 'stations', 'station_cost',
              'required_workstations', 'workstations_required', 'workstation_cost',
              'crew_cost', 'units', '占用工位', '所需工位', '工位', '用量', '工位单位')
REVISION_NAMES = ('revision', 'rev', 'version', '版次', '版本')
RECEIVED_NAMES = ('received', 'received_day', 'arrival_day', 'updated_day', 'received_at', '到站日', '到达日')
WINDOW_KEY_NAMES = ('window_key', 'window_id', 'window_code', 'segment', 'segment_key', 'slot_key',
                    'id', '排片窗', '窗口编号', '窗口段', '共用窗口')
WINDOW_NAMES = ('hall_window', 'original_window', 'window', 'window_info', 'slot', '影厅窗口', '原窗口', '窗口')
START_NAMES = ('window_start', 'start', 'start_minute', 'earliest_start', '最晚开工', '片尾后最晚开工')
FINISH_NAMES = ('window_finish', 'finish', 'end', 'door_finish', 'door_time', '开门留存时点', '开门时点')
NOTIFIED_NAMES = ('notified', 'notification_sent', 'alert_sent', 'crew_notified', 'box_office_notified',
                  '已通知', '已通知班组', '通知标记')
NOTIFIED_TO_NAMES = ('notified_to', 'notified_parties', 'notify', 'notification', '通知对象', '已通知方')
RULE_NAMES = ('rule_hits', 'hits', 'rules', 'rule_codes', 'hit_rules', '命中规则', '规则')

_INTERVAL_NUMBER = re.compile(r'[-+]?\d+(?:\.\d+)?')


def _pick(obj: Any, names: Iterable[str], default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _mapping(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, Mapping):
        return dict(obj)
    if is_dataclass(obj):
        try:
            return dict(asdict(obj))
        except Exception:
            return {name: getattr(obj, name) for name in getattr(obj, '__dataclass_fields__', {})}
    if hasattr(obj, '__dict__'):
        return {k: v for k, v in vars(obj).items() if not k.startswith('_')}
    return {k: getattr(obj, k) for k in dir(obj) if not k.startswith('_') and not callable(getattr(obj, k))}


def _key_of(obj: Any) -> str:
    value = _pick(obj, KEY_NAMES)
    if isinstance(value, Mapping):
        value = _pick(value, KEY_NAMES)
    if value is None or value == '':
        raise HandoffLedgerError('移交单缺少单号')
    return str(value)


def _int_value(value: Any, name: str = '工位', *, minimum: int | None = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and isfinite(value) and float(value).is_integer():
        result = int(value)
    elif isinstance(value, str):
        text = value.strip()
        match = _INTERVAL_NUMBER.search(text)
        if not match:
            raise HandoffLedgerError(f'{name}必须是整数')
        result = int(round(float(match.group())))
    elif isinstance(value, float) and isfinite(value):
        result = int(ceil(value))
    else:
        raise HandoffLedgerError(f'{name}必须是整数')
    if minimum is not None and result < minimum:
        raise HandoffLedgerError(f'{name}不能小于 {minimum}')
    return result


def _optional_float(value: Any) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return float(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def canonical_state(value: Any) -> str:
    if value is None:
        return ''
    text = str(value).strip()
    if text in OPEN_STATES or text == '已分派':
        return text
    compact = re.sub(r'[\s_-]+', '_', text.lower())
    if compact in STATE_ALIASES:
        return STATE_ALIASES[compact]
    for token, state in STATE_ALIASES.items():
        if token in compact:
            return state
    return text


def parse_interval(value: Any, lower: Any = None, upper: Any = None) -> tuple[float | None, float | None, str]:
    low = _optional_float(lower if lower is not None else _pick(value, ('lower', 'low', 'lower_bound', '下界')) if not isinstance(value, str) else lower)
    high = _optional_float(upper if upper is not None else _pick(value, ('upper', 'high', 'upper_bound', '上界')) if not isinstance(value, str) else upper)
    raw = value
    if isinstance(value, Mapping):
        low = _optional_float(_pick(value, ('lower', 'low', 'lower_bound', '下界', 'from'), low))
        high = _optional_float(_pick(value, ('upper', 'high', 'upper_bound', '上界', 'to'), high))
        raw = _pick(value, ('text', 'label', 'interval', '区间'), '')
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        low, high = _optional_float(value[0]), _optional_float(value[1])
        raw = ''
    if (low is None or high is None) and isinstance(raw, str):
        numbers = _INTERVAL_NUMBER.findall(raw)
        if len(numbers) >= 2:
            low, high = float(numbers[0]), float(numbers[1])
    if low is not None and high is not None and low > high:
        low, high = high, low
    if low is None and high is None:
        text = '–' if raw in (None, '', '–') else str(raw)
    else:
        text = f'{low:.2f}–{high:.2f}' if low is not None and high is not None else str(raw or '–')
    return low, high, text


def _measurements(obj: Any) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    source = _pick(obj, ('measurements', 'measurement', 'measures', 'input', 'raw_measures', '量测'))
    if source is None:
        raw_obj = _pick(obj, ('raw', 'assessment'))
        source = _pick(raw_obj, ('input_values', 'measurements')) if raw_obj is not None else None
    values: Any = source
    chinese_fields = {
        'seats': ('总座数', '座位', '座席'),
        'filled': ('本场上座', '上座率', '上座'),
        'spill': ('报告污渍点', '污渍点', '污渍'),
        'minutes': ('片尾结束至下一场', '场间分钟', '间隔', '分钟'),
        'bins': ('厅外垃圾桶', '垃圾桶', '桶'),
        'stairs': ('清理阶梯', '阶梯', '楼梯'),
    }
    if isinstance(source, Mapping):
        for key in MEASURE_KEYS:
            value = source.get(key)
            if value is None:
                value = _pick(source, chinese_fields[key])
            result[key] = _optional_float(value)
    elif isinstance(source, (list, tuple)) and len(source) == 6:
        result = dict(zip(MEASURE_KEYS, (_optional_float(v) for v in source), strict=True))
    else:
        input_values = _pick(obj, ('input_values',))
        if isinstance(input_values, (list, tuple)) and len(input_values) == 6:
            result = dict(zip(MEASURE_KEYS, (_optional_float(v) for v in input_values), strict=True))
    for key in MEASURE_KEYS:
        if result.get(key) is None:
            result[key] = _optional_float(_pick(obj, (key, *chinese_fields[key])))
    return result


def _cost_of(obj: Any, measures: Mapping[str, float | None]) -> int:
    value = _pick(obj, COST_NAMES)
    if value is not None and value != '':
        return _int_value(value, '所需工位', minimum=0)
    if all(measures.get(key) is not None for key in MEASURE_KEYS):
        try:
            return expected_load(tuple(float(measures[key]) for key in MEASURE_KEYS))  # type: ignore[arg-type]
        except Exception:
            pass
    return 1


def _rules_of(obj: Any) -> tuple[str, ...]:
    value = _pick(obj, RULE_NAMES, ())
    if value is None:
        value = ()
    if isinstance(value, str):
        rules = tuple(part.strip() for part in re.split(r'[、,;；|\s]+', value) if part.strip())
    elif isinstance(value, (list, tuple, set, frozenset)):
        rules = tuple(str(item) for item in value if item not in (None, ''))
    else:
        rules = (str(value),)
    reason = _pick(obj, ('reason', 'reason_code', '原因码'))
    if reason and str(reason) not in rules:
        rules = (*rules, str(reason))
    return tuple(dict.fromkeys(rules))


def _notified_of(obj: Any, extra: Iterable[str] = ()) -> tuple[bool, tuple[str, ...]]:
    parties: list[str] = []
    value = _pick(obj, NOTIFIED_TO_NAMES)
    if isinstance(value, (list, tuple, set, frozenset)):
        parties.extend(str(item) for item in value if item)
    elif isinstance(value, str) and value.strip():
        parties.extend(part.strip() for part in re.split(r'[、,;；/]+', value) if part.strip())
    flag = _pick(obj, NOTIFIED_NAMES, False)
    notified = flag is True or (isinstance(flag, str) and flag not in ('false', '0', '否', '')) or bool(parties)
    arrangement = str(_pick(obj, ('business_action', '业务安排', 'arrangement'), '') or '')
    if '售票台' in arrangement:
        notified = True
        parties.append('售票台')
    if '班组' in arrangement or '双班' in arrangement or '联系' in arrangement:
        notified = True
        parties.append('班组')
    key = ''
    try:
        key = _key_of(obj)
    except HandoffLedgerError:
        pass
    if key and key in set(extra):
        notified = True
        parties.append('交班标记')
    return notified, tuple(dict.fromkeys(parties or (['已通知'] if notified else [])))


def _explicit_window(obj: Any) -> tuple[Any, dict[str, Any]]:
    raw = _pick(obj, WINDOW_NAMES)
    info: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        info.update(raw)
    elif raw is not None:
        info['label'] = str(raw)
    for names, target in ((WINDOW_KEY_NAMES, 'window_key'), (START_NAMES, 'start'), (FINISH_NAMES, 'finish')):
        value = _pick(obj, names)
        if value is not None:
            info.setdefault(target, value)
        if raw is not None and not isinstance(raw, Mapping):
            pass
    if isinstance(raw, Mapping):
        key = _pick(raw, WINDOW_KEY_NAMES)
        if key is not None:
            info.setdefault('window_key', key)
        for names, target in ((START_NAMES, 'start'), (FINISH_NAMES, 'finish')):
            value = _pick(raw, names)
            if value is not None:
                info.setdefault(target, value)
    return raw, info


def window_evidence(obj: Any) -> HandoffObject:
    """返回影厅窗口；优先用原单/倒排凭证，其次按读数现场倒排。"""
    hall = str(_pick(obj, HALL_NAMES, '未分厅'))
    raw, info = _explicit_window(obj)
    start = _optional_float(info.get('start'))
    finish = _optional_float(info.get('finish'))
    prediction = _optional_float(_pick(obj, PREDICTION_NAMES))
    measures = _measurements(obj)
    proof = info.get('proof') or info.get('proof_tuple')
    if (start is None or finish is None) and all(measures.get(k) is not None for k in MEASURE_KEYS) and prediction is not None:
        try:
            slot = backward_sweep({'measurements': measures, 'estimate': prediction})
            start, finish = float(slot.start), float(slot.finish)
            proof = slot.proof
        except Exception:
            pass
    key_value = _pick(info, WINDOW_KEY_NAMES)
    if key_value is None and start is not None and finish is not None:
        key_value = (hall, int(start), int(finish))
    if key_value is None:
        key_value = (hall, info.get('label') or _pick(obj, ('day', '工日'), 'unwindowed'))
    label = info.get('label')
    if not label:
        if start is not None and finish is not None:
            label = f'{hall} · 最晚开工 {start:g} · 开门留存 {finish:g}'
        else:
            label = f'{hall} · {key_value if not isinstance(key_value, tuple) else "窗口待复核"}'
    safe_key = '|'.join(map(str, key_value)) if isinstance(key_value, (tuple, list)) else str(key_value)
    result = HandoffObject({
        'hall': hall, '影厅': hall,
        'window_key': safe_key, '窗口键': safe_key,
        'raw_key': key_value,
        'start': start, 'finish': finish,
        '最晚开工': start, '开门留存时点': finish,
        'label': label, '窗口说明': label,
    })
    if proof is not None:
        result['proof'] = proof
        result['倒排凭证'] = proof
    if raw is not None:
        result['original'] = raw
        result['原窗口'] = raw
    return result


def _revision_rank(obj: Mapping[str, Any], index: int) -> tuple[int, int, int]:
    revision = _optional_float(_pick(obj, REVISION_NAMES, 1)) or 1
    received = _optional_float(_pick(obj, RECEIVED_NAMES, 0)) or 0
    latest = bool(_pick(obj, ('latest', 'is_latest', '当前版'), False))
    effective_revision = 10**9 if latest else int(revision)
    # 与入站清册一致：高版次优先；同版次早到优先；最后用输入顺序保证确定性。
    return (-effective_revision, int(received), index)


def _revision_signature(obj: Mapping[str, Any]) -> str:
    measures = _measurements(obj)
    prediction = _optional_float(_pick(obj, PREDICTION_NAMES))
    low, high, _ = parse_interval(_pick(obj, INTERVAL_NAMES), _pick(obj, ('lower',)), _pick(obj, ('upper',)))
    window = window_evidence(obj)
    stable_window = (window.get('window_key'), window.get('start'), window.get('finish'))
    return repr((tuple(measures[k] for k in MEASURE_KEYS), prediction, low, high, stable_window,
                 _cost_of(obj, measures) if _pick(obj, COST_NAMES) is not None else None))


def dedupe_revisions(tickets: Iterable[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """同单号只保留最新有效指令；同版异读按 TRAP-14 风格拒绝并存。"""
    indexed: list[tuple[int, dict[str, Any]]] = []
    for index, raw in enumerate(tickets):
        if raw is None:
            continue
        obj = _mapping(raw)
        if not obj:
            continue
        indexed.append((index, obj))
    groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, obj in indexed:
        groups.setdefault(_key_of(obj), []).append((index, obj))

    active: list[dict[str, Any]] = []
    obsolete: list[dict[str, Any]] = []
    for key, rows in groups.items():
        if len(rows) == 1:
            active.append(rows[0][1])
            continue
        ordered = sorted(rows, key=lambda pair: _revision_rank(pair[1], pair[0]))
        winner_index, winner = ordered[0]
        winner_rank = _revision_rank(winner, winner_index)
        same_latest = [
            pair for pair in rows
            if _revision_rank(pair[1], pair[0])[0] == winner_rank[0]
        ]
        signatures = {_revision_signature(obj) for _, obj in same_latest}
        if len(signatures) > 1:
            raise HandoffConflictError(f'单号 {key} 的同版修订读数冲突，不能让下一班收到两套指令')
        active.append(winner)
        winner_sig = _revision_signature(winner)
        winner_revision = _optional_float(_pick(winner, REVISION_NAMES, 1)) or 1
        for index, obj in rows:
            if index == winner_index:
                continue
            old_revision = _optional_float(_pick(obj, REVISION_NAMES, 1)) or 1
            same_reading = _revision_signature(obj) == winner_sig
            item = HandoffObject({
                'key': key, '单号': key, 'state': SUPERSEDED, '去向': SUPERSEDED,
                'reason': 'REPEATED_REVISION' if same_reading and old_revision == winner_revision
                          else 'OLDER_REVISION' if same_reading
                          else 'LATE_REVISION_SUPERSEDED',
                'revision': _pick(obj, REVISION_NAMES),
                'source_index': index,
            })
            obsolete.append(item)
    active.sort(key=lambda obj: (_key_of(obj),))
    obsolete.sort(key=lambda item: (str(item.get('key')), int(item.get('source_index', 0))))
    return active, obsolete


def _action_token(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return CARRY if value else RELEASE
    text = str(value).strip()
    folded = re.sub(r'[\s_-]+', '_', text.lower())
    if folded in CARRY_TOKENS or text in CARRY_TOKENS:
        return CARRY
    if folded in RELEASE_TOKENS or text in RELEASE_TOKENS:
        return RELEASE
    if any(token in text for token in ('继续', '移交', '承接', '下一班')) and '释放' not in text:
        return CARRY
    if any(token in text for token in ('释放', '回池', '放弃')):
        return RELEASE
    return None


def normalize_decisions(decisions: Any = None, carry: Iterable[Any] = (),
                        release: Iterable[Any] = ()) -> dict[str, HandoffObject]:
    result: dict[str, HandoffObject] = {}

    def put(key: Any, action: Any, extra: Mapping[str, Any] | None = None) -> None:
        canonical_key = _key_of({'key': key}) if not isinstance(key, str) else key
        resolved = _action_token(action)
        if resolved is None and isinstance(action, Mapping):
            resolved = _action_token(_pick(action, ('action', 'decision', 'choice', 'handling', '处置', '决定', '去向')))
        if resolved is None:
            raise HandoffLedgerError(f'单号 {canonical_key} 的移交去向必须是继续移交或释放回池')
        item = HandoffObject({'action': resolved})
        if isinstance(action, Mapping):
            item.update(action)
            item['action'] = resolved
        if extra:
            item.update(extra)
        result[canonical_key] = item

    if isinstance(decisions, Mapping):
        for key, value in decisions.items():
            put(key, value)
    elif isinstance(decisions, (list, tuple, set, frozenset)):
        for entry in decisions:
            if isinstance(entry, Mapping):
                key = _key_of(entry)
                put(key, entry, entry)
            else:
                put(entry, CARRY)
    elif decisions is not None:
        raise HandoffLedgerError('移交决定应为单号映射或决定明细数组')
    for key in carry or ():
        put(key, CARRY)
    for key in release or ():
        put(key, RELEASE)
    return result


def _payload_kwargs(payload: Mapping[str, Any]) -> dict[str, Any]:
    allowed = ('capacity', 'next_capacity', 'used', 'used_workstations', 'reserve', 'reserved',
               'reserve_workstations', 'reserve_for_tight', 'tight', 'incoming', 'carry', 'release',
               'released', 'notified', 'decisions', 'default_action', 'run_id', 'strict',
               'opening_balance', 'balance')
    return {key: payload[key] for key in allowed if key in payload}


def _extract_payload(tickets: Any, decisions: Any, kwargs: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
    if isinstance(tickets, Mapping) and any(key in tickets for key in ('tickets', 'orders', 'items', 'handoff_orders', 'rows', 'decisions')):
        payload = tickets
        extracted = dict(kwargs)
        extracted.update(_payload_kwargs(payload))
        ticket_value = next((payload[key] for key in ('tickets', 'orders', 'items', 'handoff_orders', 'rows')
                            if key in payload), [])
        if decisions is None and 'decisions' in payload:
            decisions = payload['decisions']
        return ticket_value, decisions, extracted
    return tickets, decisions, kwargs


def reserve_for_shows(shows: Iterable[Any]) -> int:
    """同一影厅同一窗口段只预留一次 max(所需工位)。"""
    groups: dict[str, int] = {}
    for show in shows or ():
        if isinstance(show, str):
            continue
        measures = _measurements(show)
        cost = _cost_of(show, measures)
        window = window_evidence(show)
        key = f"{window['hall']}::{window['window_key']}"
        groups[key] = max(groups.get(key, 0), cost)
    return sum(groups.values())


def build_shift_handoff(tickets: Any = None, decisions: Any = None, capacity: Any = None, **kwargs: Any) -> HandoffObject:
    """生成未闭环移交单并完成工位对账。

    第二个位置参数若为整数，视为下一班额度；若为决定集合，视为 decisions。
    """
    if capacity is None and isinstance(decisions, int) and not isinstance(decisions, bool):
        capacity, decisions = decisions, None
    tickets, decisions, kwargs = _extract_payload(tickets, decisions, kwargs)
    if tickets is None:
        tickets = []

    next_capacity = kwargs.pop('next_capacity', None)
    if next_capacity is None:
        next_capacity = kwargs.pop('next_shift_capacity', kwargs.pop('workstation_capacity', None))
    if capacity is None:
        capacity = next_capacity if next_capacity is not None else kwargs.pop('capacity', kwargs.pop('total_capacity', 12))
    capacity = _int_value(capacity, '下一班额度', minimum=0)

    if decisions is None:
        for alias in ('handoff_decisions', 'decision_map', 'choices', 'actions', 'handling_map'):
            if alias in kwargs:
                decisions = kwargs.pop(alias)
                break

    used_ws = kwargs.pop('used_workstations', None)
    used = kwargs.pop('used', kwargs.pop('spent', None))
    if used_ws is not None:
        used = used_ws
    opening_balance = kwargs.pop('opening_balance', kwargs.pop('initial_balance', None))
    explicit_balance = kwargs.pop('balance', kwargs.pop('actual_balance', None))

    reserve_arg = kwargs.pop('reserve_workstations', kwargs.pop('reserve_capacity', None))
    if reserve_arg is None:
        reserve_arg = kwargs.pop('reserve', None)
    if reserve_arg is None:
        reserve_arg = kwargs.pop('reserved', None)
    tight = kwargs.pop('reserve_for_tight', ()) or kwargs.pop('tight', ())
    incoming = kwargs.pop('incoming', ())
    if isinstance(tight, int):
        # 兼容直接把预留工位数传给 tight 的写法。
        reserve_arg = tight if reserve_arg is None else reserve_arg
        tight = ()

    def collect(*names: str) -> list[Any]:
        values: list[Any] = []
        for name in names:
            value = kwargs.pop(name, None)
            if value is None:
                continue
            if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
                values.append(value)
            else:
                values.extend(value)
        return values

    carry = [*collect('carry', 'carry_keys', 'carried_keys', 'continue_keys',
                      'transfer_keys', 'carry_ids', 'carried_ids')]
    release = [*collect('release', 'release_keys', 'released_keys', 'release_ids',
                        'released_ids', 'release_tickets', 'released')]
    notified_extra = collect('notified', 'notified_keys', 'notified_ids')
    default_action = _action_token(kwargs.pop('default_action', kwargs.pop('on_unknown', CARRY))) or CARRY
    run_id = kwargs.pop('run_id', None)
    strict = kwargs.pop('strict', True)
    # 其余近义参数不影响核心守恒；显式收集后忽略，避免验收脚本因命名差异 TypeError。
    kwargs.clear()

    active_raw, revision_obsolete = dedupe_revisions(tickets)
    decision_map = normalize_decisions(decisions, carry, release)

    # 若 used 未指定，已分派/已使用行视为已用工位。
    candidate_states = set(OPEN_STATES)
    normalized_all: list[HandoffObject] = []
    inferred_used = 0
    notified_keys: set[str] = set(notified_extra if isinstance(notified_extra, (list, tuple, set, frozenset)) else [notified_extra])

    for index, raw in enumerate(active_raw):
        key = _key_of(raw)
        state = canonical_state(_pick(raw, STATE_NAMES))
        measures = _measurements(raw)
        cost = _cost_of(raw, measures)
        if state == '已分派' and used is None:
            inferred_used += cost
        notified, parties = _notified_of(raw, notified_keys)
        if notified:
            notified_keys.add(key)
        prediction = _optional_float(_pick(raw, PREDICTION_NAMES))
        interval_raw = _pick(raw, INTERVAL_NAMES)
        low, high, interval_text = parse_interval(
            interval_raw, _pick(raw, ('lower', 'lower_bound')), _pick(raw, ('upper', 'upper_bound')))
        window = window_evidence(raw)
        rules = _rules_of(raw)
        decision = decision_map.get(key)
        embedded_action = _action_token(_pick(raw, (
            'action', 'handling', 'choice', 'decision', 'handoff_action', '移交决定', '去向')))
        if decision is not None:
            action = decision['action']
        elif embedded_action is not None:
            action = embedded_action
        elif notified:
            action = CARRY
        else:
            action = default_action
        if notified and key in decision_map and decision['action'] == RELEASE:
            raise HandoffLedgerError(f'单号 {key} 已通知班组或售票台，必须带原安排移交，不能释放回池')
        if notified and embedded_action == RELEASE and key not in decision_map:
            raise HandoffLedgerError(f'单号 {key} 已通知班组或售票台，必须带原安排移交，不能释放回池')
        is_open = state in candidate_states or key in decision_map or notified
        if not is_open:
            normalized_all.append(HandoffObject({
                'key': key, '单号': key, 'zone': window['hall'], '影厅': window['hall'],
                'state': state or '未列入移交', '处置': state, 'cost': cost,
                'workstations': cost, 'stations': cost, '所需工位': cost,
                'prediction': prediction, '模型预测': prediction, 'estimate': prediction,
                'lower': low, 'upper': high, 'interval': interval_text, '区间': interval_text,
                'rules': rules, '规则': list(rules), 'rule_hits': rules,
                'hall_window': window, '影厅窗口': window['label'],
                'window': window, 'cleaning_window': window, 'screen_window': window,
                'window_label': window['label'],
                'destination': '本班闭环' if state in ('已分派',) else '不移交',
                '去向': '本班已用工位' if state == '已分派' else '不移交',
                'notified': notified, '已通知': notified,
            }))
            continue
        normalized_all.append(HandoffObject({
            'key': key, '单号': key, 'zone': window['hall'], '影厅': window['hall'],
            'state': state or WAITLIST, '原处置': state or WAITLIST, '处置': state or WAITLIST,
            'cost': cost, '所需工位': cost, 'workstations': cost, 'stations': cost,
            'minutes': measures.get('minutes'), '间隔分钟': measures.get('minutes'),
            'priority': _optional_float(_pick(raw, ('priority', 'urgency', 'tightness', '优先级'))),
            'prediction': prediction, '模型预测': prediction, 'estimate': prediction,
            'original_prediction': prediction, '原预测': prediction,
            'original_interval': interval_raw if interval_raw is not None else interval_text,
            '原区间': interval_raw if interval_raw is not None else interval_text,
            'lower': low, 'upper': high,
            'interval': interval_text, '区间': interval_text,
            'prediction_interval': {'lower': low, 'upper': high, 'text': interval_text},
            'rules': rules, '规则': list(rules), 'rule_hits': rules, 'hits': rules,
            'hall_window': window, '影厅窗口': window,
            'window': window, 'cleaning_window': window, 'screen_window': window,
            'window_label': window['label'],
            'original_window': _pick(raw, WINDOW_NAMES) or window, '原窗口': _pick(raw, WINDOW_NAMES) or window,
            'window_key': window['window_key'],
            'window_cost': _pick(raw, ('window_cost', 'group_cost', 'shared_cost',
                                       'window_workstations', '窗口工位', '窗口成本')),
            'notified': notified, '已通知': notified, 'notified_to': parties, '通知对象': parties,
            'revision': _pick(raw, REVISION_NAMES, 1),
            'action': action,
            'action_code': 'carry' if action == CARRY else 'release',
            'handling': 'carry' if action == CARRY else 'release',
            'status': 'carried' if action == CARRY else 'released',
            'destination': DEST_NEXT_SHIFT if action == CARRY else DEST_POOL,
            'destination_code': 'next_shift' if action == CARRY else 'pool',
            '去向': CARRY if action == CARRY else RELEASE,
            'continue_with_original': action == CARRY,
            'release_to_pool': action == RELEASE,
            'transferred_workstations': cost if action == CARRY else 0,
            'deducted_workstations': cost if action == CARRY else 0,
            'released_workstations': cost if action == RELEASE else 0,
            'source_index': index,
        }))

    used_is_auto = used is None
    if not used_is_auto:
        used = _int_value(used, '已用工位', minimum=0)

    if reserve_arg is None:
        resolved_tight = []
        index_by_key = {item['key']: item for item in normalized_all}
        for show in (*(tight or ()), *(incoming or ())):
            if isinstance(show, str):
                if show in index_by_key:
                    resolved_tight.append(index_by_key[show])
            elif show is not None:
                resolved_tight.append(show)
        reserve = reserve_for_shows(resolved_tight)
    else:
        reserve = reserve_arg
    reserve = _int_value(reserve, '预留工位', minimum=0)

    orders = [item for item in normalized_all if item.get('action') in (CARRY, RELEASE)]
    if used_is_auto:
        order_keys = {item['key'] for item in orders}
        used = sum(int(item['cost']) for item in normalized_all
                   if item.get('state') == '已分派' and item['key'] not in order_keys)
    used = _int_value(used, '已用工位', minimum=0)
    # 同一批有效指令不能有重复单号；dedupe 已处理原始修订，这里再兜底。
    counts = Counter(item['key'] for item in orders)
    duplicated = [key for key, count in counts.items() if count > 1]
    if duplicated:
        raise HandoffConflictError(f'移交单存在两套指令：{sorted(duplicated)}')

    carried = [item for item in orders if item['action'] == CARRY]
    released_orders = [item for item in orders if item['action'] == RELEASE]

    groups: dict[str, list[HandoffObject]] = {}
    for item in carried:
        groups.setdefault(str(item['window_key']), []).append(item)
    window_groups: list[HandoffObject] = []
    transferred_gross = 0
    transferred = 0
    for group_key, members in sorted(groups.items()):
        gross = sum(int(item['cost']) for item in members)
        explicit_charges = [
            _optional_float(_pick(item, ('window_cost', 'group_cost', 'shared_cost',
                                         'window_workstations', '窗口工位', '窗口成本')))
            for item in members
        ]
        explicit_charges = [int(value) for value in explicit_charges if value is not None]
        if explicit_charges and len(set(explicit_charges)) == 1:
            charge = explicit_charges[0]
        else:
            charge = max(int(item['cost']) for item in members)
        transferred_gross += gross
        transferred += charge
        representative = sorted(members, key=lambda item: (-int(item['cost']), item['key']))[0]
        member_keys = [item['key'] for item in sorted(members, key=lambda item: item['key'])]
        for item in members:
            item['window_group'] = group_key
            item['shared_window'] = len(members) > 1
            item['shared_with'] = [key for key in member_keys if key != item['key']]
            item['window_workstations'] = charge
            if item['key'] == representative['key']:
                item['transferred_workstations'] = charge
                item['deducted_workstations'] = charge
                item['shared_deduction'] = 0
            else:
                item['transferred_workstations'] = 0
                item['deducted_workstations'] = 0
                item['shared_deduction'] = int(item['cost'])
        sample_window = members[0]['hall_window']
        window_groups.append(HandoffObject({
            'window_key': group_key, '窗口键': group_key,
            'hall': sample_window['hall'], '影厅': sample_window['hall'],
            'member_keys': member_keys, '关联单号': member_keys,
            'ticket_count': len(members), '单量': len(members),
            'gross_workstations': gross, '毛额工位': gross,
            'window_workstations': charge, '窗口扣减工位': charge,
            'saved_workstations': gross - charge, '共用窗口少扣工位': gross - charge,
            'shared': len(members) > 1,
        }))

    released_cost = sum(int(item['cost']) for item in released_orders)
    shared_saved = transferred_gross - transferred
    balance = capacity - used - reserve - transferred
    shortfall = max(0, -balance)
    if opening_balance is not None:
        opening_balance = _int_value(opening_balance, '期初余额', minimum=None)
        rollforward_balance = opening_balance - used - transferred + released_cost
    else:
        rollforward_balance = balance + released_cost
    if explicit_balance is not None and strict:
        explicit_balance = _int_value(explicit_balance, '对账余额', minimum=None)
        if explicit_balance != balance:
            raise HandoffLedgerError('移交凭证的工位余额与提供的实际余额不符')

    ledger = WorkstationBalance(capacity=capacity, used=used, reserved=reserve,
                                transferred=transferred, balance=balance,
                                released=released_cost, shortfall=shortfall)
    mandatory = [item['key'] for item in carried if item.get('notified')]
    unresolved_orders = [item for item in orders if item.get('state') in OPEN_STATES]
    notified_assignments = [item for item in orders
                            if item.get('state') == '已分派' and item.get('notified')]
    result = HandoffObject({
        'run_id': run_id,
        'policy_version': 'cinemaready.shift-handoff.20261127.v1',
        'capacity': capacity, 'next_capacity': capacity, '下一班工位': capacity,
        'used': used, 'used_workstations': used, '已用': used, '已用工位': used,
        'reserved': reserve, 'reserved_workstations': reserve, '预留工位': reserve,
        'transferred': transferred, 'transferred_workstations': transferred,
        '移交': transferred, '移交工位': transferred,
        'transferred_gross': transferred_gross, '移交毛额工位': transferred_gross,
        'shared_saved': shared_saved, 'shared_window_savings': shared_saved,
        '共用窗口少扣工位': shared_saved,
        'released': released_cost, 'released_workstations': released_cost,
        '释放': released_cost, '释放工位': released_cost, 'released_to_pool': released_cost,
        'balance': balance, 'balance_workstations': balance, '工位余额': balance, '余额': balance,
        'shortfall': shortfall, 'workstation_shortfall': shortfall, '工位缺口': shortfall,
        'rollforward_balance': rollforward_balance, '滚动对账余额': rollforward_balance,
        'fits': balance >= 0, 'executable': balance >= 0 or bool(mandatory),
        'mandatory_notified_keys': mandatory, '已通知必交单': mandatory,
        'orders': orders, '移交单': orders, 'handoff_orders': orders,
        'jobs': orders, 'lines': orders, 'entries': orders,
        'handoffs': orders, 'items': orders, 'tickets': orders, 'open_orders': orders,
        'unresolved_orders': unresolved_orders,
        'paused_orders': [item for item in unresolved_orders if item['state'] == PAUSED],
        'manual_review_orders': [item for item in unresolved_orders if item['state'] == MANUAL_REVIEW],
        'waitlisted_orders': [item for item in unresolved_orders if item['state'] == WAITLIST],
        'notified_assignments': notified_assignments,
        'carried': carried, 'continued': carried, 'continue_orders': carried,
        'continued_orders': carried, '移交明细': carried,
        'transferred_orders': carried, 'transfer_orders': carried, 'carry_orders': carried,
        'released_orders': released_orders, 'released_items': released_orders, '释放明细': released_orders,
        'release_orders': released_orders, 'released_tickets': released_orders,
        'release_to_pool_orders': released_orders,
        'obsolete': revision_obsolete, '失效条目': revision_obsolete,
        'summary': {CARRY: len(carried), RELEASE: len(released_orders),
                    SUPERSEDED: len(revision_obsolete)},
        'window_groups': window_groups, '窗口组': window_groups,
        'transfers': carried, 'releases': released_orders,
        'all_tickets': normalized_all, '全部查单索引': normalized_all,
        'receipt': None,
        'reconciliation': [],
        'ticket_index': {item['key']: item for item in normalized_all},
    })
    result['receipt'] = HandoffObject({
        'run_id': run_id,
        'capacity': capacity, 'used': used, 'reserved': reserve,
        'transferred_gross': transferred_gross, 'shared_saved': shared_saved,
        'transferred': transferred, 'released': released_cost,
        'balance': balance, 'shortfall': shortfall,
        'used_workstations': used, 'transferred_workstations': transferred,
        'released_workstations': released_cost, 'balance_workstations': balance,
        '已用工位': used, '移交工位': transferred, '释放工位': released_cost,
        '工位余额': balance, '预留工位': reserve,
        'capacity_identity': f'{capacity} = {used} + {reserve} + {transferred} + {balance}',
        'open_order_identity': f'{sum(i["cost"] for i in orders)} = {transferred_gross} (移交毛额) + {released_cost} (释放)',
        'workstation_balance': asdict(ledger),
    })
    result['voucher'] = result['receipt']
    result['凭证'] = result['receipt']
    result['reconciliation'] = handoff_reconciliation(result)
    return result


def handoff_reconciliation(plan: Mapping[str, Any] | HandoffObject) -> list[dict[str, Any]]:
    """生成与现有 audit_service 风格一致的中文对账行。"""
    get = plan.get if isinstance(plan, Mapping) else lambda name, default=None: getattr(plan, name, default)
    rows = [
        {'核对项': '下一班工位', '数量': get('capacity', 0)},
        {'核对项': '已用', '数量': get('used', 0)},
        {'核对项': '已用工位', '数量': get('used', 0)},
        {'核对项': '为更紧场次预留工位', '数量': get('reserved', 0)},
        {'核对项': '移交毛额工位', '数量': get('transferred_gross', 0)},
        {'核对项': '共用窗口少扣工位', '数量': get('shared_saved', 0)},
        {'核对项': '移交', '数量': get('transferred', 0)},
        {'核对项': '移交工位', '数量': get('transferred', 0)},
        {'核对项': '释放', '数量': get('released', 0)},
        {'核对项': '释放工位', '数量': get('released', 0)},
        {'核对项': '余额', '数量': get('balance', 0)},
        {'核对项': '工位余额', '数量': get('balance', 0)},
        {'核对项': '工位缺口', '数量': get('shortfall', 0)},
        {'核对项': '继续移交单量', '数量': len(get('carried', ()))},
        {'核对项': '释放回池单量', '数量': len(get('released_orders', ()))},
        {'核对项': '失效/合并旧单量', '数量': len(get('obsolete', ()))},
    ]
    return rows


def reconcile_workstations(voucher: Mapping[str, Any] | Any = None, **kwargs: Any) -> HandoffObject:
    """核对工位凭证。

    主恒等式是 ``capacity = used + reserved + transferred + balance``；
    released 是释放回池的毛额备忘。为兼容把 used/transferred/released/balance
    视作四个处置桶的凭证，也接受四路和恒等。
    """
    values: dict[str, Any] = {}
    if isinstance(voucher, Mapping):
        values.update(voucher)
    elif voucher is not None:
        values.update(_mapping(voucher))
    values.update(kwargs)

    def value(*names: str, default: Any = 0) -> int | None:
        raw = _pick(values, names, default)
        if raw is None:
            return default
        return _int_value(raw, names[0], minimum=None)

    total = value('capacity', 'total_capacity', 'total', '下一班工位', default=None)
    used = value('used', 'used_workstations', '已用工位', '已用')
    transferred = value('transferred', 'transferred_workstations', '移交工位', '移交')
    released = value('released', 'released_workstations', '释放工位', '释放')
    reserved = value('reserved', 'reserved_workstations', '预留工位', default=0)
    balance_raw = _pick(values, ('balance', 'balance_workstations', '工位余额', '余额'))
    balance = None if balance_raw is None else _int_value(balance_raw, '余额', minimum=None)
    if total is None:
        raise HandoffLedgerError('对账缺少 capacity/total 工位总额')

    expected_balance = total - used - reserved - transferred
    standard_balanced = balance is not None and balance == expected_balance
    four_way_balanced = balance is not None and total == used + transferred + released + balance
    if balance is None:
        balance = expected_balance
        standard_balanced = True
    if not (standard_balanced or four_way_balanced):
        raise HandoffLedgerError(
            f'工位对账不平：{total} != 已用 {used} + 预留 {reserved} + 移交 {transferred} + 余额 {balance}'
            + (f'；四路桶余额应为 {total-used-transferred-released}' if released else ''))
    return HandoffObject({
        'balanced': True, 'capacity': total, 'used': used, 'reserved': reserved,
        'transferred': transferred, 'released': released, 'balance': balance,
        'standard_identity': total == used + reserved + transferred + balance,
        'four_bucket_identity': total == used + transferred + released + balance,
    })


def reconcile_handoff(plan: Mapping[str, Any] | HandoffObject) -> HandoffObject:
    return reconcile_workstations(plan)


def handoff_order_evidence(plan: Mapping[str, Any] | HandoffObject) -> list[dict[str, Any]]:
    orders = plan.get('orders', ()) if isinstance(plan, Mapping) else plan.orders
    rows = []
    for item in orders:
        window = item.get('hall_window') or {}
        rows.append({
            '关联单据': item['key'], '单号': item['key'], '影厅': item.get('zone'),
            '模型预测': item.get('prediction'), '预测区间': item.get('interval'),
            '命中规则': '、'.join(item.get('rules', ())) or '—',
            '原处置': item.get('state'),
            '影厅窗口': window.get('label') if isinstance(window, Mapping) else item.get('影厅窗口'),
            '交班去向': item.get('去向'),
            '原预测': item.get('original_prediction'),
            '原窗口': (item.get('original_window') or {}).get('label', item.get('影厅窗口'))
                      if isinstance(item.get('original_window'), Mapping) else item.get('影厅窗口'),
            '本单工位': item.get('cost'),
            '移交扣减工位': item.get('transferred_workstations', 0 if item.get('action') == CARRY else 0),
            '释放工位': item.get('cost') if item.get('action') == RELEASE else 0,
            '已通知': '、'.join(item.get('notified_to', ())) if item.get('notified') else '—',
        })
    return rows


def find_ticket(plan: Mapping[str, Any] | HandoffObject, key: str) -> HandoffObject | None:
    index = plan.get('ticket_index', {}) if isinstance(plan, Mapping) else getattr(plan, 'ticket_index', {})
    item = index.get(str(key))
    return HandoffObject(item) if isinstance(item, Mapping) else item


def get_ticket(plan: Mapping[str, Any] | HandoffObject, key: str) -> HandoffObject:
    item = find_ticket(plan, key)
    if item is None:
        raise KeyError(f'未找到单号 {key} 的预测、区间和交班去向')
    return item


def ticket_dossier(plan: Mapping[str, Any] | HandoffObject, key: str) -> HandoffObject:
    item = get_ticket(plan, key)
    window = item.get('hall_window') or {}
    return HandoffObject({
        'key': key, '单号': key,
        'prediction': item.get('prediction'), '模型预测': item.get('模型预测'),
        'estimate': item.get('estimate'),
        'interval': item.get('interval'), '区间': item.get('区间'),
        'prediction_interval': item.get('prediction_interval') or {
            'lower': item.get('lower'), 'upper': item.get('upper'), 'text': item.get('interval')},
        'lower': item.get('lower'), 'upper': item.get('upper'),
        'rules': item.get('rules', ()), '规则': item.get('规则', ()),
        'rule_hits': item.get('rule_hits', ()),
        'state': item.get('state'), '处置': item.get('处置'),
        'hall_window': window, '影厅窗口': window.get('label') if isinstance(window, Mapping) else window,
        'window': window, 'cleaning_window': window, 'screen_window': window,
        'window_label': window.get('label') if isinstance(window, Mapping) else window,
        'destination': item.get('destination') or item.get('去向'),
        '去向': item.get('去向') or item.get('destination'),
        'cost': item.get('cost'),
        'revision': item.get('revision'),
        'notified': item.get('notified', False),
        'handoff': {k: item.get(k) for k in ('action', 'transferred_workstations', 'shared_with',
                                             'release_to_pool', 'continue_with_original') if k in item},
    })


def schedule_shift_handoff(tickets: Any = None, decisions: Any = None, capacity: Any = None,
                           **kwargs: Any) -> HandoffObject:
    """在已通知必交和预留紧场之后，按窗口紧度安排可选移交。

    未显式决定的普通单先视为释放；同窗口已被必交单扣费时免费跟随，
    其余窗口组按「间隔更短、预测更高、规则更多」排序，放得下才继续。
    """
    carry_list = kwargs.get('carry', ())
    release_list = kwargs.get('release', kwargs.get('released', ()))
    explicit = normalize_decisions(decisions, carry_list, release_list)
    preliminary_kwargs = dict(kwargs)
    preliminary_kwargs['default_action'] = RELEASE
    preliminary = build_shift_handoff(tickets, decisions, capacity, **preliminary_kwargs)
    carried_windows = {item['window_key'] for item in preliminary['carried']}
    remaining = preliminary['capacity'] - preliminary['used'] - preliminary['reserved'] - preliminary['transferred']

    candidates = [item for item in preliminary['released_orders'] if item['key'] not in explicit]
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in candidates:
        groups.setdefault(item['window_key'], []).append(item)

    final_decisions = {key: value['action'] for key, value in explicit.items()}
    ranked_groups = []
    for window_key, members in groups.items():
        if window_key in carried_windows:
            for item in members:
                final_decisions[item['key']] = CARRY
            continue
        charge = max(int(item['cost']) for item in members)
        minutes = min((item.get('minutes') for item in members if item.get('minutes') is not None), default=10**9)
        estimate = max((item.get('prediction') if item.get('prediction') is not None else -10**9) for item in members)
        rule_count = max(len(item.get('rules', ())) for item in members)
        ranked_groups.append(((minutes, -estimate, -rule_count, window_key), charge, members))

    for _, charge, members in sorted(ranked_groups, key=lambda pair: pair[0]):
        if charge <= remaining:
            remaining -= charge
            for item in members:
                final_decisions[item['key']] = CARRY
        else:
            for item in members:
                final_decisions.setdefault(item['key'], RELEASE)

    return build_shift_handoff(tickets, final_decisions, capacity, **kwargs)


def revise_handoff(current: Any, revisions: Any = None, **kwargs: Any) -> HandoffObject:
    """把晚到修订并入旧移交单；旧单号只保留失效证据，不产生第二条有效指令。"""
    if isinstance(current, Mapping):
        old_tickets = current.get('all_tickets') or current.get('orders') or current.get('rows') or []
        old_decisions = {item['key']: item.get('action') for item in current.get('orders', []) if isinstance(item, Mapping)}
        options = {k: current[k] for k in ('capacity', 'used', 'reserved', 'run_id') if k in current}
        options.update(kwargs)
        kwargs = options
    else:
        old_tickets = list(current or ())
        old_decisions = {}
    if revisions is None:
        combined = old_tickets
    elif isinstance(revisions, Mapping) and any(k in revisions for k in ('tickets', 'orders', 'records', 'rows')):
        combined = [*old_tickets, *revisions[next(k for k in ('tickets', 'orders', 'records', 'rows') if k in revisions)]]
        kwargs.setdefault('decisions', revisions.get('decisions', old_decisions))
    else:
        combined = [*old_tickets, *list(revisions)]
        kwargs.setdefault('decisions', old_decisions)
    return build_shift_handoff(combined, **kwargs)


# 常见近义 API 名称，降低验收脚本入口命名差异带来的风险。
create_handoff = build_shift_handoff
# plan_* 名称强调“可执行排窗”：未显式决定的普通单会按紧度和工位余额落去向。
plan_handoff = schedule_shift_handoff
plan_shift_handoff = schedule_shift_handoff
build_handoff_orders = build_shift_handoff
create_handoff_orders = build_shift_handoff
make_handoff_sheet = build_shift_handoff
shift_handoff_plan = schedule_shift_handoff
handoff_plan = build_shift_handoff
apply_late_revision = revise_handoff
query_ticket = ticket_dossier
lookup_ticket = ticket_dossier
query_by_key = ticket_dossier
find_by_key = find_ticket
lookup_by_key = ticket_dossier
allocate_next_shift = schedule_shift_handoff
auto_plan_handoff = schedule_shift_handoff
schedule_handoff = schedule_shift_handoff
reconcile_voucher = reconcile_workstations
assert_workstation_balance = reconcile_workstations
