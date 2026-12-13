"""Backend-independent evidence schemas, role access, validation and helper commands."""

import json

from .review_source import READ_REVIEW_SOURCE
from .tool_pages import PAGE_NAME, PAGE_TOOL

SEARCH_TOOL = {
    "name": "search_experiments",
    "description": "Search local AVGRS experiments and cached literature by keyword.",
    "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    },
}
LIT_CONTEXT_TOOL = {
    "name": "get_literature_context",
    "description": (
        "Traverse the local AVGRS literature graph starting from a lit_id. "
        "Returns neighboring literature records, typed literature_edges, and linked experiments."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "lit_id": {"type": "string"},
            "hops": {"type": "integer"},
            "max_nodes": {"type": "integer"},
        },
        "required": ["lit_id"],
        "additionalProperties": False,
    },
}
EXTERNAL_SEARCH_TOOL = {
    "name": "search_external_literature",
    "description": (
        "Search external free preprint and paper aggregators (arXiv, TechRxiv, Semantic Scholar, "
        "OpenAlex, Europe PMC, Crossref). Returns paper metadata, abstracts, and HTML URLs "
        "(such as https://arxiv.org/html/<id>) that can be read with fetch_html_pages."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "sources": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer"},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}
FETCH_HTML_TOOL = {
    "name": "fetch_html_pages",
    "description": (
        "Fetch one or more non-PDF HTML web or literature pages (e.g., arXiv experimental HTML "
        "https://arxiv.org/html/<id>, PMC HTML, or PyTorch/Python documentation pages), strip HTML tags, "
        "and return plain text via the local read-through cache. ONLY useful for pages likely NOT to be "
        "PDF (do not pass URLs ending with .pdf)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "urls": {"type": "array", "items": {"type": "string"}},
            "max_chars": {"type": "integer"},
        },
        "required": ["urls"],
        "additionalProperties": False,
    },
}


def role_tools(
    researcher=False,
    worker=False,
    *,
    verifier=False,
    has_lit_context=True,
    has_external_search=True,
    has_fetch_html=True,
):
    tools = []
    if researcher:
        tools.append(SEARCH_TOOL)
        if has_lit_context:
            tools.append(LIT_CONTEXT_TOOL)
        if has_external_search:
            tools.append(EXTERNAL_SEARCH_TOOL)
        if has_fetch_html:
            tools.append(FETCH_HTML_TOOL)
    elif worker and has_fetch_html:
        tools.append(FETCH_HTML_TOOL)
    elif verifier:
        tools.append(READ_REVIEW_SOURCE)
    if tools:
        tools.append(PAGE_TOOL)
    return tools


def validate_arguments(name, args):
    if not isinstance(args, dict):
        raise ValueError(f"Arguments for {name} must be a JSON object")
    if name == "search_experiments":
        if args.keys() != {"query"} or not isinstance(args["query"], str):
            raise ValueError("Expected a single string query for search_experiments")
        query = args["query"].strip()
        if not 0 < len(query) <= 500:
            raise ValueError("Search query must contain 1 to 500 characters")
        return {"query": query}
    if name == "get_literature_context":
        extra = set(args) - {"lit_id", "hops", "max_nodes"}
        if extra or "lit_id" not in args or not isinstance(args["lit_id"], str):
            raise ValueError("Expected lit_id and optional hops/max_nodes for get_literature_context")
        lit_id = args["lit_id"].strip()
        if not 0 < len(lit_id) <= 64:
            raise ValueError("lit_id must contain 1 to 64 characters")
        cleaned = {"lit_id": lit_id, "hops": 1, "max_nodes": 15}
        if "hops" in args:
            hops = args["hops"]
            if type(hops) is not int or not 0 <= hops <= 3:
                raise ValueError("hops must be an integer between 0 and 3")
            cleaned["hops"] = hops
        if "max_nodes" in args:
            max_nodes = args["max_nodes"]
            if type(max_nodes) is not int or not 1 <= max_nodes <= 30:
                raise ValueError("max_nodes must be an integer between 1 and 30")
            cleaned["max_nodes"] = max_nodes
        return cleaned
    if name == "search_external_literature":
        extra = set(args) - {"query", "sources", "limit"}
        if extra or "query" not in args or not isinstance(args["query"], str):
            raise ValueError("Expected query and optional sources/limit for search_external_literature")
        query = args["query"].strip()
        if not 0 < len(query) <= 500:
            raise ValueError("External search query must contain 1 to 500 characters")
        cleaned = {"query": query, "sources": None, "limit": 5}
        if "sources" in args:
            sources = args["sources"]
            if not isinstance(sources, list) or not all(isinstance(s, str) and s.strip() for s in sources):
                raise ValueError("sources must be a list of non-empty strings")
            cleaned_sources = [s.strip() for s in sources]
            if cleaned_sources:
                cleaned["sources"] = cleaned_sources
        if "limit" in args:
            limit = args["limit"]
            if type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError("limit must be an integer between 1 and 20")
            cleaned["limit"] = limit
        return cleaned
    if name == "fetch_html_pages":
        extra = set(args) - {"urls", "max_chars"}
        if extra or "urls" not in args:
            raise ValueError("Expected urls and optional max_chars for fetch_html_pages")
        urls = args["urls"]
        if not isinstance(urls, list) or not 1 <= len(urls) <= 5:
            raise ValueError("urls must be a list of 1 to 5 URLs")
        cleaned_urls = []
        for url in urls:
            if not isinstance(url, str):
                raise ValueError("Each URL must be a string")
            stripped = url.strip()
            if not 0 < len(stripped) <= 2000:
                raise ValueError("Each URL must contain 1 to 2000 characters")
            cleaned_urls.append(stripped)
        cleaned = {"urls": cleaned_urls, "max_chars": None}
        if "max_chars" in args:
            max_chars = args["max_chars"]
            if type(max_chars) is not int or not 500 <= max_chars <= 5 * 1024 * 1024:
                raise ValueError("max_chars must be an integer between 500 and 5242880")
            cleaned["max_chars"] = max_chars
        return cleaned
    if name in {PAGE_NAME, READ_REVIEW_SOURCE["name"]}:
        return args  # The scoped source lookup validates arguments and returns actionable errors.
    raise ValueError(f"Unknown tool: {name}")


TOOL_SCRIPT = {
    "search_experiments": "db_cli",
    "get_literature_context": "db_cli",
    "search_external_literature": "external_search",
    "fetch_html_pages": "html_fetch",
}


def helper_command(name, arguments):
    if name == "search_experiments":
        args = ["search", f"--query={arguments['query']}", "--limit", "10"]
    elif name == "get_literature_context":
        args = [
            "lit-context",
            f"--lit-id={arguments['lit_id']}",
            "--hops",
            str(arguments["hops"]),
            "--max-nodes",
            str(arguments["max_nodes"]),
        ]
    elif name == "search_external_literature":
        args = [f"--query={arguments['query']}", "--limit", str(arguments["limit"])]
        if arguments["sources"]:
            args.append(f"--sources={','.join(arguments['sources'])}")
    elif name == "fetch_html_pages":
        args = [f"--url={url}" for url in arguments["urls"]]
        if arguments["max_chars"] is not None:
            args.extend(["--max-chars", str(arguments["max_chars"])])
    else:
        raise ValueError(f"No helper for {name}")
    return TOOL_SCRIPT[name], args


class WorkspaceTools:
    """Resolve the active batch lazily so every call inherits its scoped environment."""

    def __init__(self, invoke):
        self.invoke = invoke

    def call(self, name, **arguments):
        tool, args = helper_command(name, arguments)
        return json.dumps(self.invoke(tool, *args))

    def search(self, query):
        return self.call("search_experiments", query=query)

    def lit_context(self, lit_id, hops=1, max_nodes=15):
        return self.call("get_literature_context", lit_id=lit_id, hops=hops, max_nodes=max_nodes)

    def external_search(self, query, sources=None, limit=5):
        return self.call("search_external_literature", query=query, sources=sources, limit=limit)

    def fetch_html(self, urls, max_chars=None):
        return self.call("fetch_html_pages", urls=urls, max_chars=max_chars)
