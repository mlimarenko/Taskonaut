"""Page-only searches and revision-bound text windows for BookStack and Confluence."""

import hashlib
import json
import re
from html.parser import HTMLParser
from typing import Annotated, ClassVar
from urllib.parse import parse_qs, urlsplit

from pydantic import Field, StringConstraints, model_validator

from .connector_errors import ConnectorError
from .connector_schemas import Args
from .service_reads import (
    MAX_RESPONSE_BYTES,
    ReadAccount,
    ReadService,
    invalid_response,
)

TEXT_WINDOW = 4000
PAGE_ID = r"^[1-9][0-9]{0,19}$"
CURSOR = r"^[!-~]{1,2048}$"


class PageSearch(Args):
    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=250)] = Field(
        default="", description="Search text, not a filter expression. Omit to list visible pages.",
    )
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class BookStackSearch(PageSearch):
    page: int = Field(default=1, ge=1, le=10000, strict=True)


class ConfluenceSearch(PageSearch):
    cursor: str | None = Field(default=None, pattern=CURSOR, description="Cloud continuation from next_arguments.")
    start: int = Field(default=0, ge=0, le=1_000_000, strict=True, description="Data Center result offset.")


class PageRead(Args):
    page_id: str = Field(pattern=PAGE_ID, description="Exact numeric page ID returned by search.")
    offset: int = Field(default=0, ge=0, le=MAX_RESPONSE_BYTES, strict=True)
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def continuation(self):
        if self.offset and not self.revision:
            raise ValueError("Continue with the revision from next_arguments.")
        return self


class PageText(HTMLParser):
    separators = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"})
    skipped = frozenset({"script", "style", "iframe", "template", "ac:parameter"})

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.skipped:
            self.hidden += 1
        if not self.hidden:
            if tag in self.separators:
                self.parts.append("\n")
            elif tag in {"td", "th"}:
                self.parts.append("\t")

    def handle_endtag(self, tag):
        if tag in self.skipped and self.hidden:
            self.hidden -= 1
        if not self.hidden and tag in self.separators:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def unknown_decl(self, data):
        if data.startswith("CDATA["):
            self.handle_data(data[6:])


def _identity(row, title_field):
    if not isinstance(row, dict):
        raise invalid_response()
    page_id, title = str(row.get("id")), row.get(title_field)
    if (not re.fullmatch(PAGE_ID, page_id) or not isinstance(title, str)
            or not title.strip() or len(title) > 500):
        raise invalid_response()
    return {"id": page_id, "title": title}


def _window(page, markup, args, account: ReadAccount):
    if page["id"] != args["page_id"] or not isinstance(markup, str):
        raise invalid_response()
    parser = PageText()
    parser.feed(markup)
    parser.close()
    text = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
    account.check_output(text)
    revision = hashlib.sha256(f"{page['id']}\0{page['title']}\0{text}".encode()).hexdigest()
    if args["revision"] is not None and args["revision"] != revision:
        raise ConnectorError("Page changed. Start reading from the beginning.", code="source_changed", dispatched=True)
    start = args["offset"]
    if start and start >= len(text):
        raise ConnectorError("The page offset is outside the text.", dispatched=True)
    end = start + TEXT_WINDOW
    more = end < len(text)
    return {
        **page, "revision": revision, "text": text[start:end], "offset": start, "truncated": more,
        "next_arguments": {**args, "offset": end, "revision": revision} if more else None,
    }


def _search_rows(data, key, limit):
    if not isinstance(data, dict) or not isinstance(data.get(key), list) or len(data[key]) > limit:
        raise invalid_response()
    if any(not isinstance(row, dict) or row.get("type") != "page" for row in data[key]):
        raise invalid_response()
    return data[key]


