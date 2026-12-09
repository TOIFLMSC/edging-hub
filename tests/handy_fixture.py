from starlette.responses import JSONResponse
from starlette.routing import Route


class MockHandy:
    def __init__(self):
        self.position = None
        self.stops = 0
        self.moves = []

    def move(self, position):
        self.position = position
        self.moves.append(position)

    def stop(self):
        self.position = None
        self.stops += 1

    def expose_state(self, app):
        async def motion(request):
            return JSONResponse({"position": self.position, "stops": self.stops})

        app.router.routes.insert(-1, Route('/fixture/handy', motion))
