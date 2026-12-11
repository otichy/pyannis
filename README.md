# ANNIS AQL concordance client

A dependency-free Python 3.10+ client for the graphANNIS REST API. It queries
your running ANNIS instance and exports concordances, metadata, and the complete
annotation graph returned for each context window. It does not modify corpora.

## Quick start

Keep ANNIS Desktop running. From this directory in PowerShell:

```powershell
python .\annis_query.py corpora
python .\annis_query.py annotations pceec
python .\annis_query.py count --corpus pceec --query-file .\queries\wherefore.aql
python .\annis_query.py query --corpus pceec --query-file .\queries\wherefore.aql --output .\exports\wherefore.csv
```

No installation or `pip install` is needed. The default API URL is
`http://localhost:5711/v1`; port 5712 is the web interface.

The last command exports up to 100 matches with five base tokens of context on
each side. To export every match, use `--limit 0`:

```powershell
python .\annis_query.py query --corpus pceec --query-file .\queries\wherefore.aql --left 10 --right 10 --limit 0 --output .\exports\wherefore.jsonl
```

The extension `.csv` selects CSV; other extensions default to JSON Lines.
You can explicitly select `--format csv` or `--format jsonl`. Omitting
`--output` writes data to standard output; progress and errors go to stderr.
File exports replace the destination only after successful completion. A failed
or interrupted export leaves any existing destination intact.

The query file contains ordinary AQL:

```aql
tok="wherefore"
```

Inline queries are also supported:

```powershell
python .\annis_query.py count --corpus pceec --aql 'tok=/wherefore/'
```

Windows PowerShell 5 can remove embedded double quotes when passing arguments to
native programs. Use `--query-file` for queries containing quoted strings, or
call the Python API directly. The original search query is sent unchanged.
UTF-8 query files may have a BOM.

## Python and notebooks

Run from this directory, or put `annis_query.py` on your Python import path:

```python
from annis_query import AnnisClient, export_records

client = AnnisClient()
print(client.corpora())
print(client.count("pceec", 'tok="wherefore"'))

# Iteration fetches one result graph at a time.
for hit in client.iter_concordances("pceec", 'tok="wherefore"', limit=3):
    print(hit["concordance"]["marked"])
    print(hit["metadata_flat"].get("l_date"))
    print(hit["match_nodes"][0]["annotations"].get("ptb::pos"))

# In Python, limit=None exports all; limit=0 yields zero results.
# The CLI uses --limit 0 as its shorthand for all results.
hits = client.iter_concordances("pceec", 'tok="wherefore"', limit=None)
export_records(hits, "exports/wherefore.jsonl")

# Get a fresh iterator for a second export: iterators are consumed once.
hits = client.iter_concordances("pceec", 'tok="wherefore"', limit=None)
export_records(hits, "exports/wherefore.csv", format="csv")
```

`AnnisClient` also exposes `annotations()`, `iter_matches()` for raw match
identifiers, and `subgraph()` for parsed graphs. `iter_concordances()` accepts
`left`, `right`, `limit`, `offset`, `page_size`, `query_language`, and `focus`.
Use one corpus per call; loop over corpus names to query multiple corpora.

## Syntax queries and highlights

An example phrase query is included in `queries/noun_phrase.aql`. A two-node
example in `queries/clause_with_wherefore.aql` is:

```aql
ptb:cat="IP-MAT" & tok="wherefore" & #1 >* #2
```

Prefix a query node with a name and `#`, as in `LOVE#tok=/lo[uv]e/`, to
include that name in the export. If several AQL alternatives return the same
match tuple, the export uses the names from the first matching alternative.

By default, every returned match node contributes to the highlighted tokens.
For this example, that highlights the entire clause. Use `--focus 2` to highlight
only the word while retaining the clause node and its annotations:

```powershell
python .\annis_query.py query --corpus pceec --query-file .\queries\clause_with_wherefore.aql --focus 2 --limit 2 --output .\exports\clause_with_wherefore.jsonl
```

In Python, use `focus=[2]`. Multiple `--focus` options select multiple nodes.
Indices refer to the one-based positions in each returned match tuple.
Context is requested for all matched nodes; focusing changes highlights, so an
enclosing clause can still make the retrieved context broad.

Marked concordances use `[[1:wherefore]]`. A token belonging to two selected
query nodes is marked `[[1,2:word]]`. Tokens are ordered using the base-token
Ordering edges, never by sorting node names. Coverage edges determine which
tokens belong to matched syntactic or span nodes. Noncontiguous retrieved windows
are joined using graphANNIS's `datasource-gap` edges and displayed with `…`.

The `match` column includes any intervening context between the first and last
highlighted tokens. Use `concordance` or `token_runs[*][*].match_nodes` to
distinguish matched tokens from intervening context.

## Output contents

Each JSONL line is a complete match record:

| Field | Contents |
| --- | --- |
| `number`, `corpus`, `query`, `match_id` | Query provenance and raw API match tuple |
| `documents` | Document node identifiers with an `annis::doc` annotation |
| `concordance` | `left`, `match`, `right`, and highlighted `marked` text |
| `match_nodes` | Matched node IDs, annotations, covered token IDs, and a `name` field for explicitly named query nodes |
| `token_runs` | Ordered tokens, all token annotations, highlight indices, and gap markers |
| `metadata` | All returned corpus/document annotations, keyed by their node IDs |
| `metadata_flat` | Inherited metadata suitable for tabular export |
| `graph` | Every returned node, edge, component label, and annotation |
| `warnings` | Conditions affecting concordance interpretation |

