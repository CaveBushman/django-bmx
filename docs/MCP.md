# MCP server czechbmx.cz

Web zveřejňuje [Model Context Protocol](https://modelcontextprotocol.io) server, přes který
AI asistenti (Claude, ChatGPT, Cursor…) čtou veřejná data: kalendář závodů, výsledky,
jezdce a ranking.

- **URL:** `https://czechbmx.cz/mcp` (alias `https://czechbmx.cz/api/v1/mcp/`)
- **Transport:** Streamable HTTP, bezstavový — každý JSON-RPC požadavek je `POST`, odpověď
  přijde rovnou jako `application/json`. Server nenabízí SSE stream (`GET` → 405) ani session.
- **Protokol:** verze `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`.
- **Autentizace:** žádná — vydává jen data, která jsou na webu veřejná.
- **Kód:** `api/mcp_server.py`, testy `api/tests_mcp.py`.

## Nástroje

Všechny jsou jen pro čtení (`readOnlyHint`). Výsledek je v `structuredContent` a zároveň
jako JSON text v `content`. Špatný argument nebo nenalezený záznam vrací `isError: true`
s vysvětlením.

| Nástroj | K čemu | Argumenty |
|---|---|---|
| `list_events` | kalendář závodů (bez filtru data = aktuální rok) | `year`, `date_from`, `date_to`, `upcoming`, `type` (hodnoty `EventType`), `search`, `limit` (≤ 200) |
| `get_event` | detail závodu, registrace (vč. přesunu na bikody.com), dokumenty, souhrn výsledků | `event_id` |
| `get_event_results` | výsledky závodu po kategoriích | `event_id`, `category`, `wheel` (`20`/`24`/`all`), `include_beginners` |
| `search_riders` | hledání jezdců podle jména (bez diakritiky), UCI ID nebo čísla | `query`, `club`, `category`, `limit` (≤ 50) |
| `get_rider` | veřejný profil jezdce + výsledky (12 měsíců nebo sezóna) | `uci_id`, `year` |
| `get_ranking` | aktuální ranking v kategorii | `category` (výčet z rankingu), `limit` (≤ 500) |

Jezdci jsou jen aktivní (`is_active`). Z profilu se vydává jméno, klub, národnost, pohlaví,
kategorie, startovní číslo, ranking a body — **nikdy** datum narození, kontakty, adresa,
rodné číslo ani transpondéry. U závodů se nevydává `event_code` (párovací kód BMX Event Control).

## Ochrana

- **Rate limit:** throttle scope `mcp`, výchozí `120/minute` na IP (env `MCP_RATE`). Při
  překročení HTTP 429 s `Retry-After`.
- **Origin:** požadavky s hlavičkou `Origin` projdou jen z vlastní domény (`YOUR_DOMAIN`) a
  z `MCP_ALLOWED_ORIGINS` (env, čárkami oddělený seznam) — ochrana proti DNS rebindingu
  podle specifikace MCP. Klienti mimo prohlížeč `Origin` neposílají.
- Endpoint je `csrf_exempt` (není to formulář, nic nemění).

## Připojení

**Claude Code:**

```bash
claude mcp add --transport http czechbmx https://czechbmx.cz/mcp
```

**Claude (web/desktop):** Settings → Connectors → Add custom connector → URL `https://czechbmx.cz/mcp`.

**Ruční test:**

```bash
curl -s https://czechbmx.cz/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_events","arguments":{"upcoming":true}}}'
```

## Přidání nástroje

1. Funkce `tool_<jméno>(args) -> dict` v `api/mcp_server.py`; argumenty čti přes `_int_arg`,
   `_str_arg`, `_bool_arg`, `_date_arg`, chyby hlas `raise ToolError(...)`.
2. Popis a `inputSchema` do `_tool_definitions()`, funkci do `TOOLS`.
3. Vydávej jen veřejná data — při pochybnosti se drž polí, která ukazuje web.
4. Test do `api/tests_mcp.py`.
