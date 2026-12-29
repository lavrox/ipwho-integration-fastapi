"""Dependencies: the visitor's answer, and country rules."""

from typing import Annotated, Awaitable, Callable

from fastapi import Depends, HTTPException, WebSocketException
from starlette.requests import HTTPConnection

from ._core import REFUSAL_TEXT, Countries, CountryRule, IPWho

_Dependency = Callable[[HTTPConnection], Awaitable[None]]


def _answer(connection: HTTPConnection, who: str) -> IPWho:
    info = getattr(connection.state, "ipwho", None)
    if not isinstance(info, IPWho):
        raise RuntimeError(f"{who}: add app.add_middleware(IPWhoMiddleware)")
    return info


def get_ipwho(connection: HTTPConnection) -> IPWho:
    return _answer(connection, "get_ipwho")


IPWhoDep = Annotated[IPWho, Depends(get_ipwho)]


class CountryBlocked(HTTPException):
    """Raised by a country rule. Add an exception handler for it to send your own
    response. `ipwho` is the visitor's answer."""

    def __init__(self, status_code: int, ipwho: IPWho) -> None:
        super().__init__(status_code, detail=REFUSAL_TEXT, headers={"Cache-Control": "private, no-store"})
        self.ipwho = ipwho


def _dependency(rule: CountryRule) -> _Dependency:
    async def check_country(connection: HTTPConnection) -> None:
        info = _answer(connection, rule.name)
        if rule.refuses(info):
            if connection.scope["type"] == "websocket":
                raise WebSocketException(code=1008, reason=REFUSAL_TEXT)
            connection.state.ipwho_blocked = True
            raise CountryBlocked(rule.status, info)

    return check_country


def block_countries(codes: Countries, *, unknown: str = "allow", status_code: int = 403) -> _Dependency:
    """A dependency that refuses visitors from the listed countries."""
    return _dependency(
        CountryRule("block_countries", codes, allow=False, unknown=unknown, status=status_code)
    )


def allow_countries(codes: Countries, *, unknown: str = "allow", status_code: int = 403) -> _Dependency:
    """A dependency that lets through only visitors from the listed countries."""
    return _dependency(
        CountryRule("allow_countries", codes, allow=True, unknown=unknown, status=status_code)
    )
