"""ASGI middleware that sets `request.state.ipwho`."""

import asyncio
import inspect
import threading
from typing import Any, Awaitable, Callable, Optional, Union

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ._core import Client, IPWho, IPWhoError, Transport, _info, public_ip
from ._version import __version__

_GetIp = Callable[[HTTPConnection], Union[Optional[str], Awaitable[Optional[str]]]]
_Skip = Callable[[HTTPConnection], Union[bool, Awaitable[bool]]]


def _finish(future: "asyncio.Future[None]") -> None:
    if not future.done():  # the request may have been cancelled
        future.set_result(None)


async def _call(function: Callable[[HTTPConnection], Any], connection: HTTPConnection) -> Any:
    value = function(connection)
    return await value if inspect.isawaitable(value) else value


class IPWhoMiddleware:
    """Looks up the visitor's IP address. It never fails the request: if there is
    no answer, the fields of `request.state.ipwho` are None and `error` says why.

        app.add_middleware(IPWhoMiddleware)
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_key: Optional[str] = None,
        timeout: float = 1.5,
        cache_ttl: float = 24 * 60 * 60,
        max_entries: int = 10_000,
        get_ip: Optional[_GetIp] = None,
        skip: Optional[_Skip] = None,
        on_error: Optional[Callable[[IPWhoError], object]] = None,
        transport: Optional[Transport] = None,
    ) -> None:
        self.app = app
        self.get_ip = get_ip
        self.skip = skip
        # Starlette builds middleware when the app starts. An exception here would
        # be read by Uvicorn as "no lifespan support" and it would keep serving,
        # so the mistake is kept and reported as a failed startup instead.
        self._client: Optional[Client] = None
        self._setup_error: Union[TypeError, ValueError, None] = None
        try:
            for name, value in (("get_ip", get_ip), ("skip", skip)):
                if value is not None and not callable(value):
                    raise TypeError(f"ipwho: {name} must be a function")
            self._client = Client(
                user_agent=f"ipwho-fastapi/{__version__}",
                api_key=api_key,
                timeout=timeout,
                cache_ttl=cache_ttl,
                max_entries=max_entries,
                on_error=on_error,
                transport=transport,
            )
        except (TypeError, ValueError) as error:
            self._setup_error = error

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" and self._setup_error is not None:
            await receive()
            await send({"type": "lifespan.startup.failed", "message": str(self._setup_error)})
            return
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if self._setup_error is not None:
            raise type(self._setup_error)(str(self._setup_error))

        state = scope.setdefault("state", {})
        state["ipwho"] = await self._resolve(HTTPConnection(scope))

        async def send_marked(message: Message) -> None:
            # A country refusal must not be cached, even when your own exception
            # handler made the response.
            if message["type"] == "http.response.start" and state.get("ipwho_blocked"):
                headers = list(message.get("headers", []))
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"private, no-store"))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_marked)

    @property
    def client(self) -> Client:
        assert self._client is not None  # __call__ has raised if the setup failed
        return self._client

    async def _resolve(self, connection: HTTPConnection) -> IPWho:
        if self.skip is not None and await _call(self.skip, connection):
            return IPWho(error="skipped")
        if self.get_ip is not None:
            value = await _call(self.get_ip, connection)
        else:
            # Uvicorn has already applied X-Forwarded-For from the proxies it trusts.
            value = connection.client.host if connection.client else None
        ip = public_ip(value)
        if ip is None:
            return self.client.no_public_ip(
                "x-forwarded-for" in connection.headers, "Check Uvicorn's --forwarded-allow-ips, or get_ip."
            )
        return await self._lookup(ip)

    async def _lookup(self, ip: str) -> IPWho:
        """Client.lookup without blocking the event loop: the call runs in its
        own thread, not in the pool your sync endpoints share."""
        client = self.client
        result, flight, owner = client.begin(ip)
        if flight is not None:
            loop = asyncio.get_running_loop()
            done: "asyncio.Future[None]" = loop.create_future()
            flight.add_done_callback(lambda: loop.call_soon_threadsafe(_finish, done))
            if owner:
                started = True
                try:
                    threading.Thread(target=client.run, args=(flight,), name="ipwho-wait", daemon=True).start()
                except RuntimeError:  # no more threads: run() then fails at once
                    started = False
                if not started:  # out here, so that on_error isn't called inside except
                    client.run(flight)
            try:
                await asyncio.wait_for(done, client.timeout + 1)
            except asyncio.TimeoutError:
                return client.for_request(flight.entry.known or _info(ip, error="timeout"), ip)
            result = flight.result
        assert result is not None
        return client.for_request(result, ip)
