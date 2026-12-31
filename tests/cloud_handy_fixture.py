import time

from starlette.responses import JSONResponse
from starlette.routing import Route

from edging_hub.handy_cloud import HandyCloudUnavailable, HandyCloudUnconfirmed


class MockCloud:
    def __init__(self):
        self.calls = []
        self.stream = None
        self.playing = False
        self.points = []
        self.tail = 0
        self.offline = False
        self.lose_next_add_reply = False
        self.stall_next_add = False
        self.lose_add_readback = False
        self.offline_after_lost_add = False
        self.lose_next_hsp_state = False
        self.before = None
        self.info = {'fw_version': '4.0.0'}
        self.stroke_window = {'min': 0., 'max': 1.}

    async def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.before:
            await self.before(path)
        if self.offline:
            raise HandyCloudUnavailable('Нет связи с Handy Cloud')
        if path == '/connected':
            return {'connected': True}
        if path == '/info':
            return self.info
        if path == '/slider/state':
            return {'position': .2}
        if path == '/slider/stroke' and method == 'GET':
            return self.stroke_window
        if path == '/servertime':
            return {'server_time': 1_700_000_000_000}
        if path == '/hstp/clocksync?s=true':
            return {'time': 1_700_000_000_000, 'clock_offset': 0, 'rtd': 10}
        if path == '/hsp/state' and self.lose_next_hsp_state:
            self.lose_next_hsp_state = False
            raise HandyCloudUnconfirmed('Нет подтверждения от Handy Cloud')
        if path == '/hsp/setup':
            self.stream = body['stream_id']
        if path == '/hsp/play':
            assert body['loop'] is False and body['pause_on_starving'] is False
            self.playing = True
            self.points = body['add']['points']
            self.tail = body['add']['tail_point_stream_index']
        if path == '/hsp/add':
            assert self.playing and not body['flush']
            assert body['points'][0]['t'] > self.points[-1]['t']
            self.points.extend(body['points'])
            self.tail = body['tail_point_stream_index']
            if self.stall_next_add:
                self.stall_next_add = False
                # Simulate a blocked game loop just before returning a confirmed write.
                time.sleep(.36)
            if self.lose_next_add_reply:
                self.lose_next_add_reply = False
                self.lose_next_hsp_state = self.lose_add_readback
                self.offline = self.offline_after_lost_add
                raise HandyCloudUnconfirmed('Нет подтверждения от Handy Cloud')
        if path == '/hsp/stop':
            self.playing = False
        if path == '/hsp/flush':
            self.points = []
            self.tail = 0
        return {'play_state': 1 if self.playing else 2, 'stream_id': self.stream, 'points': len(self.points),
                'tail_point_stream_index': self.tail}

    def expose_state(self, app):
        async def motion(request):
            return JSONResponse({'playing': self.playing, 'points': self.points,
                                 'paths': [path for _, path, _ in self.calls]})

        async def lose_reply(request):
            self.lose_next_add_reply = True
            self.lose_add_readback = request.query_params.get('confirm') == '0'
            self.offline_after_lost_add = request.query_params.get('offline') == '1'
            return JSONResponse({})

        async def online(_request):
            self.offline = self.lose_next_hsp_state = False
            return JSONResponse({})

        async def stall(_request):
            self.stall_next_add = True
            return JSONResponse({})

        app.router.routes.insert(-1, Route('/fixture/handy-cloud', motion))
        app.router.routes.insert(-1, Route('/fixture/handy-cloud/stall', stall, methods=['POST']))
        app.router.routes.insert(-1, Route('/fixture/handy-cloud/lose-add-reply', lose_reply, methods=['POST']))
        app.router.routes.insert(-1, Route('/fixture/handy-cloud/online', online, methods=['POST']))