class BookStack(ReadService):
    provider = "bookstack"
    title = "BookStack"
    probe = ("search", {"limit": 1})
    operations: ClassVar = {
        "search": (BookStackSearch, "Search BookStack pages. Follow next_arguments for more results."),
        "page": (PageRead, "Read BookStack page text by ID. Follow next_arguments for the same revision."),
    }

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        if operation == "page":
            data = (await self.request("GET", f"/api/pages/{args['page_id']}", account=account)).data
            return _window(_identity(data, "name"), data.get("html"), args, account)
        if any(c in args["query"] for c in "{}"):
            raise ConnectorError("Supply search text without BookStack filters.", dispatched=False)
        page, count = args["page"], args["limit"]
        params = {"query": (args["query"] + " {type:page}").strip(), "page": page, "count": count}
        data = (await self.request("GET", "/api/search", account=account, params=params)).data
        rows = _search_rows(data, "data", count)
        total = data.get("total")
        if type(total) is not int or total < len(rows):
            raise invalid_response()
        items = [_identity(row, "name") for row in rows]
        more = page * count < total
        if more and (len(items) != count or page == 10000):
            raise invalid_response()
        return {"items": items, "total": total, "next_arguments": {**args, "page": page + 1} if more else None}


def _continuation(data, args, cloud):
    links = data.get("_links", {})
    if not isinstance(links, dict):
        raise invalid_response()
    following = links.get("next")
    if following is None:
        return None
    if not isinstance(following, str) or len(following) > 8192:
        raise invalid_response()
    # Keep only the continuation value. The next request always uses the enrolled installation.
    params = parse_qs(urlsplit(following).query, keep_blank_values=True, max_num_fields=40)
    key = "cursor" if cloud else "start"
    values = params.get(key, [])
    if len(values) != 1:
        raise invalid_response()
    value = values[0]
    if cloud:
        if not re.fullmatch(CURSOR, value) or value == args["cursor"]:
            raise invalid_response()
        return {**args, "cursor": value}
    if not re.fullmatch(r"[0-9]{1,7}", value) or not args["start"] < int(value) <= 1_000_000:
        raise invalid_response()
    return {**args, "start": int(value)}


class Confluence(ReadService):
    provider = "confluence"
    title = "Confluence"
    probe = ("search", {"limit": 1})
    operations: ClassVar = {
        "search": (ConfluenceSearch, "Find Confluence pages by text, not CQL. Follow next_arguments for more results."),
        "page": (PageRead, "Read Confluence page text by ID. Follow next_arguments for the same revision."),
    }

    @classmethod
    def configuration(cls, credentials):
        account = super().configuration(credentials)
        if account.authorization.startswith("Basic ") and not account.base_url.endswith("/wiki"):
            raise ConnectorError("Use the Confluence Cloud site address ending in /wiki.", dispatched=False)
        return account

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        cloud = account.authorization.startswith("Basic ")
        if operation == "page":
            page_id = args["page_id"]
            path = f"/api/v2/pages/{page_id}" if cloud else f"/rest/api/content/{page_id}"
            params = {"body-format": "storage"} if cloud else {"expand": "body.storage"}
            data = (await self.request("GET", path, account=account, params=params)).data
            page = _identity(data, "title")
            if (not cloud and data.get("type") != "page") or data.get("status") != "current":
                raise invalid_response()
            return _window(page, data["body"]["storage"]["value"], args, account)
        if (cloud and args["start"]) or (not cloud and args["cursor"]):
            raise ConnectorError("Use the continuation returned by this site.", dispatched=False)
        cql = "type = page"
        if args["query"]:
            cql += " AND text ~ " + json.dumps(args["query"], ensure_ascii=False)
        params = {"cql": cql, "limit": args["limit"]}
        if cloud and args["cursor"]:
            params["cursor"] = args["cursor"]
        if not cloud:
            params["start"] = args["start"]
        data = (await self.request("GET", "/rest/api/content/search", account=account, params=params)).data
        rows = _search_rows(data, "results", args["limit"])
        return {"items": [_identity(row, "title") for row in rows],
                "next_arguments": _continuation(data, args, cloud)}
