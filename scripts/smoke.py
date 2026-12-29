"""Run against an installed package, outside the repository: requests through a
real FastAPI app, with a stand-in for the API."""

import asyncio
import json

from fastapi import Depends, FastAPI

import ipwho_fastapi


def transport(url, headers, timeout):
    data = {"geoLocation": {"countryCode": "DE"}}
    return 200, json.dumps({"success": True, "data": data}).encode()


app = FastAPI()
app.add_middleware(ipwho_fastapi.IPWhoMiddleware, api_key="test-key", transport=transport)


@app.get("/")
def home(info: ipwho_fastapi.IPWhoDep):
    return {"country_code": info.country_code}


app.get("/shop", dependencies=[Depends(ipwho_fastapi.block_countries(["DE"]))])(home)


async def ask(path):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "root_path": "",
        "scheme": "http", "query_string": b"", "headers": [], "client": ("91.0.0.1", 1),
        "server": ("test", 80), "http_version": "1.1",
    }
    await app(scope, receive, send)
    return sent[0]["status"], sent[1]["body"]


assert "site-packages" in ipwho_fastapi.__file__, ipwho_fastapi.__file__
assert asyncio.run(ask("/")) == (200, b'{"country_code":"DE"}')
assert asyncio.run(ask("/shop"))[0] == 403
print(f"ok: ipwho-fastapi {ipwho_fastapi.__version__} installed from the wheel")
