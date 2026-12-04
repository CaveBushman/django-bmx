"""MCP server czechbmx.cz — veřejná data o závodech pro AI asistenty.

Implementuje Model Context Protocol přes transport Streamable HTTP v jeho
bezstavové podobě: každý JSON-RPC požadavek přijde jako ``POST`` a odpověď se
vrací rovnou jako ``application/json`` (bez SSE streamu a bez session). Díky
tomu běží pod stávajícím WSGI/gunicornem bez další závislosti.

Nástroje jsou jen pro čtení a vrací pouze data, která web zveřejňuje i jinde
(kalendář, výsledky, ranking, veřejný profil jezdce). Osobní údaje jezdců
(datum narození, kontakty, transpondéry) ani ``Event.event_code`` se nevydávají.

Detaily a ukázky připojení: ``docs/MCP.md``.
"""

import datetime
import json
import logging

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from rest_framework.throttling import SimpleRateThrottle

from bmx.bikody_transition import bikody_url, is_event_registered_on_bikody
from bmx.search_filters import normalize_query
from event.models import Event, EventType, Result
from event.services.registration_status import can_register
from ranking.ranking import Categories
from rider.models import Rider

logger = logging.getLogger(__name__)

SERVER_NAME = "czechbmx"
SERVER_VERSION = "1.0.0"
# Od nejnovější. Klientovi se vrací jeho verze, pokud ji známe, jinak nejnovější.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

INSTRUCTIONS = (
    "Public data of czechbmx.cz, the Czech BMX racing site: race calendar, race results, "
    "riders and the national ranking. Data are in Czech/English as stored on the site "
    "(category names like 'Boys 13', 'Men Elite', 'Cruiser Men 30-34'; event types like "
    "'Český pohár', 'Česká liga', 'Mistrovství ČR jednotlivců'). Riders are identified by "
    "their 11-digit UCI ID, events by numeric id. Typical flow: list_events -> "
    "get_event / get_event_results; search_riders -> get_rider; get_ranking."
)

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


class ToolError(Exception):
    """Chyba v argumentech nebo nenalezený záznam — vrací se jako isError výsledek."""


class McpRateThrottle(SimpleRateThrottle):
    """Limit dotazů na MCP endpoint podle IP (i pro přihlášené)."""

    scope = "mcp"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


# ---------------------------------------------------------------------------
# Pomocné funkce
# ---------------------------------------------------------------------------

def _absolute(path):
    return f"{settings.YOUR_DOMAIN.rstrip('/')}{path}"


def _file_url(field):
    if not field:
        return None
    try:
        return _absolute(field.url)
    except ValueError:
        return None


def _int_arg(args, name, *, default=None, minimum=None, maximum=None, required=False):
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise ToolError(f"Missing required argument '{name}'.")
        return default
    if isinstance(value, bool):
        raise ToolError(f"Argument '{name}' must be an integer.")
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"Argument '{name}' must be an integer.") from None
    if minimum is not None and value < minimum:
        raise ToolError(f"Argument '{name}' must be >= {minimum}.")
    if maximum is not None and value > maximum:
        value = maximum
    return value


def _str_arg(args, name, *, required=False):
    value = args.get(name)
    if value is None:
        if required:
            raise ToolError(f"Missing required argument '{name}'.")
        return ""
    if not isinstance(value, str):
        raise ToolError(f"Argument '{name}' must be a string.")
    value = value.strip()
    if required and not value:
        raise ToolError(f"Argument '{name}' must not be empty.")
    return value


def _bool_arg(args, name, *, default=False):
    value = args.get(name)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "1", "yes"):
        return True
    if isinstance(value, str) and value.lower() in ("false", "0", "no"):
        return False
    raise ToolError(f"Argument '{name}' must be a boolean.")


def _date_arg(args, name):
    value = _str_arg(args, name)
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"Argument '{name}' must be a date in YYYY-MM-DD format.") from None


def _wheel(result):
    if result.is_beginner:
        return "beginner"
    return "20" if result.is_20 else "24"


