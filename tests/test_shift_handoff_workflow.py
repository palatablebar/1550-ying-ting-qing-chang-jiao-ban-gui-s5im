import pytest

from cinemaready.entry import app
from cinemaready.pipeline import preview
from cinemaready.shift_handoff import (
    HandoffConflictError, build_shift_handoff, revise_handoff, schedule_shift_handoff,
    ticket_dossier,
)


def ticket(key, **changes):
    base = {
        'key': key, 'zone': '一号厅', 'state': '候补', 'prediction': 12.0,
        'interval': '10–14', 'cost': 2, 'window_key': f'W-{key}',
    }
    base.update(changes)
    return base


def test_each_open_ticket_has_one_destination_and_preserves_original_values():
    plan = build_shift_handoff(
        [ticket('A', state='暂停', prediction=20, interval=[18, 22]),
         ticket('B', state='人工判读'), ticket('C')],
        {'A': '继续', 'B': '释放回池'}, capacity=10,
    )
    assert {item['key']: item['去向'] for item in plan['orders']} == {
        'A': '继续移交', 'B': '释放回池', 'C': '继续移交',
    }
    a = plan['ticket_index']['A']
    assert a['original_prediction'] == 20
    assert a['lower'] == 18 and a['upper'] == 22
    assert a['continue_with_original'] is True
    assert len(plan['carried']) + len(plan['released_orders']) == len(plan['orders'])
    assert plan['capacity'] == plan['used'] + plan['reserved'] + plan['transferred'] + plan['balance']


def test_released_workstation_is_not_transferred_twice():
    plan = build_shift_handoff([ticket('A', cost=3), ticket('B', cost=2)],
                               {'A': 'carry', 'B': 'release'}, capacity=5)
    assert plan['transferred'] == 3
    assert plan['released'] == 2
    assert plan['balance'] == 2
    assert plan['receipt']['open_order_identity'].startswith('5 = 3')


def test_notified_ticket_cannot_be_released_and_is_carried_when_over_capacity():
    rows = [ticket('A', cost=5, notified=True), ticket('B', cost=1)]
    plan = build_shift_handoff(rows, capacity=4)
    assert plan['ticket_index']['A']['去向'] == '继续移交'
    assert plan['transferred'] == 6  # B uses a different window and is also carried by default
    assert plan['shortfall'] == 2
    with pytest.raises(Exception, match='通知'):
        build_shift_handoff(rows, {'A': 'release'}, capacity=10)


def test_shared_hall_window_is_charged_once():
    rows = [ticket('A', cost=3, hall='一号厅', window_key='shared'),
            ticket('B', cost=3, hall='一号厅', window_key='shared'),
            ticket('C', cost=2, hall='二号厅', window_key='other')]
    plan = build_shift_handoff(rows, capacity=8)
    group = next(group for group in plan['window_groups'] if group['window_key'] == 'shared')
    assert group['gross_workstations'] == 6
    assert group['window_workstations'] == 3
    assert group['saved_workstations'] == 3
    assert plan['transferred'] == 5
    assert plan['ticket_index']['B']['transferred_workstations'] == 0


def test_reserve_for_tighter_show_is_reconciled():
    tight = ticket('T', cost=2, window_key='tight')
    plan = build_shift_handoff([ticket('A', cost=2)], capacity=5, tight=[tight])
    assert plan['reserved'] == 2
    assert plan['balance'] == 1
    assert plan['capacity'] == plan['used'] + plan['reserved'] + plan['transferred'] + plan['balance']


def test_scheduler_protects_room_for_tight_windows():
    rows = [ticket('OLD', cost=3, minutes=40, prediction=10),
            ticket('TIGHT', cost=2, minutes=13, prediction=20)]
    plan = schedule_shift_handoff(rows, capacity=3)
    destinations = {item['key']: item['去向'] for item in plan['orders']}
    assert destinations['TIGHT'] == '继续移交'
    assert destinations['OLD'] == '释放回池'


def test_late_revision_replaces_old_instruction_without_duplicate():
    old = ticket('D', revision=1, prediction=10, cost=1)
    new = ticket('D', revision=2, prediction=14, cost=3)
    first = build_shift_handoff([old], {'D': 'carry'}, capacity=5)
    revised = revise_handoff(first, [new], capacity=5)
    assert [item['key'] for item in revised['orders']] == ['D']
    assert revised['orders'][0]['prediction'] == 14
    assert revised['transferred'] == 3
    assert revised['obsolete'][0]['reason'] == 'LATE_REVISION_SUPERSEDED'


def test_same_revision_conflicting_readings_are_rejected():
    with pytest.raises(HandoffConflictError, match='两套指令'):
        build_shift_handoff([
            ticket('D', revision=3, prediction=10),
            ticket('D', revision=3, prediction=11),
        ], capacity=5)


def test_ticket_lookup_returns_prediction_interval_and_destination():
    plan = build_shift_handoff([ticket('Q', rules=('X', 'Y'))], {'Q': 'release'}, capacity=2)
    dossier = ticket_dossier(plan, 'Q')
    assert dossier['prediction'] == 12
    assert dossier['interval'] == '10.00–14.00'
    assert dossier['rules'] == ('X', 'Y')
    assert dossier['去向'] == '释放回池'


def test_preview_exposes_window_and_ticket_lookup():
    report = preview()
    assert all(row.get('hall_window_label') for row in report['rows'])
    dossier = report['ticket_index']['CH-1258']
    assert dossier['prediction'] > 0
    assert dossier['lower'] is not None and dossier['upper'] is not None
    assert dossier['hall_window']['start'] < 0
    assert dossier['去向'] == '继续移交'
    assert report['handoff_reconciliation']


def test_handoff_http_lookup_and_direct_plan():
    client = app.test_client()
    response = client.get('/api/cinemaready/tickets/CH-1258')
    assert response.status_code == 200
    dossier = response.get_json()
    assert dossier['key'] == 'CH-1258'
    assert dossier['prediction'] > 0
    assert dossier['去向'] == '继续移交'

    planned = client.post('/api/cinemaready/handoff', json={
        'capacity': 4,
        'rows': [ticket('HTTP', cost=2, window_key='HTTP-W')],
        'decisions': {'HTTP': 'release'},
    })
    assert planned.status_code == 200
    body = planned.get_json()
    assert body['released'] == 2 and body['balance'] == 4


def test_notified_release_is_rejected_on_handoff_route():
    client = app.test_client()
    response = client.post('/api/cinemaready/handoff', json={
        'capacity': 4,
        'rows': [ticket('NOTIFIED', cost=2, notified=True)],
        'decisions': {'NOTIFIED': 'release'},
    })
    assert response.status_code == 422
    assert response.get_json()['code'] == 'INVALID_HANDOFF'
