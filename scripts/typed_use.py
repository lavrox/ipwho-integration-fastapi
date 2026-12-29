"""Type-checked with mypy --strict against the installed wheel, never run. Each
"type: ignore" must be needed: if the annotations were missing, mypy would
report it as unused and fail."""

from fastapi import Depends, FastAPI
from starlette.requests import HTTPConnection

from ipwho_fastapi import IPWhoDep, IPWhoError, IPWhoMiddleware, allow_countries, block_countries


def skip(connection: HTTPConnection) -> bool:
    path: str = connection.scope["path"]
    return path == "/favicon.ico"


async def get_ip(connection: HTTPConnection) -> str | None:
    return connection.headers.get("cf-connecting-ip")


def on_error(error: IPWhoError) -> None:
    print(error.code, error.status)


app = FastAPI(dependencies=[Depends(block_countries(["AQ"], status_code=451))])
app.add_middleware(IPWhoMiddleware, skip=skip, get_ip=get_ip, on_error=on_error, timeout=2.0)


@app.get("/", dependencies=[Depends(allow_countries(("AU",), unknown="block"))])
async def home(info: IPWhoDep) -> str:
    return info.currency or "USD"


IPWhoMiddleware(app, timeout="1.5")  # type: ignore[arg-type]
block_countries("DE")  # type: ignore[arg-type]
