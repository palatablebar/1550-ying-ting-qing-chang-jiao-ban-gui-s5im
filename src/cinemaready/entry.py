from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
from flask import Blueprint, Flask, current_app, request, render_template
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .shift_handoff import (
    HandoffConflictError, HandoffError, build_shift_handoff, ticket_dossier,
)

routes = Blueprint('cinemaready', __name__)
CACHE = lru_cache(maxsize=10)(preview)


def failure(message, status=422, code='INVALID_BATCH'):
    return {'code':code, 'message':message},status


def seating(quantity, mode):
    if type(quantity) is not int or not 1 <= quantity <= 60:
        raise ValueError('复核额度限 1 至 60 的整数')
    if mode not in ('balanced','focus'):
        raise ValueError('派单模式不可用')
    return quantity,mode


@routes.route('/')
def home():
    return render_template('desk.html',display=DISPLAY,modules=MODULES)


@routes.route('/health')
def health():
    return dict(status='ok',service='cinemaready')


@routes.route('/api/cinemaready/overview')
def overview():
    return CACHE()


@routes.post('/api/cinemaready/run')
def run_case():
    try:
        request_data=request.get_json()
    except (BadRequest,UnsupportedMediaType):
        return failure('应采用 JSON 单据',400,'INVALID_JSON')
    if not isinstance(request_data,dict):
        return failure('请求体应为 JSON 对象')
    fields=set(request_data)
    supported={'capacity','strategy','records','as_of','handoff','decisions','handoff_decisions',
               'next_capacity','next_shift_capacity','handoff_capacity','reserve','reserved',
               'tight','carry','release','released','notified','used','handoff_used','incoming',
               'default_action','opening_balance','actual_balance','choices','actions'}
    if fields-supported:
        return failure('包含不支持的字段')
    try:
        stock,method=seating(request_data.get('capacity',12),request_data.get('strategy','balanced'))
        handoff_args={key:request_data[key] for key in (
            'handoff','decisions','next_capacity','next_shift_capacity','handoff_capacity',
            'reserve','reserved','tight','carry','release','released','notified','used',
            'handoff_used','incoming','default_action','opening_balance','actual_balance')
            if key in request_data}
        if 'decisions' not in handoff_args:
            for alias in ('handoff_decisions', 'choices', 'actions'):
                if alias in request_data:
                    handoff_args['decisions']=request_data[alias]
                    break
        if 'records' in fields:
            return execute(request_data['records'],stock,method,as_of=request_data.get('as_of',96),**handoff_args)
        if 'as_of' in fields:
            raise ValueError('调整截止日时需一并提交单据')
        if handoff_args:
            fixture=open_fixture()
            return execute(fixture['records'],stock,method,as_of=fixture.get('as_of',96),**handoff_args)
        return CACHE(stock,method)
    except (ValueError, ArithmeticError) as invalid:
        return failure(str(invalid))


@routes.route('/api/cinemaready/stages/<stage>')
def phase(stage):
    known=dict((entry[0],i) for i,entry in enumerate(MODULES))
    if stage not in known:
        return failure('此处置阶段尚未登记',404,'UNKNOWN_STAGE')
    try:
        number=request.args.get('capacity','12')
        if not number.isascii() or not number.isdecimal() or len(number)>2:
            raise ValueError('复核额度写法不正确')
        result=CACHE(*seating(int(number),request.args.get('strategy','balanced')))
    except ValueError as invalid:
        return failure(str(invalid))
    return dict(result['sections'][known[stage]],run_id=result['run_id'])