def _event_summary(event):
    return {
        "id": event.id,
        "name": event.name,
        "date": event.date,
        "type": event.type_for_ranking,
        "organizer": event.organizer.team_name if event.organizer else None,
        "city": (event.organizer.city or None) if event.organizer else None,
        "canceled": event.canceled,
        "double_race": event.double_race,
        "is_uci_race": event.is_uci_race,
        "url": _absolute(reverse("event:event-detail", args=[event.id])),
    }


def _rider_profile(rider):
    return {
        "uci_id": rider.uci_id,
        "first_name": rider.first_name,
        "last_name": rider.last_name,
        "club": rider.club.team_name if rider.club else None,
        "nationality": rider.nationality,
        "gender": rider.gender,
        "is_elite": rider.is_elite,
        "category_20": rider.class_20 or None,
        "category_24": rider.class_24 or None,
        "plate": rider.plate_display or None,
        "ranking_20": rider.ranking_20 or None,
        "points_20": rider.points_20,
        "ranking_24": rider.ranking_24 or None,
        "points_24": rider.points_24,
        "url": _absolute(reverse("rider:detail", args=[rider.uci_id])),
    }


def _public_riders():
    return Rider.objects.filter(is_active=True).select_related("club")


# ---------------------------------------------------------------------------
# Nástroje
# ---------------------------------------------------------------------------

def tool_list_events(args):
    year = _int_arg(args, "year", minimum=1990, maximum=2100)
    date_from = _date_arg(args, "date_from")
    date_to = _date_arg(args, "date_to")
    event_type = _str_arg(args, "type")
    search = _str_arg(args, "search")
    upcoming = _bool_arg(args, "upcoming")
    limit = _int_arg(args, "limit", default=50, minimum=1, maximum=200)

    if event_type and event_type not in EventType.values:
        raise ToolError(f"Unknown event type. Allowed: {', '.join(EventType.values)}")

    qs = Event.objects.select_related("organizer").annotate(
        has_results=Exists(Result.objects.filter(event_id=OuterRef("pk")))
    )
    today = timezone.localdate()
    if upcoming:
        qs = qs.filter(date__gte=today)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if year:
        qs = qs.filter(date__year=year)
    if not (year or date_from or date_to or upcoming):
        qs = qs.filter(date__year=today.year)
    if event_type:
        qs = qs.filter(type_for_ranking=event_type)
    if search:
        qs = qs.filter(
            Q(name__icontains=search)
            | Q(organizer__team_name__icontains=search)
            | Q(organizer__city__icontains=search)
        )

    total = qs.count()
    events = []
    for event in qs.order_by("date", "id")[:limit]:
        item = _event_summary(event)
        item["registration_open"] = can_register(event)
        item["has_results"] = event.has_results
        events.append(item)
    return {"count": len(events), "total": total, "truncated": total > len(events), "events": events}


def tool_get_event(args):
    event_id = _int_arg(args, "event_id", required=True, minimum=1)
    event = Event.objects.select_related("organizer").filter(pk=event_id).first()
    if not event:
        raise ToolError(f"Event {event_id} not found.")

    data = _event_summary(event)
    data.update({
        "director": event.director or None,
        "system": event.system or None,
        "registration": {
            "open": can_register(event),
            "open_from": event.reg_open_from,
            "open_to": event.reg_open_to,
            "cancel_to": event.reg_cancel_to,
            "handled_by_bikody": is_event_registered_on_bikody(event),
            "bikody_url": bikody_url() if is_event_registered_on_bikody(event) else None,
        },
        "documents": {
            "proposition": _file_url(event.proposition),
            "series": _file_url(event.series),
            "full_results": _file_url(event.full_results),
            "html_results": _file_url(event.html_results),
            "xls_results": _file_url(event.xls_results),
        },
        "youtube_link": event.youtube_link or None,
        "uec_link": event.uec_link or None,
        "uci_event_code": event.uci_event_code or None,
    })
    categories = (
        Result.objects.filter(event=event)
        .values("category", "is_20", "is_beginner")
        .annotate(riders=Count("id"))
        .order_by("category")
    )
    data["results"] = {
        "count": sum(c["riders"] for c in categories),
        "categories": [
            {
                "category": c["category"] or "",
                "wheel": "beginner" if c["is_beginner"] else ("20" if c["is_20"] else "24"),
                "riders": c["riders"],
            }
            for c in categories
        ],
        "url": _absolute(reverse("event:results", args=[event.id])),
    }
    return data


