"""Testy MCP serveru (api/mcp_server.py)."""

import json
from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from api.mcp_server import LATEST_PROTOCOL_VERSION, McpRateThrottle
from club.models import Club
from event.models import Event, EventType, Result
from rider.models import Rider


@override_settings(YOUR_DOMAIN="https://czechbmx.cz")
class McpServerTests(TestCase):
    URL = "/mcp"

    def setUp(self):
        cache.clear()
        self.club = Club.objects.create(team_name="BMX Klub Praha", city="Praha", is_active=True)
        today = timezone.localdate()
        self.past_event = Event.objects.create(
            name="1. závod Českého poháru", date=today - timedelta(days=30),
            organizer=self.club, type_for_ranking=EventType.CESKY_POHAR, reg_open=False,
        )
        self.future_event = Event.objects.create(
            name="Volný závod Brno", date=today + timedelta(days=20),
            organizer=self.club, type_for_ranking=EventType.VOLNY_ZAVOD, reg_open=False,
        )
        self.rider = self._rider(10011122233, "Tomáš", "Novák", age=13)
        self.rider2 = self._rider(10011122244, "Petr", "Svoboda", age=13)
        Rider.objects.filter(pk=self.rider.pk).update(is_20=True, points_20=120, ranking_20="1")
        Rider.objects.filter(pk=self.rider2.pk).update(is_20=True, points_20=80, ranking_20="2")
        self.rider.refresh_from_db()
        self.category = self.rider.class_20

        self._result(self.rider, place=1, points=60)
        self._result(self.rider2, place=2, points=55)
        self._result(self.rider, place=3, points=0, is_20=False, category="Cruiser 15 and under")
        self._result(self.rider2, place=1, points=0, is_beginner=True, category="Beginners 1")

    def _rider(self, uci_id, first_name, last_name, age):
        return Rider.objects.create(
            uci_id=uci_id, first_name=first_name, last_name=last_name, gender="Muž",
            date_of_birth=date(date.today().year - age, 1, 1), club=self.club,
            is_active=True, is_approved=True, valid_licence=True,
            email="tajny@example.com",
        )

    def _result(self, rider, place, points, is_20=True, is_beginner=False, category=None):
        return Result.objects.create(
            event=self.past_event, rider=rider, date=self.past_event.date,
            first_name=rider.first_name, last_name=rider.last_name, club=self.club.team_name,
            event_type=EventType.CESKY_POHAR, category=category or self.category,
            place=place, points=points, is_20=is_20, is_beginner=is_beginner,
        )

    def post(self, body, url=None, **headers):
        return self.client.post(url or self.URL, data=json.dumps(body), content_type="application/json", **headers)

    def rpc(self, method, params=None, msg_id=1):
        response = self.post({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        if not result["isError"]:
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result

    # --- protokol --------------------------------------------------------

    def test_initialize_negotiates_protocol_version(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}})["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"]["name"], "czechbmx")

        result = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(result["protocolVersion"], LATEST_PROTOCOL_VERSION)

    def test_notification_returns_202_without_body(self):
        response = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b"")

    def test_get_is_not_allowed(self):
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")

    def test_api_v1_path_works_too(self):
        response = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, url="/api/v1/mcp/")
        self.assertEqual(response.json(), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_batch_request(self):
        response = self.post([
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual([r["id"] for r in response.json()], [1, 2])

    def test_errors(self):
        self.assertEqual(self.rpc("resources/list")["error"]["code"], -32601)
        error = self.rpc("tools/call", {"name": "drop_database", "arguments": {}})["error"]
        self.assertEqual(error["code"], -32602)

        response = self.client.post(self.URL, data="{nope", content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], -32700)

        response = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_MCP_PROTOCOL_VERSION="1999-01-01")
        self.assertEqual(response.status_code, 400)

    def test_origin_validation(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(body, HTTP_ORIGIN="https://evil.example").status_code, 403)
        self.assertEqual(self.post(body, HTTP_ORIGIN="https://czechbmx.cz").status_code, 200)
        with override_settings(MCP_ALLOWED_ORIGINS=["https://claude.ai"]):
            self.assertEqual(self.post(body, HTTP_ORIGIN="https://claude.ai").status_code, 200)

    def test_rate_limit(self):
        with patch.object(McpRateThrottle, "THROTTLE_RATES", {"mcp": "2/minute"}):
            body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            self.assertEqual(self.post(body).status_code, 200)
            self.assertEqual(self.post(body).status_code, 200)
            response = self.post(body)
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response)

    def test_tools_list(self):
        tools = {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {"list_events", "get_event", "get_event_results", "search_riders", "get_rider", "get_ranking"},
        )
        for tool in tools.values():
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertIn(self.category, tools["get_ranking"]["inputSchema"]["properties"]["category"]["enum"])

    # --- nástroje --------------------------------------------------------

    def test_list_events(self):
        data = self.call("list_events", year=self.past_event.date.year)["structuredContent"]
        ids = [e["id"] for e in data["events"]]
        self.assertIn(self.past_event.id, ids)
        past = next(e for e in data["events"] if e["id"] == self.past_event.id)
        self.assertTrue(past["has_results"])
        self.assertEqual(past["city"], "Praha")
        self.assertEqual(past["url"], f"https://czechbmx.cz/event/{self.past_event.id}")
        self.assertNotIn("event_code", past)

        data = self.call("list_events", upcoming=True)["structuredContent"]
        self.assertEqual([e["id"] for e in data["events"]], [self.future_event.id])

        data = self.call("list_events", type=EventType.CESKY_POHAR, date_from="2000-01-01")["structuredContent"]
        self.assertEqual([e["id"] for e in data["events"]], [self.past_event.id])

        self.assertTrue(self.call("list_events", type="Neexistuje")["isError"])
        self.assertTrue(self.call("list_events", date_from="12/31/2026")["isError"])

    def test_get_event(self):
        data = self.call("get_event", event_id=self.past_event.id)["structuredContent"]
        self.assertEqual(data["name"], self.past_event.name)
        self.assertEqual(data["results"]["count"], 4)
        self.assertNotIn("event_code", data)
        self.assertTrue(self.call("get_event", event_id=999999)["isError"])
        self.assertTrue(self.call("get_event")["isError"])

    def test_get_event_results(self):
        data = self.call("get_event_results", event_id=self.past_event.id)["structuredContent"]
        self.assertEqual(data["count"], 3)  # bez beginners
        group = next(c for c in data["categories"] if c["category"] == self.category)
        self.assertEqual(group["wheel"], "20")
        self.assertEqual([r["last_name"] for r in group["results"]], ["Novák", "Svoboda"])
        self.assertEqual(group["results"][0]["uci_id"], self.rider.uci_id)

        data = self.call("get_event_results", event_id=self.past_event.id, wheel="24")["structuredContent"]
        self.assertEqual([c["wheel"] for c in data["categories"]], ["24"])

        data = self.call("get_event_results", event_id=self.past_event.id, include_beginners=True)["structuredContent"]
        self.assertEqual(data["count"], 4)

        self.assertTrue(self.call("get_event_results", event_id=self.past_event.id, wheel="26")["isError"])

    def test_search_riders_is_diacritics_insensitive_and_hides_personal_data(self):
        data = self.call("search_riders", query="novak")["structuredContent"]
        self.assertEqual([r["uci_id"] for r in data["riders"]], [self.rider.uci_id])
        rider = data["riders"][0]
        self.assertEqual(rider["club"], "BMX Klub Praha")
        for private in ("email", "date_of_birth", "phone", "street", "transponder_20", "birth_number"):
            self.assertNotIn(private, rider)
        self.assertNotIn("tajny@example.com", json.dumps(data))

        data = self.call("search_riders", query=str(self.rider2.uci_id))["structuredContent"]
        self.assertEqual([r["uci_id"] for r in data["riders"]], [self.rider2.uci_id])

        data = self.call("search_riders", club="praha")["structuredContent"]
        self.assertEqual(data["total"], 2)

        self.assertTrue(self.call("search_riders")["isError"])

    def test_search_riders_skips_inactive(self):
        Rider.objects.filter(pk=self.rider.pk).update(is_active=False)
        data = self.call("search_riders", query="novak")["structuredContent"]
        self.assertEqual(data["riders"], [])

    def test_get_rider(self):
        data = self.call("get_rider", uci_id=self.rider.uci_id)["structuredContent"]
        self.assertEqual(data["last_name"], "Novák")
        self.assertEqual(len(data["results"]), 2)
        self.assertEqual(data["results"][0]["event_id"], self.past_event.id)
        self.assertNotIn("email", data)

        data = self.call("get_rider", uci_id=self.rider.uci_id, year=2000)["structuredContent"]
        self.assertEqual(data["results"], [])
        self.assertTrue(self.call("get_rider", uci_id=12345)["isError"])

    def test_get_ranking(self):
        data = self.call("get_ranking", category=self.category)["structuredContent"]
        self.assertEqual([r["uci_id"] for r in data["results"]], [self.rider.uci_id, self.rider2.uci_id])
        self.assertEqual(data["results"][0]["points"], 120)

        data = self.call("get_ranking", category=self.category.upper(), limit=1)["structuredContent"]
        self.assertEqual(len(data["results"]), 1)
        self.assertTrue(data["truncated"])

        self.assertTrue(self.call("get_ranking", category="Martians")["isError"])