Metadata inheritance follows `PartOf` edges: document values override inherited
corpus values. The original values remain in `metadata`. Where multiple document
scopes disagree, the flattened value is a list rather than an arbitrary choice.

CSV includes `left`, `match`, `right`, and `concordance`, plus:

- `meta.l_date`, `meta.a_name`, etc.: automatically discovered metadata columns.
- `node1.ptb::pos`, `node1.ptb::cat`, etc.: all annotations on each matched node.
- `node1_name` holds the AQL name of the first matched node and appears next to
  its annotation columns. An unnamed node leaves the corresponding cell empty
  if another match uses that column.
- `metadata_json`, `matched_nodes_json`, `token_runs_json`, `graph_json`, and
  `warnings_json`: structured JSON cells preserving the richer result.

CSV columns include annotation keys first seen in later matches. Records are
spooled to a temporary file while the column set is collected, keeping memory
usage bounded by individual results. CSV files use UTF-8 with a BOM for Excel;
JSONL uses UTF-8 without a BOM. Prefer JSONL for graph processing or large
syntactic results: spreadsheet applications have cell-length limits.

PCEEC's empty categories, trace tokens, and supplied spacing are preserved.
For example, `0` and `*T*-3` are corpus tokens, not exporter artifacts. They count
towards the requested base-token context. No normalization or filtering is
applied. The underlying token annotations retain whitespace even where the
display fields trim leading/trailing whitespace.

## Authentication and other instances

The default `--auth auto` / `AnnisClient(auth="auto")`:

1. Uses `ANNIS_TOKEN` if set (or `token=` passed to `AnnisClient`).
2. Otherwise, on Windows and for a loopback URL, finds the graphANNIS process
   listening on the requested port and reads its active ANNIS Desktop temporary
   service configuration. It uses the same `desktop` identity and role as the
   desktop frontend, with a newly signed, five-minute token per request.
3. Otherwise sends anonymous requests.

Credentials are not printed or saved in exports. Desktop configuration discovery
uses the running backend, not stale files in the temporary directory. A new
client/CLI invocation discovers the new configuration after ANNIS restarts.
Automatic discovery does not support non-Windows platforms; pass the current
desktop configuration explicitly in that case.

Global options must precede the command:

```powershell
python .\annis_query.py --url http://localhost:5711/v1 --auth desktop corpora
python .\annis_query.py --auth none corpora
python .\annis_query.py --desktop-config 'C:\path\to\annis-service-config-desktop-current.toml' corpora
```

Desktop authentication is restricted to loopback addresses. For another server,
provide its normal bearer token through `ANNIS_TOKEN` or `AnnisClient(token=...)`:

```powershell
$env:ANNIS_TOKEN = 'your-token'
python .\annis_query.py --url https://your-server.example/v1 corpora
```

HTTP redirects are rejected so authentication headers are not forwarded to
another endpoint. `--auth none` ignores `ANNIS_TOKEN`. `--auth desktop` requires
desktop authentication or an explicitly supplied bearer token to be available.
An anonymous empty corpus list can mean access is missing, not that no corpora
are installed.

## Scope and limitations

- The graph contains annotations within the requested context and its covering
  nodes, plus corpus/document metadata. It is not a whole-document or
  whole-corpus export; edges to nodes outside the returned graph are unavailable.
- Context is measured in base tokens. Selecting alternative segmentations is
  not implemented in this version.
- Independent token streams without connecting Ordering/gap edges are retained
  in `token_runs`, with `concordance: null` and a warning. Their relative order is
  not guessed. Metadata-only matches have empty concordance text and a warning.
- Contradictory/cyclic base ordering raises an error instead of exporting an
  unreliable sequence.
- This implementation retrieves one context graph per match, sequentially.
  `--page-size` batches match discovery only. The default export limit is 100;
  large queries can take time and produce large graph exports.
- AQL support and query timeouts are determined by the running graphANNIS
  version. `--query-language AQLQuirksV3` is available for its compatibility mode.
  `--timeout` changes the HTTP timeout per request, not the server query timeout.
- Long exports assume corpus contents stay unchanged during pagination.
- There is no Annimate database access or application automation. ANNIS retains
  ownership of its database and serves results over HTTP.

## Validation

Run the offline tests:

```powershell
python -m unittest discover -s tests -v
```

The initial implementation was checked on 2026-11-27 against ANNIS Desktop
4.15.1 at the default local ports:

- Automatic desktop authentication listed `GUM`, `pceec`, `ppceme`, `ppcmbe2`,
  `ppcme2`, and `ycoe`.
- `tok="wherefore"` returned 61 matches across 51 documents.
- All 61 matches were exported with pagination to `exports/wherefore.csv`.
- The two-node clause query exported successfully with `focus=[2]`.

The generated files are local examples; counts depend on your corpus version.

## Upstream references

- [graphANNIS REST API specification](https://github.com/korpling/graphANNIS/blob/main/webservice/src/openapi.yml)
- [ANNIS Desktop authentication](https://github.com/korpling/ANNIS/blob/main/src/main/java/org/corpus_tools/annis/gui/ServiceStarterDesktop.java)
- [graphANNIS match identifier parsing](https://github.com/korpling/graphANNIS/blob/main/graphannis/src/annis/util/mod.rs)
- [graphANNIS context and gap ordering](https://github.com/korpling/graphANNIS/blob/main/graphannis/src/annis/db/corpusstorage.rs)