def tool_get_event_results(args):
    event_id = _int_arg(args, "event_id", required=True, minimum=1)
    category = _str_arg(args, "category")
    wheel = _str_arg(args, "wheel") or "all"
    include_beginners = _bool_arg(args, "include_beginners")
    if wheel not in ("20", "24", "all"):
        raise ToolError("Argument 'wheel' must be '20', '24' or 'all'.")

    event = Event.objects.select_related("organizer").filter(pk=event_id).first()
    if not event:
        raise ToolError(f"Event {event_id} not found.")

    qs = Result.objects.filter(event=event)
    if not include_beginners:
        qs = qs.filter(is_beginner=False)
    if wheel == "20":
        qs = qs.filter(is_20=True)
    elif wheel == "24":
        qs = qs.filter(is_20=False, is_beginner=False)
    if category:
        qs = qs.filter(category__iexact=category)

    groups = {}
    for r in qs.order_by("category", "place", "last_name", "id"):
        key = (r.category or "", _wheel(r))
        groups.setdefault(key, []).append({
            "place": r.place,
            "first_name": r.first_name or "",
            "last_name": r.last_name or "",
            "club": r.club or None,
            "country": r.country or None,
            "uci_id": r.rider_id,
            "points": r.points,
        })

    return {
        "event": _event_summary(event),
        "count": sum(len(rows) for rows in groups.values()),
        "categories": [
            {"category": cat, "wheel": wh, "results": rows}
            for (cat, wh), rows in groups.items()
        ],
    }


def tool_search_riders(args):
    query = _str_arg(args, "query")
    club = _str_arg(args, "club")
    category = _str_arg(args, "category")
    limit = _int_arg(args, "limit", default=20, minimum=1, maximum=50)
    if not (query or club or category):
        raise ToolError("Provide at least one of 'query', 'club' or 'category'.")
    if query and len(query) < 2:
        raise ToolError("Argument 'query' must have at least 2 characters.")

    qs = _public_riders()
    for term in normalize_query(query).split():
        cond = Q(search_text_normalized__icontains=term) | Q(plate_text__iexact=term)
        if term.isdigit():
            cond |= Q(uci_id=int(term))
        qs = qs.filter(cond)
    if club:
        qs = qs.filter(club__team_name__icontains=club)
    if category:
        cruiser = category[8:] if category.lower().startswith("cruiser ") else None
        qs = qs.filter(class_24__iexact=cruiser) if cruiser else qs.filter(
            Q(class_20__iexact=category) | Q(class_24__iexact=category)
        )

    total = qs.count()
    riders = [_rider_profile(r) for r in qs.order_by("last_name", "first_name", "uci_id")[:limit]]
    return {"count": len(riders), "total": total, "truncated": total > len(riders), "riders": riders}


def tool_get_rider(args):
    uci_id = _int_arg(args, "uci_id", required=True, minimum=1)
    year = _int_arg(args, "year", minimum=1990, maximum=2100)
    rider = _public_riders().filter(uci_id=uci_id).first()
    if not rider:
        raise ToolError(f"Rider with UCI ID {uci_id} not found.")

    results = Result.objects.filter(rider_id=rider.uci_id).select_related("event")
    if year:
        results = results.filter(date__year=year)
        period = str(year)
    else:
        results = results.filter(date__gte=timezone.localdate() - datetime.timedelta(days=365))
        period = "last 12 months"

    data = _rider_profile(rider)
    data["results_period"] = period
    data["results"] = [
        {
            "event_id": r.event_id,
            "event_name": r.event.name if r.event else (r.organizer or ""),
            "date": r.date,
            "type": r.event.type_for_ranking if r.event else (r.event_type or None),
            "category": r.category or "",
            "wheel": _wheel(r),
            "place": r.place,
            "points": r.points,
        }
        for r in results.order_by("-date", "-id")
    ]
    return data


