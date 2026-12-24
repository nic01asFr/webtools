"""Limite de taille du corps des requetes, avec ou sans Content-Length."""

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class BodySizeLimitMiddleware:
    """Repond 413 au-dela de `max_bytes`, avant toute lecture par l'application.

    L'en-tete Content-Length suffit quand il est present : le serveur coupe un
    corps qui le depasse. Sans lui (Transfer-Encoding: chunked), le corps est lu
    ici jusqu'a la limite, puis rejoue ; se fier au seul en-tete laissait passer
    un envoi en flux de n'importe quelle taille.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            if not declared.isdigit() or int(declared) > self.max_bytes:
                await self._refuse(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        if "transfer-encoding" not in Headers(scope=scope):
            await self.app(scope, receive, send)
            return

        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            if size > self.max_bytes:
                await self._refuse(scope, receive, send)
                return
            if message["type"] != "http.request" or not message.get("more_body", False):
                break

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        megabytes = self.max_bytes / (1024 * 1024)
        response = JSONResponse(
            {"detail": f"Requete trop volumineuse (max {megabytes:.3g} Mo)"}, status_code=413
        )
        await response(scope, receive, send)