@routes.route('/api/cinemaready/handoff', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/handoffs', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/handoff-sheet', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/handoff_sheet', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/orders', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/shift', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/shift-handoff', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/shift_handoff', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/shift-handoffs', methods=['GET', 'POST'])
@routes.route('/api/cinemaready/handover', methods=['GET', 'POST'])
def handoff_sheet():
    if request.method == 'GET':
        try:
            number = request.args.get('capacity', '12')
            stock, method = seating(int(number), request.args.get('strategy', 'balanced'))
            result = CACHE(stock, method)
        except (ValueError, ArithmeticError) as invalid:
            return failure(str(invalid))
        key = request.args.get('key')
        plan_name = request.args.get('plan', 'continuation')
        plan_key = 'executable_handoff' if plan_name in ('executable', 'scheduled', 'auto') else 'handoff'
        if key:
            try:
                return ticket_dossier(result[plan_key], key)
            except KeyError as missing:
                return failure(str(missing), 404, 'TICKET_NOT_FOUND')
        return result[plan_key]

    payload = request.get_json(silent=True)
    if payload is None:
        return failure('应采用 JSON 移交决定', 400, 'INVALID_JSON')
    try:
        if isinstance(payload, list):
            return build_shift_handoff(payload)
        if not isinstance(payload, dict):
            return failure('请求体应为 JSON 对象或移交单数组')
        if 'records' in payload:
            fields = set(payload)
            stock, method = seating(payload.get('capacity', 12), payload.get('strategy', 'balanced'))
            options = {key: payload[key] for key in (
                'as_of', 'handoff', 'decisions', 'next_capacity', 'reserve', 'reserved',
                'tight', 'carry', 'release', 'released', 'notified', 'used', 'handoff_used',
                'incoming', 'default_action') if key in payload}
            as_of = options.pop('as_of', 96)
            result = execute(payload['records'], stock, method, as_of=as_of, **options)
            if payload.get('key'):
                return ticket_dossier(result['handoff'], payload['key'])
            return result['handoff']
        collection = ('tickets', 'orders', 'items', 'handoff_orders', 'rows')
        if any(key in payload for key in collection):
            return build_shift_handoff(payload)
        if any(key in payload for key in ('decisions', 'handoff_decisions', 'carry', 'release',
                                         'released', 'choices', 'actions')):
            cached = CACHE()
            fresh_rows = [{key: value for key, value in row.items() if key != 'handoff_action'}
                          for row in cached.get('rows', ())]
            decisions = payload.get('decisions', payload.get(
                'handoff_decisions', payload.get('choices', payload.get('actions'))))
            return build_shift_handoff(
                fresh_rows, decisions,
                capacity=payload.get('next_capacity', payload.get('capacity', cached.get('capacity', 12))),
                used=payload.get('used', 0),
                reserve=payload.get('reserve', payload.get('reserved', 0)),
                carry=payload.get('carry', ()),
                release=payload.get('release', payload.get('released', ())),
                notified=payload.get('notified', ()))
        # 允许直接提交 {单号: "继续移交"|"释放回池"} 形式的决定。
        if payload and all(isinstance(value, (str, bool, dict)) for value in payload.values()):
            cached = CACHE()
            fresh_rows = [{key: value for key, value in row.items() if key != 'handoff_action'}
                          for row in cached.get('rows', ())]
            return build_shift_handoff(fresh_rows, payload, used=0,
                                       capacity=cached.get('capacity', 12))
        return build_shift_handoff(payload)
    except HandoffConflictError as conflict:
        return failure(str(conflict), 409, 'HANDOFF_CONFLICT')
    except (ValueError, ArithmeticError, HandoffError) as invalid:
        return failure(str(invalid), 422, 'INVALID_HANDOFF')


@routes.route('/api/cinemaready/handoff/<path:key>')
@routes.route('/api/cinemaready/handoffs/<path:key>')
@routes.route('/api/cinemaready/shift-handoff/<path:key>')
@routes.route('/api/cinemaready/shift_handoff/<path:key>')
@routes.route('/api/cinemaready/handover/<path:key>')
@routes.route('/api/cinemaready/ticket/<path:key>')
@routes.route('/api/cinemaready/orders/<path:key>')
@routes.route('/api/cinemaready/order/<path:key>')
@routes.route('/api/cinemaready/lookup/<path:key>')
def handoff_ticket(key):
    try:
        number = request.args.get('capacity', '12')
        stock, method = seating(int(number), request.args.get('strategy', 'balanced'))
        result = CACHE(stock, method)
        return ticket_dossier(result['handoff'], key)
    except KeyError as missing:
        return failure(str(missing), 404, 'TICKET_NOT_FOUND')
    except (ValueError, ArithmeticError) as invalid:
        return failure(str(invalid))


@routes.route('/api/cinemaready/ticket')
@routes.route('/api/cinemaready/tickets')
def ticket_query():
    key = request.args.get('key', '')
    if not key:
        if request.path.endswith('/tickets'):
            return CACHE().get('ticket_index', {})
        return failure('按单号查询需要提供 key')
    return handoff_ticket(key)


@routes.route('/api/cinemaready/tickets/<path:key>')
def ticket_by_path(key):
    return handoff_ticket(key)


@routes.route('/api/cinemaready/predictions/<path:key>')
def prediction_by_path(key):
    return handoff_ticket(key)


def make_app():
    configured=Flask(__name__,static_folder='web/static',template_folder='web/templates')
    configured.config.update(MAX_CONTENT_LENGTH=1_500_000)
    configured.json.sort_keys=False
    configured.register_blueprint(routes)
    configured.register_error_handler(RequestEntityTooLarge,lambda _:failure('导入批次超过 1.5 MB',413,'PAYLOAD_TOO_LARGE'))
    return configured


app=make_app()


def main():
    parser=ArgumentParser(prog='cinemaready')
    commands=parser.add_subparsers(required=True,dest='operation')
    web=commands.add_parser('serve')
    web.add_argument('--port',type=int,default=8000)
    local=commands.add_parser('evaluate')
    local.add_argument('--capacity',type=int,default=12)
    local.add_argument('--strategy',choices=('balanced','focus'),default='balanced')
    local.add_argument('--input',type=Path)
    local.add_argument('--output',type=Path)
    action=parser.parse_args()
    if action.operation=='serve':
        from waitress import serve
        CACHE()
        serve(app,listen=f'0.0.0.0:{action.port}',threads=4)
    else:
        try:
            limits=seating(action.capacity,action.strategy)
            if action.input is not None:
                batch=open_fixture(action.input)
                result=execute(batch['records'],*limits,as_of=batch.get('as_of',96))
            else:
                result=CACHE(*limits)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n'
            if action.output is not None:
                action.output.write_text(text,encoding='utf-8')
            else:
                print(text,end='')
        except (ValueError,OSError) as failure:
            parser.error(str(failure))


if __name__=='__main__':
    main()