def tool_get_ranking(args):
    # Import až tady: api.views tahá při importu celé REST API.
    from api.views.ranking import DEFAULT_RANKING_CATEGORY, build_ranking

    category = _str_arg(args, "category") or DEFAULT_RANKING_CATEGORY
    limit = _int_arg(args, "limit", default=50, minimum=1, maximum=500)
    categories = Categories.get_categories()
    if category not in categories:
        match = next((c for c in categories if c.lower() == category.lower()), None)
        if not match:
            raise ToolError(f"Unknown ranking category. Available: {', '.join(categories)}")
        category = match

    category, cruiser, rows = build_ranking(category)
    return {
        "category": category,
        "cruiser": cruiser,
        "total": len(rows),
        "truncated": len(rows) > limit,
        "results": [{k: v for k, v in row.items() if k != "photo_url"} for row in rows[:limit]],
        "url": _absolute(reverse("ranking:ranking")) + "?category=" + category.replace(" ", "+"),
    }


def _tool_definitions():
    """Popisy nástrojů pro tools/list. Výčty se plní z aktuálních dat."""
    try:
        ranking_categories = list(Categories.get_categories())
    except Exception:  # noqa: BLE001 — seznam nástrojů nesmí spadnout kvůli DB
        logger.exception("MCP: nelze načíst kategorie rankingu")
        ranking_categories = []
    category_schema = {"type": "string", "description": "Ranking category; default 'Men Under 23'."}
    if ranking_categories:
        category_schema["enum"] = ranking_categories

    return [
        {
            "name": "list_events",
            "title": "Race calendar",
            "description": (
                "List BMX races from the czechbmx.cz calendar, ordered by date. Without any date filter "
                "returns the current year. Each event has id (use with get_event / get_event_results), "
                "date, type, organizer club and city, whether registration is open and whether results exist."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "year": {"type": "integer", "description": "Season year, e.g. 2026."},
                    "date_from": {"type": "string", "format": "date", "description": "First date (YYYY-MM-DD), inclusive."},
                    "date_to": {"type": "string", "format": "date", "description": "Last date (YYYY-MM-DD), inclusive."},
                    "upcoming": {"type": "boolean", "description": "Only races from today on."},
                    "type": {"type": "string", "enum": list(EventType.values), "description": "Event type (series)."},
                    "search": {"type": "string", "description": "Text in race name, organizer club or city."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                },
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
        {
            "name": "get_event",
            "title": "Race detail",
            "description": (
                "Detail of one race: organizer, director, registration window (and whether registration "
                "moved to bikody.com), links to proposition and result documents, and a summary of results "
                "per category."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"event_id": {"type": "integer", "description": "Event id from list_events."}},
                "required": ["event_id"],
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
        {
            "name": "get_event_results",
            "title": "Race results",
            "description": (
                "Results of one race grouped by category: place, rider name, club, country, UCI ID and "
                "ranking points. Beginner categories are excluded unless include_beginners is true."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "integer", "description": "Event id from list_events."},
                    "category": {"type": "string", "description": "Only this category, e.g. 'Boys 13' (case-insensitive)."},
                    "wheel": {"type": "string", "enum": ["20", "24", "all"], "default": "all",
                              "description": "'20' = 20-inch, '24' = cruiser."},
                    "include_beginners": {"type": "boolean", "default": False},
                },
                "required": ["event_id"],
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
        {
            "name": "search_riders",
            "title": "Search riders",
            "description": (
                "Find registered riders by name (diacritics-insensitive), UCI ID or plate number, optionally "
                "filtered by club or category. Returns public profile: club, categories, plate, ranking and points."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Name, part of name, UCI ID or plate."},
                    "club": {"type": "string", "description": "Part of the club name."},
                    "category": {"type": "string",
                                 "description": "Category, e.g. 'Girls 12', 'Men Elite' or 'Cruiser Men 30-34'."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
        {
            "name": "get_rider",
            "title": "Rider profile and results",
            "description": (
                "Public profile of one rider by UCI ID with their race results — the last 12 months, or a "
                "whole season when 'year' is given."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "uci_id": {"type": "integer", "description": "11-digit UCI ID."},
                    "year": {"type": "integer", "description": "Season year; default = last 12 months."},
                },
                "required": ["uci_id"],
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
        {
            "name": "get_ranking",
            "title": "National ranking",
            "description": "Current Czech BMX national ranking in one category: rank, rider, club and points.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "category": category_schema,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                },
                "additionalProperties": False,
            },
            "annotations": READ_ONLY,
        },
    ]


TOOLS = {
    "list_events": tool_list_events,
    "get_event": tool_get_event,
    "get_event_results": tool_get_event_results,
    "search_riders": tool_search_riders,
    "get_rider": tool_get_rider,
    "get_ranking": tool_get_ranking,
}


# ---------------------------------------------------------------------------
# JSON-RPC / MCP protokol
# ---------------------------------------------------------------------------

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _call_tool(params):
    name = params.get("name")
    args = params.get("arguments") or {}
    if name not in TOOLS:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "Tool arguments must be an object.")
    try:
        data = TOOLS[name](args)
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    text = json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": json.loads(text),
        "isError": False,
    }


def _dispatch(method, params):
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "title": "Czech BMX (czechbmx.cz)", "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": _tool_definitions()}
    if method == "tools/call":
        return _call_tool(params)
    raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")


def _handle_message(message):
    """Zpracuje jednu JSON-RPC zprávu; u notifikací a odpovědí vrací None."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "Invalid Request"}}
    if "method" not in message:
        return None  # odpověď klienta na náš požadavek — žádné neposíláme
    msg_id = message.get("id")
    is_notification = "id" not in message
    params = message.get("params") or {}
    if not isinstance(params, dict):
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": INVALID_PARAMS, "message": "params must be an object"}}
    if is_notification:
        return None  # notifications/initialized, notifications/cancelled… nic nedělají
    try:
        result = _dispatch(message["method"], params)
    except RpcError as exc:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": exc.code, "message": exc.message}}
    except Exception:  # noqa: BLE001
        logger.exception("MCP: chyba při zpracování %s", message.get("method"))
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": INTERNAL_ERROR, "message": "Internal error"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _origin_allowed(origin):
    if not origin:
        return True  # klienti mimo prohlížeč Origin neposílají
    allowed = {o.rstrip("/") for o in getattr(settings, "MCP_ALLOWED_ORIGINS", [])}
    allowed.add(settings.YOUR_DOMAIN.rstrip("/"))
    return origin.rstrip("/") in allowed


def _rpc_error_response(code, message, status):
    return JsonResponse({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}, status=status)


@csrf_exempt
def mcp_view(request):
    if request.method != "POST":
        # Bez SSE streamu: GET (server → klient stream) ani DELETE (konec session) nepodporujeme.
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    # Ochrana proti DNS rebindingu (požadavek specifikace MCP).
    if not _origin_allowed(request.headers.get("Origin")):
        return _rpc_error_response(INVALID_REQUEST, "Origin not allowed", 403)

    version = request.headers.get("MCP-Protocol-Version")
    if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _rpc_error_response(INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {version}", 400)

    throttle = McpRateThrottle()
    if not throttle.allow_request(request, None):
        response = _rpc_error_response(INVALID_REQUEST, "Rate limit exceeded", 429)
        wait = throttle.wait()
        if wait:
            response["Retry-After"] = str(int(wait) + 1)
        return response

    try:
        payload = json.loads(request.body or b"")
    except (ValueError, UnicodeDecodeError):
        return _rpc_error_response(PARSE_ERROR, "Parse error", 400)

    if isinstance(payload, list):
        if not payload:
            return _rpc_error_response(INVALID_REQUEST, "Invalid Request", 400)
        responses = [r for r in (_handle_message(m) for m in payload) if r is not None]
        if not responses:
            return HttpResponse(status=202)
        return JsonResponse(responses, safe=False, encoder=DjangoJSONEncoder)

    response = _handle_message(payload)
    if response is None:
        return HttpResponse(status=202)
    return JsonResponse(response, encoder=DjangoJSONEncoder)
