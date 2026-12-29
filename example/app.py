"""A small FastAPI app. From the repository root:

    pip install . uvicorn
    IPWHO_API_KEY=your-key uvicorn --app-dir example app:app
    curl -H 'X-Forwarded-For: 91.0.0.1' http://127.0.0.1:8000/

Uvicorn trusts X-Forwarded-For from 127.0.0.1 by default, so the header above
stands in for a visitor's address while you test. In production, read "Behind a
proxy" in the README.
"""

import os

from fastapi import Depends, FastAPI
from fastapi.responses import PlainTextResponse

from ipwho_fastapi import IPWhoDep, IPWhoMiddleware, allow_countries, block_countries

app = FastAPI()
# The path comes from the scope: connection.url is built partly from the Host header.
app.add_middleware(IPWhoMiddleware, skip=lambda connection: connection.scope["path"] == "/favicon.ico")


@app.get("/")
async def home(info: IPWhoDep):
    return {
        "country_code": info.country_code,
        "currency": info.currency,
        "timezone": info.timezone,
        "is_vpn": info.is_vpn,
        "is_tor": info.is_tor,
        "error": info.error,
    }


# Refused for the listed countries.
blocked = block_countries(os.environ.get("BLOCKED_COUNTRIES", "AQ").split(","))


@app.get("/shop", dependencies=[Depends(blocked)], response_class=PlainTextResponse)
async def shop(info: IPWhoDep):
    return f"Shop open. Prices in {info.currency or 'USD'}.\n"


# Only for Australia and New Zealand, and refused when the country is unknown.
anz_only = allow_countries(["AU", "NZ"], unknown="block")


@app.get("/anz", dependencies=[Depends(anz_only)], response_class=PlainTextResponse)
async def anz():
    return "Kia ora, and g’day.\n"
