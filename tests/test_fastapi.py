"""A real FastAPI app served by Uvicorn, with a stand-in for the API. No key,
no calls outside this machine."""

import asyncio
import dataclasses
import http.client
import importlib.util
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.responses import RedirectResponse
from starlette.requests import HTTPConnection

from ipwho_fastapi import (
    CountryBlocked,
    IPWho,
    IPWhoDep,
    IPWhoMiddleware,
    allow_countries,
    block_countries,
)

from .fake import FakeApi, reply


def rule(dependency):
    return {"dependencies": [Depends(dependency)]}


def show(info: IPWhoDep):
    return dataclasses.asdict(info)


def make_app(api, app_dependencies=(), **options):
    app = FastAPI(dependencies=[Depends(item) for item in app_dependencies])
    options = {"api_key": "test-key", "transport": api, "on_error": lambda error: None, **options}
    app.add_middleware(IPWhoMiddleware, **options)

    app.get("/")(show)
    app.get("/health")(show)

    @app.get("/model")
    async def model(info: IPWhoDep) -> IPWho:
        return info

    app.get("/blocked", **rule(block_countries(["de"])))(show)
    app.get("/legal", **rule(block_countries(["DE"], status_code=451)))(show)
    app.get("/other", **rule(block_countries(["FR"])))(show)
    app.get("/eu", **rule(allow_countries(["DE", "FR"])))(show)
    app.get("/au", **rule(allow_countries(("AU",))))(show)
    app.get("/lenient", dependencies=[Depends(allow_countries(["AU"])), Depends(block_countries(["DE"]))])(show)
    app.get("/strict", **rule(block_countries(["DE"], unknown="block")))(show)

    group = APIRouter(prefix="/group", dependencies=[Depends(block_countries(["DE"]))])
    group.get("/page")(show)
    app.include_router(group)
    return app


