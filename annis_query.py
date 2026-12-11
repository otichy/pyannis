"""Query graphANNIS over HTTP and export annotated concordances (Python 3.10+).

Import AnnisClient for scripting, or run this file with --help. No third-party
dependencies are required. All service operations used here are read-only.
"""

from __future__ import annotations

import argparse
import base64
import csv
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Iterable, Iterator, TextIO
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


DEFAULT_URL = "http://localhost:5711/v1"
ROLES_CLAIM = "https://corpus-tools.org/annis/roles"
TOKEN = "annis::tok"
NODE_TYPE = "annis::node_type"
WHITESPACE = "annis::tok-whitespace-after"
AQL_TEXT = r'"[^"]*"|/(?:[^/\\]|\\.)*/'
AQL_NAMED_NODE = re.compile(AQL_TEXT + r"|(?P<name>[A-Za-z][A-Za-z0-9]*)#")
AQL_NODE_REFERENCE = re.compile(AQL_TEXT + r"|#(?P<number>[0-9]+)")


class AnnisError(RuntimeError):
    """An actionable API, authentication, or graph interpretation error."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # In particular, never forward a desktop bearer token to another host.
        return None


def _loopback(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}


def discover_desktop_config(base_url: str) -> Path | None:
    """Find the config of the Windows backend actually listening on this port.

    Do not search old temporary files: each desktop startup has a new secret.
    No credentials are printed or passed on a subprocess command line.
    """
    if sys.platform != "win32" or not _loopback(base_url):
        return None
    parsed = urllib.parse.urlsplit(base_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    script = (
        "$ErrorActionPreference='Stop'; "
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
        f"$backendIds=@(Get-NetTCPConnection -State Listen -LocalPort {port} "
        "| Select-Object -ExpandProperty OwningProcess -Unique); "
        "@(foreach ($backendId in $backendIds) { "
        "$backendProcess=Get-CimInstance Win32_Process -Filter \"ProcessId=$backendId\"; "
        "if ($backendProcess.Name -like 'graphannis-webservice*') { "
        "$backendProcess.CommandLine } }) | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=20, check=False,
        )
        if result.returncode or not result.stdout.strip():
            return None
        # The script forces UTF-8 so non-ASCII path names survive PowerShell.
        lines = json.loads(result.stdout.decode("utf-8-sig"))
    except (OSError, subprocess.TimeoutExpired, ValueError, UnicodeError):
        return None
    if isinstance(lines, str):
        lines = [lines]
    for command in lines or []:
        match = re.search(r'--config\s+(?:"([^"]+)"|\x27([^\x27]+)\x27|(\S+))', command)
        if match:
            path = Path(next(group for group in match.groups() if group is not None))
            if path.name.startswith("annis-service-config-desktop-") and path.is_file():
                return path
    return None


def _desktop_secret(path: Path) -> str:
    """Read the small generated desktop TOML, including on Python 3.10.

    This deliberately supports only the generated auth settings, not arbitrary
    TOML documents. Desktop secrets are alphanumeric (see ServiceStarterDesktop).
    """
    values = {}
    section = ""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip() + "."
        match = re.fullmatch(r'([\w.]+)\s*=\s*([\x27"])([A-Za-z0-9_-]+)\2\s*(?:#.*)?', line)
        if match:
            values[section + match[1]] = match[3]
    if values.get("auth.token_verification.type") != "HS256":
        raise AnnisError("Expected an ANNIS Desktop HS256 authentication configuration.")
    secret = values.get("auth.token_verification.secret")
    if not secret:
        raise AnnisError("Cannot read the signing secret from the desktop configuration.")
    return secret


def desktop_token(path: Path) -> str:
    """Create a short-lived token using the same identity as ANNIS Desktop."""
    secret = _desktop_secret(path)

    def encode(value: bytes) -> bytes:
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    header = encode(b'{"alg":"HS256","typ":"JWT"}')
    payload = encode(json.dumps({
        "sub": "desktop", "iat": now, "exp": now + 300,
        ROLES_CLAIM: ["admin"],
    }, separators=(",", ":")).encode("utf-8"))
    message = header + b"." + payload
    signature = encode(hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest())
    return (message + b"." + signature).decode("ascii")


def match_node_names(match_id: str) -> list[str]:
    """Strip graphANNIS annotation prefixes, as its node_names_from_match does.

    Do not URL-decode: encoded names must still agree with GraphML node IDs.
    """
    return [part.split("::", 2)[-1] for part in match_id.split()]


def _aql_parts(query: str) -> Iterator[str]:
    """Yield the query's terms and Boolean operators, keeping literals intact."""
    start = 0
    for token in re.finditer(AQL_TEXT + r"|(?P<operator>[()&|])", query):
        operator = token["operator"]
        if operator is None:
            continue
        term = query[start:token.start()].strip()
        if term:
            yield term
        yield operator
        start = token.end()
    term = query[start:].strip()
    if term:
        yield term


