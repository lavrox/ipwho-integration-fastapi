# ipwho-fastapi

IP geolocation middleware for [FastAPI](https://fastapi.tiangolo.com), using the [IPWho.org](https://www.ipwho.org) IP geolocation API. Add one line and each request carries the visitor's country, currency, time zone and VPN and Tor flags. Block or allow countries with a dependency.

No dependencies beyond FastAPI and the Starlette it runs on. Tested with FastAPI 0.133.0 and Starlette 1.0.1 on Python 3.10, and FastAPI 0.170 on Python 3.15, under Uvicorn. It needs the asyncio event loop (Uvicorn's), not Trio. Lookups never block the event loop. The package ships type hints.

It requires Starlette 1.0.1 or later: earlier versions build `request.url` from the `Host` header, which a visitor controls.

## Install

```bash
pip install ipwho-fastapi
```

Until the first release, install from GitHub: `pip install git+https://github.com/lavrox/ipwho-integration-fastapi.git`.

## Set up

Get an API key from the [free plan](https://www.ipwho.org/free-plan) (2,000 lookups a day, no card), and keep it on your server:

```bash
export IPWHO_API_KEY=your-key
```

## Use

```python
from fastapi import Depends, FastAPI
from ipwho_fastapi import IPWhoDep, IPWhoMiddleware, allow_countries, block_countries

app = FastAPI()
app.add_middleware(IPWhoMiddleware)  # sets request.state.ipwho


@app.get("/")
async def home(info: IPWhoDep):
    return {"country": info.country_code, "currency": info.currency,
            "timezone": info.timezone, "vpn": info.is_vpn}


@app.get("/shop", dependencies=[Depends(block_countries(["AQ"]))])
async def shop(): ...


@app.get("/members", dependencies=[Depends(allow_countries(["AU", "NZ"]))])
async def members(): ...
```

`IPWhoDep` gives the answer to a path operation. Elsewhere, read `request.state.ipwho`.

## What `request.state.ipwho` holds

For the address `91.0.0.1`:

| Field | Example | |
| --- | --- | --- |
| `ip` | `"91.0.0.1"` | The public address that was looked up. |
| `country_code` | `"DE"` | Two-letter country code. |
| `country` | `"Germany"` | |
| `is_eu` | `True` | Is the country in the EU. |
| `currency` | `"EUR"` | The currency of the country. |
| `timezone` | `"Europe/Berlin"` | IANA time zone name. |
| `is_vpn` | `False` | VPN flag. |
| `is_tor` | `False` | Tor flag. |
| `data` | `{"geoLocation": ..., "timezone": ..., "currency": ..., "security": ...}` | The API's reply, with its own key names (for example `postal_Code`). |
| `error` | `None` | Why there is no answer, if there is none. |

Any field can be `None`. `region` and `city` often are. Location from an IP address is an estimate, and a visitor using a VPN can appear to be in another country. The VPN and Tor flags are basic signals, not a fraud check.

## Block or allow countries

A rule is a dependency, so it goes wherever FastAPI takes one:

```python
FastAPI(dependencies=[Depends(block_countries(["AQ"]))])            # every path operation: 403
APIRouter(dependencies=[Depends(allow_countries(["AU"]))])          # one group
Depends(block_countries(["AQ"], status_code=451))                   # your own status
Depends(allow_countries(["AU"], unknown="block"))                   # only these
```

For your own response, handle `CountryBlocked`:

```python
from fastapi.responses import RedirectResponse
from ipwho_fastapi import CountryBlocked


@app.exception_handler(CountryBlocked)
async def not_available(request, error):
    return RedirectResponse("/not-available", 302)
```

The rules need the middleware; without it they raise rather than let anyone through. A refusal is marked `Cache-Control: private, no-store` (your own response keeps a `Cache-Control` header if it sets one). On a WebSocket route a refusal rejects the handshake: under Uvicorn the client gets HTTP 403.

Dependencies don't run for `/docs`, `/openapi.json` or mounted apps such as `StaticFiles`, so country rules don't guard those. If a CDN or page cache answers without running your app, your rules don't run either, so don't let it cache the pages you guard.

## When there is no answer

**By default, a visitor whose country is unknown is let through**, by both `block_countries` and `allow_countries`. This includes the case where your daily lookups have run out. Pass `unknown="block"` to refuse unknown visitors instead. That also refuses visitors on your own machine or private network, and every new visitor while lookups can't be made.

A country that is already known stays known: if a later lookup for that address fails or is refused, the last answer is used.

A failed lookup never fails the request (an error raised by your own `get_ip` or `skip` does, like any other error in your code). `request.state.ipwho.error` says what happened:

| `error` | Meaning |
| --- | --- |
| `no_public_ip` | The address is private, local or missing. Nothing was sent. |
| `not_found` | The API does not recognise the address. |
| `skipped` | Your `skip` function returned true. |
| `timeout`, `network_error`, `bad_response`, `http_500`, `runtime_unavailable` and similar | The lookup failed. It is tried again after a minute. |
| `invalid_api_key`, `missing_entitlement`, `rate_limit_exceeded`, `burst_limit_exceeded` and other [API refusals](https://www.ipwho.org/docs/gettingstarted/errors) (401, 403, 429) | The API refused. The middleware stops calling for a minute (a second for the burst limit), then tries again. |

Failures are logged as warnings on the `ipwho_fastapi` logger. Pass `on_error` to send them elsewhere. Your key is never in them.

A missing key or a bad option stops the app at startup: Uvicorn reports the reason and exits.

## Behind a proxy

The middleware looks up `request.client.host`, which Uvicorn fills from `X-Forwarded-For` only when the request comes from a proxy it trusts: by default, one on the same machine (`127.0.0.1`). For a proxy or load balancer elsewhere, list the addresses or networks you control:

```bash
uvicorn main:app --forwarded-allow-ips="10.0.0.0/8"   # or the FORWARDED_ALLOW_IPS variable
```

Uvicorn then takes the last address in `X-Forwarded-For` that isn't on that list. Too short a list, and every visitor looks like your proxy: they all get no country, or the proxy's country, and no error says so. `*` trusts every sender and takes the first address, which a visitor can write (unless your proxy replaces the header), so they can get past your rules. With no proxy, leave the setting alone. Other servers have their own settings.

On a host that puts the address in its own header, pass `get_ip`:

```python
app.add_middleware(IPWhoMiddleware, get_ip=lambda conn: conn.headers.get("cf-connecting-ip"))  # only if Cloudflare is in front
```

The guide to [a visitor's real IP address](https://www.ipwho.org/guides/get-visitor-ip-address) covers common hosts.

## Lookups and caching

Each new visitor address uses one lookup (IPv6 addresses in the same /64 share one). The answer is kept in memory for 24 hours, and requests that arrive together share one lookup. At most 100 calls to the API can be in progress in one process: if that many are stuck (a DNS fault, say), further new addresses get `network_error` without a call until one returns. A restart empties the cache, and each process keeps its own. Bots have IP addresses too, so count their traffic when you choose a plan.

## Options

Keyword arguments of `app.add_middleware(IPWhoMiddleware, ...)`.

| Option | Default | |
| --- | --- | --- |
| `api_key` | the `IPWHO_API_KEY` environment variable | Sent in the `X-API-Key` header, never in the URL. |
| `timeout` | `1.5` | Longest a request waits for a lookup, in seconds. |
| `cache_ttl` | `86400` | How long an answer is kept, in seconds. |
| `max_entries` | `10000` | Most addresses kept in memory. |
| `get_ip(connection)` | `connection.client.host` | Where the visitor's address comes from. May be async. |
| `skip(connection)` | none | Return true to make no lookup. Country rules then treat the country as unknown. May be async. To decide by path, see below. |
| `on_error(error)` | logs a warning | Has `error.code` and `error.status`. A plain function; for a failed call to the API it runs outside the event loop. |
| `transport(url, headers, timeout)` | standard library HTTPS | A plain function returning `(status, body)`. For tests or an outbound proxy. It must not follow redirects. |

In `skip` and `get_ip`, read the path from `connection.scope["path"]`, not `connection.url`: the URL is built partly from the `Host` header a visitor sends.

```python
app.add_middleware(IPWhoMiddleware, skip=lambda conn: conn.scope["path"] == "/health")
```

The built-in transport does not read the `HTTPS_PROXY` environment variable.

## Privacy

The middleware sends visitors' IP addresses to IPWho.org. IP addresses can be personal data, so say so in your privacy notice.

## Links

- [IPWho.org](https://www.ipwho.org)
- [Free API key](https://www.ipwho.org/free-plan)
- [API documentation](https://www.ipwho.org/docs)
- [Block or redirect visitors by country](https://www.ipwho.org/guides/block-countries)
- [Source](https://github.com/lavrox/ipwho-integration-fastapi)

Built and run by [Lavrox](https://lavrox.com). MIT licence.