@contextmanager
def serve(app, **config):
    """Runs the app under Uvicorn. Its default trusts X-Forwarded-For from 127.0.0.1."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", **config)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("Uvicorn did not start")
        time.sleep(0.005)
    port = server.servers[0].sockets[0].getsockname()[1]

    def get(ip=None, path="/", headers=()):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            own_host = any(name.lower() == "host" for name, _ in headers)
            connection.putrequest("GET", path, skip_host=own_host)
            for value in [ip] if ip else []:
                connection.putheader("X-Forwarded-For", value)
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            return Response(response.status, response.headers, response.read())
        finally:
            connection.close()

    try:
        yield get
    finally:
        server.should_exit = True
        thread.join(5)


class Response:
    def __init__(self, status, headers, content):
        self.status, self.headers, self.content = status, headers, content

    def json(self):
        return json.loads(self.content)


@contextmanager
def site(api=None, server=None, app_dependencies=(), **options):
    api = api or FakeApi()
    with serve(make_app(api, app_dependencies, **options), **(server or {})) as get:
        yield api, get


class LookupTest(unittest.TestCase):
    def test_sets_country_currency_time_zone_and_vpn_tor_flags(self):
        with site() as (api, get):
            info = get("91.0.0.1").json()
            self.assertEqual(get("91.0.0.1", "/model").json(), info)
        expected = {
            "ip": "91.0.0.1", "country_code": "DE", "country": "Germany", "is_eu": True,
            "currency": "EUR", "timezone": "Europe/Berlin", "is_vpn": False, "is_tor": False,
            "error": None,
        }
        self.assertEqual({key: info[key] for key in expected}, expected)
        self.assertEqual(info["data"]["geoLocation"]["postal_Code"], "40211")  # the API's own key names
        self.assertNotIn("current_time", info["data"]["timezone"])

    def test_no_known_country_gives_none_not_in_the_eu(self):
        # The shape returned for 2606:4700:4700::1111 on 29 December 2026.
        data = {"currency": None, "geoLocation": {"countryCode": None, "country": None, "is_in_eu": True}}
        with site(FakeApi(lambda n: reply(200, {"success": True, "data": data}))) as (api, get):
            info = get("2606:4700:4700::1111").json()
        for field in ("country_code", "is_eu", "currency", "timezone", "is_vpn", "error"):
            self.assertIsNone(info[field], field)

    def test_sends_the_key_in_a_header_only(self):
        with site() as (api, get):
            get("91.0.0.1")
        url, headers, timeout = api.calls[0]
        self.assertEqual(url, "https://api.ipwho.org/ip/91.0.0.1?get=geoLocation,timezone,currency,security")
        self.assertEqual(headers["X-API-Key"], "test-key")
        self.assertEqual(headers["User-Agent"], "ipwho-fastapi/0.1.0")
        self.assertEqual(timeout, 1.5)

    def test_key_can_come_from_the_environment(self):
        with mock.patch.dict(os.environ, {"IPWHO_API_KEY": "from-env"}):
            with site(api_key=None) as (api, get):
                get("91.0.0.1")
        self.assertEqual(api.calls[0][1]["X-API-Key"], "from-env")

    def test_one_lookup_for_repeat_and_simultaneous_requests(self):
        def slow(n):
            time.sleep(0.1)
            return reply(200)

        with site(FakeApi(slow)) as (api, get):
            with ThreadPoolExecutor(10) as pool:
                results = list(pool.map(get, ["91.0.0.1"] * 10))
            get("91.0.0.1")
        self.assertEqual(len(api.calls), 1)
        self.assertEqual([result.json()["country_code"] for result in results], ["DE"] * 10)

    def test_a_slow_lookup_does_not_block_the_event_loop(self):
        release = threading.Event()

        def stuck(n):
            release.wait(5)
            return reply(200)

        skip = lambda connection: connection.scope["path"] == "/health"  # noqa: E731
        with site(FakeApi(stuck), skip=skip, timeout=5) as (api, get):
            with ThreadPoolExecutor(1) as pool:
                waiting = pool.submit(get, "91.0.0.1")
                while not api.calls:
                    time.sleep(0.005)
                started = time.monotonic()
                self.assertEqual(get("91.0.0.1", "/health").json()["error"], "skipped")
                self.assertLess(time.monotonic() - started, 1)
                self.assertFalse(waiting.done())
                release.set()
                self.assertEqual(waiting.result().json()["country_code"], "DE")

    def test_a_cancelled_request_leaves_the_shared_lookup_alone(self):
        release = threading.Event()

        def stuck(n):
            release.wait(5)
            return reply(200)

        middleware = IPWhoMiddleware(None, api_key="test-key", transport=FakeApi(stuck), timeout=5)

        async def run():
            first = asyncio.create_task(middleware._lookup("91.0.0.1"))
            second = asyncio.create_task(middleware._lookup("91.0.0.1"))
            await asyncio.sleep(0.05)
            first.cancel()
            release.set()
            return (await second).country_code

        self.assertEqual(asyncio.run(run()), "DE")

    def test_looks_an_address_up_again_when_the_cache_time_is_over(self):
        with site(cache_ttl=0.001) as (api, get):
            get("91.0.0.1")
            time.sleep(0.01)
            get("91.0.0.1")
        self.assertEqual(len(api.calls), 2)

    def test_keeps_at_most_max_entries_addresses(self):
        with site(max_entries=1) as (api, get):
            for ip in ("91.0.0.1", "91.0.0.2", "91.0.0.1"):
                get(ip)
        self.assertEqual(len(api.calls), 3)

    def test_private_local_and_reserved_addresses_are_not_sent(self):
        with site() as (api, get):
            for ip in (None, "10.0.0.1", "192.168.1.5", "::1", "fd00::1", "::ffff:127.0.0.1", "garbage",
                       "192.0.2.1", "198.51.100.7", "203.0.113.9", "2001:db8::1", "64:ff9b::5b00:1"):
                self.assertEqual(get(ip).json()["error"], "no_public_ip", ip)
        self.assertEqual(api.calls, [])

    def test_cleans_ports_and_mapped_forms_and_handles_ipv6(self):
        with site() as (api, get):
            self.assertEqual(get("91.0.0.1:5555").json()["ip"], "91.0.0.1")
            self.assertEqual(get("::ffff:91.0.0.2").json()["ip"], "91.0.0.2")
            self.assertEqual(get("[2a02:8100::1]:443").json()["ip"], "2a02:8100::1")

    def test_ipv6_addresses_in_one_64_share_a_lookup_each_keeping_its_own_ip(self):
        with site() as (api, get):
            self.assertEqual(get("2a02:8100:1:2::1").json()["ip"], "2a02:8100:1:2::1")
            second = get("2a02:8100:0001:0002:ffff:ffff:ffff:ffff").json()
            self.assertEqual(second["ip"], "2a02:8100:0001:0002:ffff:ffff:ffff:ffff")
            self.assertEqual(second["country_code"], "DE")
            self.assertEqual(len(api.calls), 1)
            get("2a02:8100:1:3::1")
            get("2a02:8100::1")
        self.assertEqual(len(api.calls), 3)

    def test_skip_makes_no_lookup(self):
        async def skip(connection):
            return connection.scope["path"] == "/health"

        with site(skip=skip) as (api, get):
            self.assertEqual(get("91.0.0.1", "/health").json()["error"], "skipped")
        self.assertEqual(api.calls, [])

    def test_get_ip_may_be_sync_or_async(self):
        async def from_header(connection):
            return connection.headers.get("cf-connecting-ip")

        for get_ip in (from_header, lambda connection: connection.headers.get("cf-connecting-ip")):
            with site(get_ip=get_ip) as (api, get):
                info = get(headers=[("CF-Connecting-IP", "91.0.0.9")]).json()
                self.assertEqual(info["ip"], "91.0.0.9")


HOSTILE_HOST = [("Host", "x/favicon.ico?")]


class HostHeaderTest(unittest.TestCase):
    """Starlette before 1.0.1 built connection.url from the Host header."""

    def test_a_host_header_cannot_get_a_blocked_visitor_skipped(self):
        for skip in (
            lambda connection: connection.scope["path"] == "/favicon.ico",
            lambda connection: connection.url.path == "/favicon.ico",  # safe from Starlette 1.0.1
        ):
            with site(skip=skip) as (api, get):
                self.assertEqual(get("91.0.0.1", "/blocked", headers=HOSTILE_HOST).status, 403)

    def test_the_example_skips_on_the_real_path(self):
        path = Path(__file__).parent.parent / "example" / "app.py"
        spec = importlib.util.spec_from_file_location("ipwho_example", path)
        example = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(example)
        (skip,) = [m.kwargs["skip"] for m in example.app.user_middleware]

        def connection(path, host):
            return HTTPConnection(
                {"type": "http", "scheme": "http", "path": path, "query_string": b"",
                 "headers": [(b"host", host)], "server": ("test", 80)}
            )

        self.assertTrue(skip(connection("/favicon.ico", b"test")))
        self.assertFalse(skip(connection("/shop", b"x/favicon.ico?")))


class ProxyTest(unittest.TestCase):
    def test_a_visitor_cannot_pick_their_address_past_the_trusted_proxy(self):
        with site() as (api, get):
            self.assertEqual(get("8.8.4.4, 91.0.0.1").json()["ip"], "91.0.0.1")

    def test_all_header_lines_are_counted(self):
        with site() as (api, get):
            info = get("8.8.4.4", headers=[("X-Forwarded-For", "91.0.0.1")]).json()
        self.assertEqual(info["ip"], "91.0.0.1")

    def test_the_header_is_ignored_when_the_sender_is_not_trusted(self):
        with site(server={"forwarded_allow_ips": "10.1.1.1"}) as (api, get):
            self.assertEqual(get("91.0.0.1").json()["error"], "no_public_ip")
        self.assertEqual(api.calls, [])

    def test_trusting_every_sender_lets_the_visitor_choose(self):
        # The README warns about this; if Uvicorn changes it, change the README.
        with site(server={"forwarded_allow_ips": "*"}) as (api, get):
            self.assertEqual(get("8.8.4.4, 91.0.0.1").json()["ip"], "8.8.4.4")

    def test_warns_once_when_a_forwarded_request_has_no_public_address(self):
        seen = []
        with site(on_error=seen.append) as (api, get):
            get()
            self.assertEqual(seen, [])  # local development: nothing forwarded, nothing to say
            get("10.0.0.1")
            get("10.0.0.2")
        self.assertEqual(len(seen), 1)
        self.assertIn("forwarded-allow-ips", str(seen[0]))


class FailureTest(unittest.TestCase):
    def test_failures_never_fail_the_request_and_say_why(self):
        def raise_oserror(n):
            raise ConnectionRefusedError("refused")

        cases = [
            ("not_found", lambda n: reply(404, {"success": False, "message": "Reserved range/Invalid IP address"})),
            ("http_404", lambda n: reply(404, b"<html>not found</html>")),
            ("invalid_api_key", lambda n: reply(401, {"error": "invalid_api_key"})),
            ("missing_entitlement", lambda n: reply(403, {"error": "missing_entitlement"})),
            ("rate_limit_exceeded", lambda n: reply(429, {"error": "rate_limit_exceeded"})),
            ("runtime_unavailable", lambda n: reply(503, {"error": "runtime_unavailable"})),
            ("http_500", lambda n: reply(500, {"success": False, "message": "lookup error"})),
            ("http_302", lambda n: reply(302, b"")),
            ("bad_response", lambda n: reply(200, b"<html>")),
            ("network_error", raise_oserror),
        ]
        for code, answer in cases:
            with self.subTest(code=code), site(FakeApi(answer)) as (api, get):
                response = get("91.0.0.1")
                self.assertEqual(response.status, 200)
                info = response.json()
                self.assertEqual(info["error"], code)
                self.assertIsNone(info["country_code"])
                self.assertIsNone(info["data"])

    def test_a_404_that_is_not_from_the_api_is_reported(self):
        seen = []
        api = FakeApi(lambda n: reply(404, b"<html>not found</html>"))
        with site(api, on_error=lambda error: seen.append(error.code)) as (api, get):
            get("91.0.0.1")
        self.assertEqual(seen, ["http_404"])

    def test_a_slow_api_is_given_up_on_after_timeout(self):
        def slow(n):
            time.sleep(1)
            return reply(200)

        with site(FakeApi(slow), timeout=0.02) as (api, get):
            started = time.monotonic()
            self.assertEqual(get("91.0.0.1").json()["error"], "timeout")
            self.assertLess(time.monotonic() - started, 0.5)

    def test_after_a_refusal_it_stops_calling_for_a_while(self):
        for status, code in ((401, "invalid_api_key"), (403, "missing_entitlement"), (429, "rate_limit_exceeded")):
            with self.subTest(status=status), site(FakeApi(lambda n: reply(status, {"error": code}))) as (api, get):
                get("91.0.0.1")
                self.assertEqual(get("91.0.0.2").json()["error"], code)
                self.assertEqual(len(api.calls), 1)

    def test_after_a_burst_limit_it_calls_again_about_a_second_later(self):
        api = FakeApi(lambda n: reply(429, {"error": "burst_limit_exceeded"}) if n == 1 else reply(200))
        with site(api) as (api, get):
            get("91.0.0.1")
            time.sleep(1.1)
            self.assertEqual(get("91.0.0.1").json()["country_code"], "DE")

    def test_a_known_country_is_kept_when_a_later_lookup_fails_or_is_refused(self):
        for status in (500, 429):
            api = FakeApi(lambda n: reply(200) if n == 1 else reply(status, {"error": "rate_limit_exceeded"}))
            with self.subTest(status=status), site(api, cache_ttl=0.001) as (api, get):
                for _ in range(3):
                    self.assertEqual(get("91.0.0.1", "/blocked").status, 403)
                    time.sleep(0.01)

    def test_errors_and_logs_never_contain_the_key(self):
        def leak(n):
            raise ValueError("bad header: secret-key-123")

        with self.assertLogs("ipwho_fastapi", "WARNING") as logs:
            for api in (FakeApi(leak), FakeApi(lambda n: reply(401, {"error": "bad key secret-key-123"}))):
                with site(api, api_key="secret-key-123", on_error=None) as (api, get):
                    get("91.0.0.1")
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("secret-key-123", "".join(logs.output))

    def test_a_throwing_on_error_does_not_fail_the_request(self):
        def broken(error):
            raise RuntimeError("logger down")

        with site(FakeApi(lambda n: reply(500, {})), on_error=broken) as (api, get):
            self.assertEqual(get("91.0.0.1").status, 200)


class CountryRuleTest(unittest.TestCase):
    def test_block_countries_refuses_a_listed_country_and_lets_others_through(self):
        with site() as (api, get):
            blocked = get("91.0.0.1", "/blocked")
            self.assertEqual(blocked.status, 403)
            self.assertEqual(blocked.headers["Cache-Control"], "private, no-store")
            self.assertEqual(blocked.json(), {"detail": "Sorry, this is not available in your country."})
            self.assertEqual(get("91.0.0.1", "/legal").status, 451)
            self.assertEqual(get("91.0.0.1", "/other").status, 200)
            self.assertEqual(get("91.0.0.1", "/group/page").status, 403)

    def test_a_custom_response_is_an_exception_handler(self):
        app = make_app(FakeApi())

        @app.exception_handler(CountryBlocked)
        async def sorry(request, error):
            return RedirectResponse(f"/sorry?c={error.ipwho.country_code}", 302)

        with serve(app) as get:
            response = get("91.0.0.1", "/blocked")
        self.assertEqual((response.status, response.headers["Location"]), (302, "/sorry?c=DE"))
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_allow_countries_lets_through_only_the_listed_countries(self):
        with site() as (api, get):
            self.assertEqual(get("91.0.0.1", "/eu").status, 200)
            self.assertEqual(get("91.0.0.1", "/au").status, 403)

    def test_an_unknown_country_is_let_through_unless_unknown_is_block(self):
        with site(FakeApi(lambda n: reply(500, {}))) as (api, get):
            self.assertEqual(get("91.0.0.1", "/lenient").status, 200)
            self.assertEqual(get("91.0.0.1", "/strict").status, 403)

    def test_app_wide_rules(self):
        with site(app_dependencies=[block_countries(["DE"])]) as (api, get):
            self.assertEqual(get("91.0.0.1").status, 403)
            self.assertEqual(get().status, 200)  # unknown is let through

    def test_websockets_are_looked_up_and_guarded(self):
        def ask(dependencies):
            app = FastAPI(dependencies=dependencies)
            app.add_middleware(IPWhoMiddleware, api_key="test-key", transport=FakeApi())

            @app.websocket("/ws")
            async def ws(websocket: WebSocket, info: IPWhoDep):
                await websocket.accept()
                await websocket.send_text(info.country_code)
                await websocket.close()

            async def run():
                sent = []

                async def receive():
                    return {"type": "websocket.connect"}

                async def send(message):
                    sent.append(message)

                scope = {
                    "type": "websocket", "path": "/ws", "raw_path": b"/ws", "root_path": "", "scheme": "ws",
                    "query_string": b"", "headers": [], "client": ("91.0.0.1", 1), "server": ("x", 80),
                    "subprotocols": [],
                }
                await app(scope, receive, send)
                return sent

            return asyncio.run(run())

        self.assertEqual(ask([])[1]["text"], "DE")
        refused = ask([Depends(block_countries(["DE"]))])
        self.assertEqual([(m["type"], m.get("code")) for m in refused], [("websocket.close", 1008)])

    def test_uvicorn_refuses_a_websocket_with_403_on_the_handshake(self):
        app = make_app(FakeApi())

        @app.websocket("/ws", dependencies=[Depends(block_countries(["DE"]))])
        async def ws(websocket: WebSocket):
            await websocket.accept()

        upgrade = [
            ("Connection", "Upgrade"), ("Upgrade", "websocket"), ("Sec-WebSocket-Version", "13"),
            ("Sec-WebSocket-Key", "dGhlIHNhbXBsZSBub25jZQ=="),
        ]
        with serve(app) as get:
            self.assertEqual(get("91.0.0.1", "/ws", headers=upgrade).status, 403)

    def test_a_rule_or_dependency_without_the_middleware_is_an_error_not_a_silent_pass(self):
        app = FastAPI()
        app.get("/rule", dependencies=[Depends(block_countries(["DE"]))])(lambda: "in")
        app.get("/dep")(show)
        with serve(app) as get:
            for path in ("/rule", "/dep"):
                self.assertEqual(get("91.0.0.1", path).status, 500, path)


class SetupTest(unittest.TestCase):
    def assert_startup_fails(self, message, **options):
        app = FastAPI()
        app.add_middleware(IPWhoMiddleware, **{"api_key": "test-key", **options})

        async def run():
            sent = []

            async def receive():
                return {"type": "lifespan.startup"}

            async def send(event):
                sent.append(event)

            await app({"type": "lifespan"}, receive, send)
            return sent

        sent = asyncio.run(run())
        self.assertEqual(sent[0]["type"], "lifespan.startup.failed")
        self.assertRegex(sent[0]["message"], message)

    def test_missing_key(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("IPWHO_API_KEY", None)
            self.assert_startup_fails("IPWHO_API_KEY", api_key=None)
        self.assert_startup_fails("IPWHO_API_KEY", api_key="  ")

    def test_uvicorn_does_not_start_without_a_usable_setup(self):
        app = FastAPI()
        app.add_middleware(IPWhoMiddleware, api_key="  ")
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            with serve(app):
                pass

    def test_requests_fail_loudly_when_startup_was_not_run(self):
        app = make_app(FakeApi(), api_key="  ")
        with serve(app, lifespan="off") as get:
            self.assertEqual(get("91.0.0.1").status, 500)

    def test_options_of_the_wrong_type_or_range(self):
        for name, value in (
            ("timeout", "1.5"), ("timeout", 0), ("timeout", 1500), ("timeout", float("nan")),
            ("cache_ttl", "50"), ("cache_ttl", -1), ("max_entries", 0), ("max_entries", 1.5),
            ("get_ip", "x-real-ip"), ("skip", True), ("api_key", 5), ("on_error", 5), ("transport", 5),
        ):
            with self.subTest(name=name, value=value):
                self.assert_startup_fails(name, **{name: value})

    def test_async_on_error_and_transport_are_refused(self):
        async def never(*args):
            return None

        for name in ("on_error", "transport"):
            self.assert_startup_fails("plain function", **{name: never})

    def test_bad_country_rules(self):
        for call, message in (
            (lambda: block_countries("DE"), "list"),
            (lambda: block_countries(["Germany"]), "two-letter"),
            (lambda: block_countries(["UK"]), "GB"),
            (lambda: block_countries(["eu"]), "not a country"),
            (lambda: allow_countries([]), "empty"),
            (lambda: block_countries(["DE"], unknown="deny"), "unknown"),
            (lambda: block_countries(["DE"], status_code=200), "status"),
        ):
            with self.assertRaisesRegex((TypeError, ValueError), message):
                call()
        block_countries("".split(","))  # an empty setting from the environment blocks nothing