@dataclass(frozen=True)
class _QueryAlternative:
    names: tuple[str | None, ...]
    query: str
    pin_variables: tuple[str, ...]


def _aql_node_id(node_id: str) -> str:
    if '"' not in node_id:
        return f'"{node_id}"'
    # Exact AQL strings cannot contain a double quote. Use a literal regex.
    escaped = re.sub(r"[\\.^$*+?{}\[\]()|/]", lambda match: fr"\x{{{ord(match[0]):x}}}", node_id)
    return f"/{escaped}/"


def parse_graphml(xml: str) -> dict:
    """Read namespaced or unnamespaced graphANNIS GraphML, retaining annotations."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise AnnisError(f"Invalid GraphML returned by the service: {exc}") from exc

    def tag(element):
        return element.tag.rsplit("}", 1)[-1]

    keys = {}
    for element in root:
        if tag(element) == "key":
            default = next((child.text or "" for child in element if tag(child) == "default"), None)
            keys[element.attrib["id"]] = {
                "name": element.get("attr.name", element.attrib["id"]),
                "for": element.get("for", "all"), "default": default,
            }

    def annotations(element, kind):
        result = {
            key["name"]: key["default"] for key in keys.values()
            if key["for"] in {kind, "all"} and key["default"] is not None
        }
        for child in element:
            if tag(child) == "data":
                key_id = child.attrib["key"]
                result[keys.get(key_id, {"name": key_id})["name"]] = "".join(child.itertext())
        return result

    graph = next((element for element in root if tag(element) == "graph"), None)
    if graph is None:
        raise AnnisError("The service response contains no GraphML graph.")
    nodes, edges = {}, []
    for element in graph:
        if tag(element) == "node":
            nodes[element.attrib["id"]] = annotations(element, "node")
        elif tag(element) == "edge":
            label = element.get("label", "")
            component = label.split("/", 2)
            edges.append({
                "id": element.get("id"), "source": element.attrib["source"],
                "target": element.attrib["target"], "label": label,
                "component": dict(zip(("type", "layer", "name"), component)),
                "annotations": annotations(element, "edge"),
            })
    return {"nodes": nodes, "edges": edges, "annotations": annotations(graph, "graph")}


def _reachable(start: str, adjacency: dict[str, set[str]]) -> set[str]:
    visited, pending = set(), [start]
    while pending:
        node = pending.pop()
        if node not in visited:
            visited.add(node)
            pending.extend(adjacency.get(node, set()) - visited)
    return visited


def _ordered_runs(tokens: set[str], edges: list[dict]) -> tuple[list[list[str]], set[tuple[str, str]]]:
    """Order base tokens using real and synthetic gap edges, never node names."""
    outgoing = {node: set() for node in tokens}
    incoming = {node: set() for node in tokens}
    gap_edges = set()
    for edge in edges:
        component = edge["component"]
        if (component.get("type"), component.get("layer")) != ("Ordering", "annis"):
            continue
        source, target = edge["source"], edge["target"]
        if source not in tokens or target not in tokens:
            continue
        if component.get("name") == "datasource-gap":
            gap_edges.add((source, target))
        elif component.get("name") == "":
            outgoing[source].add(target)
            incoming[target].add(source)
    # ANNIS can return a gap edge across tokens already joined by ordinary ordering.
    gaps = {(source, target) for source, target in gap_edges
            if source == target or target not in _reachable(source, outgoing)}
    for source, target in gaps:
        outgoing[source].add(target)
        incoming[target].add(source)
    if any(len(neighbors) > 1 for neighbors in [*outgoing.values(), *incoming.values()]):
        raise AnnisError("Base-token ordering branches; a reliable concordance cannot be constructed.")
    runs, visited = [], set()
    # Sorting only makes the presentation of independent runs deterministic.
    # No order BETWEEN disconnected runs is inferred from this sorting.
    for first in sorted(node for node in tokens if not incoming[node]):
        run, node = [], first
        while node is not None:
            if node in visited:
                raise AnnisError("Cycle in base-token ordering.")
            visited.add(node)
            run.append(node)
            node = next(iter(outgoing[node]), None)
        runs.append(run)
    if visited != tokens:
        raise AnnisError("Cycle in base-token ordering.")
    return runs, gaps


def _render(tokens: list[dict], marked: bool = False) -> str:
    parts = []
    for index, token in enumerate(tokens):
        if index:
            parts.append(" … " if token["gap_before"] else tokens[index - 1]["annotations"].get(WHITESPACE, " "))
        text = token["text"]
        if marked and token["match_nodes"]:
            labels = ",".join(map(str, token["match_nodes"]))
            text = f"[[{labels}:{text}]]"
        parts.append(text)
    return "".join(parts).strip()


def concordance_from_graph(
    graph: dict, node_names: list[str], *, corpus: str, query: str,
    match_id: str, number: int, focus: list[int] | None = None,
) -> dict:
    """Build one export record, including the entire returned annotation graph.

    Node indices in highlights are one-based positions in the API match tuple.
    With disconnected token streams, each run is preserved and KWIC is left null
    rather than inventing an order. Synthetic datasource-gap edges join windows.
    """
    nodes, edges = graph["nodes"], graph["edges"]
    missing = set(node_names) - nodes.keys()
    if missing:
        raise AnnisError(f"Matched nodes are missing from the context graph: {sorted(missing)}")
    if focus is not None and (not focus or any(index < 1 or index > len(node_names) for index in focus)):
        raise AnnisError(f"Focus indices must be between 1 and {len(node_names)} for this match.")
    selected = set(focus) if focus is not None else set(range(1, len(node_names) + 1))
    coverage, parents = {}, {}
    for edge in edges:
        ctype = edge["component"].get("type")
        if ctype in {"Coverage", "PartOf"}:
            adjacency = coverage if ctype == "Coverage" else parents
            adjacency.setdefault(edge["source"], set()).add(edge["target"])
    # A node with a tok annotation may itself be a segmentation covering tokens.
    base_tokens = {node for node, annos in nodes.items() if TOKEN in annos and not coverage.get(node)}
    runs, gaps = _ordered_runs(base_tokens, edges)
    covered = [_reachable(node, coverage) & base_tokens for node in node_names]
    warnings = []
    for index in sorted(selected):
        if not covered[index - 1]:
            warnings.append(f"Matched node {index} has no covered base tokens.")
    if len(runs) > 1:
        warnings.append("Multiple disconnected token streams: token_runs have no established mutual order; KWIC is null.")
    token_runs = []
    for run in runs:
        token_runs.append([
            {"id": node, "text": nodes[node][TOKEN], "annotations": nodes[node],
             "match_nodes": [index for index in sorted(selected) if node in covered[index - 1]],
             "gap_before": position > 0 and (run[position - 1], node) in gaps}
            for position, node in enumerate(run)
        ])

    kwic = None
    if len(token_runs) <= 1:
        tokens = token_runs[0] if token_runs else []
        positions = [index for index, token in enumerate(tokens) if token["match_nodes"]]
        if positions:
            start, end = min(positions), max(positions) + 1
            left_text, right_text = _render(tokens[:start]), _render(tokens[end:])
            if start > 0 and tokens[start]["gap_before"]:
                left_text += " …"
            if end < len(tokens) and tokens[end]["gap_before"]:
                right_text = "… " + right_text
            kwic = {"left": left_text, "match": _render(tokens[start:end]),
                    "right": right_text, "marked": _render(tokens, marked=True)}
        else:
            kwic = {"left": "", "match": "", "right": "", "marked": _render(tokens)}

    metadata = {node: annos for node, annos in nodes.items() if annos.get(NODE_TYPE) == "corpus"}
    documents = sorted(node for node, annos in metadata.items() if "annis::doc" in annos)
    # Identify deepest metadata scopes using PartOf, then inherit from ancestors.
    # Preserve every scoped value separately in `metadata`; flatten only for CSV.
    ancestors = {node: (_reachable(node, parents) - {node}) & metadata.keys() for node in metadata}
    ancestor_nodes = set().union(*ancestors.values()) if ancestors else set()
    leaves = sorted(metadata.keys() - ancestor_nodes)
    inherited = []
    for leaf in leaves:
        values = {}
        scopes = ancestors[leaf] | {leaf}
        for scope in sorted(scopes, key=lambda node: (len(ancestors[node]), node)):
            values.update(metadata[scope])
        inherited.append(values)
    flat = {}
    for key in sorted({key for values in inherited for key in values}):
        # Multiple scopes with different values are represented as a JSON array
        # in CSV, not silently replaced by the last document's value.
        values = list(dict.fromkeys(value[key] for value in inherited if key in value))
        flat[key] = values[0] if len(values) == 1 else values
    token_order = [node for run in runs for node in run]
    return {
        "number": number, "corpus": corpus, "query": query, "match_id": match_id,
        "documents": documents, "concordance": kwic,
        "match_nodes": [
            {"index": index, "id": node, "annotations": nodes[node],
             "token_ids": [token for token in token_order if token in covered[index - 1]]}
            for index, node in enumerate(node_names, 1)
        ],
        "metadata": metadata, "metadata_flat": flat, "token_runs": token_runs,
        "graph": graph, "warnings": warnings,
    }


class AnnisClient:
    """Read-only graphANNIS HTTP client, usable independently of the CLI.

    auth='auto' uses ANNIS_TOKEN when provided, otherwise discovers the active
    local Windows desktop backend. auth='none' makes anonymous requests.
    desktop_config may be supplied explicitly for other operating systems.
    """

    def __init__(self, base_url: str = DEFAULT_URL, *, token: str | None = None,
                 auth: str = "auto", desktop_config: str | Path | None = None,
                 timeout: float = 120):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("base_url must be an HTTP(S) API URL, without credentials, query, or fragment.")
        if auth not in {"auto", "desktop", "none"}:
            raise ValueError("auth must be auto, desktop, or none")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if desktop_config and not _loopback(base_url):
            raise AnnisError("Desktop authentication is restricted to loopback API addresses.")
        if auth == "none" and (token or desktop_config):
            raise ValueError("auth='none' cannot be combined with a token or desktop config")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._token = (token or os.environ.get("ANNIS_TOKEN")) if auth != "none" else None
        self._desktop_config = Path(desktop_config) if desktop_config else None
        if not self._token and auth != "none":
            self._desktop_config = self._desktop_config or discover_desktop_config(self.base_url)
        if auth == "desktop" and not self._desktop_config and not self._token:
            raise AnnisError("No running ANNIS Desktop backend found. Start ANNIS or pass --desktop-config PATH.")
        self._opener = urllib.request.build_opener(_NoRedirect())

    @property
    def authentication(self) -> str:
        return "desktop" if self._desktop_config and not self._token else "bearer" if self._token else "anonymous"

    def _request(self, path: str, data: dict | None = None) -> str:
        headers = {"Accept": "application/json, application/xml, text/plain"}
        if self._desktop_config and not self._token:
            # Renew for each request: exports can last longer than five minutes.
            token = desktop_token(self._desktop_config)
        else:
            token = self._token
        if token:
            headers["Authorization"] = "Bearer " + token
        payload = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=payload, headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", errors="replace")
            hint = " Check authentication and corpus access." if exc.code in {401, 403} else ""
            raise AnnisError(f"HTTP {exc.code} for {path}: {detail}.{hint}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise AnnisError(f"Cannot contact {self.base_url}: {exc}") from exc

    def corpora(self) -> list[str]:
        return json.loads(self._request("/corpora"))

    def annotations(self, corpus: str, *, list_values: bool = False) -> dict:
        path = "/corpora/" + urllib.parse.quote(corpus, safe="")
        return {
            "node_annotations": json.loads(self._request(path + "/node-annotations?list_values=" + str(list_values).lower())),
            "components": json.loads(self._request(path + "/components")),
        }

    def count(self, corpus: str, query: str, *, query_language: str = "AQL") -> dict:
        return json.loads(self._request("/search/count", {
            "corpora": [corpus], "query": query, "query_language": query_language,
        }))

    def iter_matches(self, corpus: str, query: str, *, limit: int | None = 100,
                     offset: int = 0, page_size: int = 100,
                     query_language: str = "AQL") -> Iterator[str]:
        """Yield raw match tuples in stable Normal order; limit=None means all."""
        if (limit is not None and limit < 0) or offset < 0 or page_size < 1:
            raise ValueError("limit/offset must be nonnegative, and page_size must be positive")
        received = 0
        while limit is None or received < limit:
            size = page_size if limit is None else min(page_size, limit - received)
            text = self._request("/search/find", {
                "corpora": [corpus], "query": query, "query_language": query_language,
                "limit": size, "offset": offset + received, "order": "Normal",
            })
            matches = [line.strip() for line in text.splitlines() if line.strip()]
            yield from matches
            received += len(matches)
            if len(matches) < size:
                break

    def subgraph(self, corpus: str, node_names: list[str], *, left: int = 5, right: int = 5) -> dict:
        if left < 0 or right < 0:
            raise ValueError("left and right context must be nonnegative")
        xml = self._request("/corpora/" + urllib.parse.quote(corpus, safe="") + "/subgraph", {
            "node_ids": node_names, "left": left, "right": right,
        })
        return parse_graphml(xml)

    def _node_descriptions(self, query: str, query_language: str) -> list[dict]:
        params = urllib.parse.urlencode({"query": query, "query_language": query_language})
        return json.loads(self._request("/search/node-descriptions?" + params))

    def _query_conjunctions(self, query: str) -> dict[int, list[str]]:
        parts = list(_aql_parts(query))
        operators = {"(", ")", "&", "|"}
        if "|" not in parts:
            return {0: [part for part in parts if part not in operators]}

        # Replace each term with a node marking its position. ANNIS expands the
        # same Boolean expression and returns the original alternative numbering.
        markers = " ".join(part if part in operators else f"Term{index}#node"
                           for index, part in enumerate(parts))
        alternatives: dict[int, list[str]] = {}
        for node in self._node_descriptions(markers, "AQL"):
            term = parts[int(node["variable"].removeprefix("Term"))]
            alternatives.setdefault(node["alternative"], []).append(term)
        return alternatives

    def _query_name_candidates(self, query: str, query_language: str) -> dict[int, list[_QueryAlternative]]:
        alternatives: dict[int, list[dict]] = {}
        for description in self._node_descriptions(query, query_language):
            alternatives.setdefault(description["alternative"], []).append(description)

        conjunctions = None
        # Compatibility mode applies legacy metadata constraints to every alternative
        # and appends their descriptions plus an extra document node, outside the match tuple.
        legacy_metadata = []
        if query_language == "AQLQuirksV3" and "meta::" in query:
            conjunctions = self._query_conjunctions(query)
            legacy_metadata = [term for terms in conjunctions.values() for term in terms if term.startswith("meta::")]

        by_size: dict[int, list[_QueryAlternative]] = {}
        for alternative, nodes in sorted(alternatives.items()):
            if legacy_metadata:
                nodes = nodes[:-(len(legacy_metadata) + 1)]
            returned = [(index, node["variable"]) for index, node in enumerate(nodes, 1)
                        if not node.get("optional")]
            names = tuple(None if variable.isdecimal() else variable for _, variable in returned)
            if len(alternatives) == 1:
                return {len(names): [_QueryAlternative(names, query, ())]}
            if conjunctions is None:
                conjunctions = self._query_conjunctions(query)

            # Standalone probes renumber numeric references. Pin nodes at the start
            # so their IDs form a prefix even when compatibility mode adds nodes.
            pins = returned
            if query_language == "AQLQuirksV3":
                # The first returned node is sufficient to bound the probe. An
                # initial optional node can act as the legacy metadata anchor.
                pins = [] if legacy_metadata and nodes and nodes[0].get("optional") else returned[:1]
            numbered = {int(node["variable"]): index + len(pins)
                        for index, node in enumerate(nodes, 1) if node["variable"].isdecimal()}

            def rebase_reference(token: re.Match[str]) -> str:
                number = token["number"]
                return f"#{numbered[int(number)]}" if number else token[0]

            terms = [term for term in conjunctions[alternative] if not term.startswith("meta::")]
            probe = AQL_NODE_REFERENCE.sub(rebase_reference, " & ".join(terms + legacy_metadata))
            pin_variables = tuple(str(index + len(pins)) if variable.isdecimal() else variable
                                  for index, variable in pins)
            by_size.setdefault(len(names), []).append(_QueryAlternative(names, probe, pin_variables))
        return by_size

    def _match_query_names(self, corpus: str, match_id: str, node_ids: list[str],
                           candidates: list[_QueryAlternative], query_language: str) -> tuple[str | None, ...] | None:
        match = match_id.split()
        # Some server versions expose unbound placeholders in disjunctive matches.
        if not candidates or any(part.startswith("::") for part in match):
            return None
        if all(candidate.names == candidates[0].names for candidate in candidates):
            return candidates[0].names

        # /search/find supplies the tuple but does not identify its alternative.
        # Ask ANNIS which alternative produced it, including its annotation keys.
        for candidate in candidates:
            pins = [f"annis:node_name={_aql_node_id(node_id)} _ident_ #{variable}"
                    for node_id, variable in zip(node_ids, candidate.pin_variables)]
            probe = " & ".join([*pins, candidate.query])
            hits = self.iter_matches(corpus, probe, limit=None, query_language=query_language)
            if any(hit.split()[len(pins):] == match for hit in hits):
                return candidate.names
        return None

    def iter_concordances(self, corpus: str, query: str, *, left: int = 5, right: int = 5,
                          limit: int | None = 100, offset: int = 0, page_size: int = 100,
                          query_language: str = "AQL", focus: list[int] | None = None) -> Iterator[dict]:
        """Yield complete concordance records without loading all hits into RAM."""
        if left < 0 or right < 0:
            raise ValueError("left and right context must be nonnegative")
        has_names = any(token["name"] for token in AQL_NAMED_NODE.finditer(query))
        name_candidates = None
        for number, match_id in enumerate(self.iter_matches(
            corpus, query, limit=limit, offset=offset, page_size=page_size,
            query_language=query_language,
        ), offset + 1):
            node_ids = match_node_names(match_id)
            graph = self.subgraph(corpus, node_ids, left=left, right=right)
            record = concordance_from_graph(graph, node_ids, corpus=corpus, query=query,
                                            match_id=match_id, number=number, focus=focus)
            if has_names:
                if name_candidates is None:
                    name_candidates = self._query_name_candidates(query, query_language)
                names = self._match_query_names(corpus, match_id, node_ids,
                                                name_candidates.get(len(node_ids), []), query_language)
                if names is None:
                    record["warnings"].append("Could not map AQL node names to this match tuple.")
                else:
                    for node, name in zip(record["match_nodes"], names):
                        if name is not None:
                            node["name"] = name
            yield record


CSV_FIELDS = [
    "number", "corpus", "query", "documents", "left", "match", "right", "concordance",
    "match_id", "metadata_json", "matched_nodes_json", "token_runs_json", "graph_json", "warnings_json",
]


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _csv_row(record: dict) -> dict:
    kwic = record["concordance"] or {}
    row = {key: record[key] for key in ("number", "corpus", "query", "match_id")}
    row.update({"documents": _json(record["documents"]),
                "left": kwic.get("left", ""), "match": kwic.get("match", ""),
                "right": kwic.get("right", ""), "concordance": kwic.get("marked", ""),
                "metadata_json": _json(record["metadata"]),
                "matched_nodes_json": _json(record["match_nodes"]),
                "token_runs_json": _json(record["token_runs"]),
                "graph_json": _json(record["graph"]), "warnings_json": _json(record["warnings"])})
    for key, value in record["metadata_flat"].items():
        row["meta." + key] = _json(value) if isinstance(value, list) else value
    for node in record["match_nodes"]:
        prefix = f"node{node['index']}"
        if "name" in node:
            row[prefix + "_name"] = node["name"]
        for key, value in node["annotations"].items():
            row[f"{prefix}.{key}"] = value
    return row


def write_records(records: Iterable[dict], stream: TextIO, *, format: str = "jsonl") -> int:
    """Write JSON Lines or CSV, returning the number of records exported.

    CSV is spooled to disk first so columns include metadata and matched-node
    annotation keys first encountered in LATER documents, using bounded memory.
    """
    count = 0
    if format == "jsonl":
        for record in records:
            stream.write(_json(record) + "\n")
            count += 1
    elif format == "csv":
        extra_fields = set()
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", newline="") as spool:
            for record in records:
                row = _csv_row(record)
                extra_fields.update(row.keys() - set(CSV_FIELDS))
                spool.write(_json(row) + "\n")
                count += 1
            # Name columns use a distinct separator to avoid annotation key collisions.
            fields = sorted(extra_fields, key=lambda field: field if "." in field else field.removesuffix("_name"))
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS + fields)
            writer.writeheader()
            spool.seek(0)
            for line in spool:
                writer.writerow(json.loads(line))
    else:
        raise ValueError("format must be csv or jsonl")
    return count


def export_records(records: Iterable[dict], output: str | Path, *, format: str = "jsonl") -> int:
    """Atomically replace the output only after all requests and writes succeed."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig" if format == "csv" else "utf-8", newline="",
            dir=output.parent, prefix=".annis-export-", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            count = write_records(records, stream, format=format)
        os.replace(temporary, output)
        return count
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _nonnegative(value: str) -> int:
    integer = int(value)
    if integer < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return integer


