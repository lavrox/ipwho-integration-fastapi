"""ASGI middleware that sets `request.state.ipwho`."""

import asyncio
import inspect
import threading

from starlette.requests import HTTPConnection

from ._core import Client, IPWho, _info, public_ip
from ._version import __version__


def _finish(future):
    if not future.done():  # the request may have been cancelled
        future.set_result(None)


async def _call(function, connection):
    value = function(connection)
    return await value if inspect.isawaitable(value) else value


class IPWhoMiddleware:
    """Looks up the visitor's IP address. It never fails the request: if there is
    no answer, the fields of `request.state.ipwho` are None and `error` says why.

        app.add_middleware(IPWhoMiddleware)
    """

    def __init__(
        self,
        app,
        *,
        api_key=None,
        timeout=1.5,
        cache_ttl=24 * 60 * 60,
        max_entries=10_000,
        get_ip=None,
        skip=None,
        on_error=None,
        transport=None,
    ):
        self.app = app
        self.get_ip = get_ip
        self.skip = skip
        self.client = None
        # Starlette builds middleware when the app starts. An exception here would
        # be read by Uvicorn as "no lifespan support" and it would keep serving,
        # so the mistake is kept and reported as a failed startup instead.
        self._setup_error = None
        try:
            for name, value in (("get_ip", get_ip), ("skip", skip)):
                if value is not None and not callable(value):
                    raise TypeError(f"ipwho: {name} must be a function")
            self.client = Client(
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

    async def __call__(self, scope, receive, send):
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

        async def send_marked(message):
            # A country refusal must not be cached, even when your own exception
            # handler made the response.
            if message["type"] == "http.response.start" and state.get("ipwho_blocked"):
                headers = list(message.get("headers", []))
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"private, no-store"))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_marked)

    async def _resolve(self, connection):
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

    async def _lookup(self, ip):
        """Client.lookup without blocking the event loop: the call runs in its
        own thread, not in the pool your sync endpoints share."""
        client = self.client
        result, flight, owner = client.begin(ip)
        if flight is not None:
            loop = asyncio.get_running_loop()
            done = loop.create_future()
            flight.add_done_callback(lambda: loop.call_soon_threadsafe(_finish, done))
            if owner:
                try:
                    threading.Thread(target=client.run, args=(flight,), name="ipwho-wait", daemon=True).start()
                except RuntimeError:  # no more threads: run() then fails at once
                    client.run(flight)
            try:
                await asyncio.wait_for(done, client.timeout + 1)
            except asyncio.TimeoutError:
                return client.for_request(flight.entry.known or _info(ip, error="timeout"), ip)
            result = flight.result
        return client.for_request(result, ip)