def _positive(value: str) -> int:
    integer = _nonnegative(value)
    if integer == 0:
        raise argparse.ArgumentTypeError("must be positive")
    return integer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default=DEFAULT_URL, help="graphANNIS API base URL (default: %(default)s)")
    parser.add_argument("--auth", choices=["auto", "desktop", "none"], default="auto", help="authentication mode (default: auto; also reads ANNIS_TOKEN)")
    parser.add_argument("--desktop-config", type=Path, help="active ANNIS Desktop temporary service TOML; loopback only")
    parser.add_argument("--timeout", type=float, default=120, help="timeout per HTTP request in seconds")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("corpora", help="list accessible corpora")
    annotations = commands.add_parser("annotations", help="list node annotation keys and graph components")
    annotations.add_argument("corpus")
    annotations.add_argument("--values", action="store_true", help="also request all annotation values (may be large)")
    for name in ("count", "query"):
        command = commands.add_parser(name, help="count AQL matches" if name == "count" else "export annotated concordances")
        command.add_argument("--corpus", required=True)
        query = command.add_mutually_exclusive_group(required=True)
        query.add_argument("--aql", help="AQL query; use --query-file to avoid shell quoting issues")
        query.add_argument("--query-file", type=Path, help="read an AQL query from a UTF-8 file")
        command.add_argument("--query-language", choices=["AQL", "AQLQuirksV3"], default="AQL")
        if name == "query":
            command.add_argument("--left", type=_nonnegative, default=5, help="left context in base tokens (default: 5)")
            command.add_argument("--right", type=_nonnegative, default=5, help="right context in base tokens (default: 5)")
            command.add_argument("--limit", type=_nonnegative, default=100, help="maximum exported matches (default: 100); 0 exports ALL")
            command.add_argument("--offset", type=_nonnegative, default=0)
            command.add_argument("--page-size", type=_positive, default=100)
            command.add_argument("--focus", type=_positive, action="append", help="highlight this one-based returned match-node index; repeat for multiple nodes")
            command.add_argument("--format", choices=["csv", "jsonl"], help="output format (inferred from .csv/.jsonl output; otherwise jsonl)")
            command.add_argument("--output", type=Path, help="output file; otherwise write to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        client = AnnisClient(args.url, auth=args.auth, desktop_config=args.desktop_config, timeout=args.timeout)
        if args.command == "corpora":
            corpora = client.corpora()
            print(json.dumps(corpora, ensure_ascii=False, indent=2))
            if not corpora:
                print(f"No accessible corpora (authentication: {client.authentication}). Check corpus access and authentication.", file=sys.stderr)
        elif args.command == "annotations":
            print(json.dumps(client.annotations(args.corpus, list_values=args.values), ensure_ascii=False, indent=2))
        else:
            query = args.query_file.read_text(encoding="utf-8-sig").strip() if args.query_file else args.aql
            if not query.strip():
                raise ValueError("The AQL query is empty")
            if args.command == "count":
                print(json.dumps(client.count(args.corpus, query, query_language=args.query_language), indent=2))
            else:
                format = args.format or ("csv" if args.output and args.output.suffix.lower() == ".csv" else "jsonl")
                records = client.iter_concordances(
                    args.corpus, query, left=args.left, right=args.right,
                    limit=args.limit or None, offset=args.offset, page_size=args.page_size,
                    query_language=args.query_language, focus=args.focus,
                )
                count = export_records(records, args.output, format=format) if args.output else write_records(records, sys.stdout, format=format)
                destination = str(args.output) if args.output else "stdout"
                print(f"Exported {count} matches to {destination} ({client.authentication} authentication).", file=sys.stderr)
        return 0
    except (AnnisError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; an output file is replaced only after successful completion.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
