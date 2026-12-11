import base64
import csv
import hashlib
import hmac
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from annis_query import (
    AnnisClient, AnnisError, concordance_from_graph, desktop_token,
    export_records, match_node_names, parse_graphml, write_records,
)


def edge(source, target, label, annotations=None):
    return {"id": None, "source": source, "target": target, "label": label,
            "component": dict(zip(("type", "layer", "name"), label.split("/", 2))),
            "annotations": annotations or {}}


def fixture():
    # XML/node-name order deliberately differs from textual order.
    return {
        "nodes": {
            "c": {"annis::node_type": "corpus", "language": "English", "period": "old"},
            "c/d": {"annis::node_type": "corpus", "annis::doc": "d", "period": "new", "author": "A & B"},
            "c/d#n1": {"annis::tok": ".", "ptb::pos": ".", "annis::tok-whitespace-after": ""},
            "c/d#n2": {"annis::tok": "cat", "ptb::pos": "N", "annis::tok-whitespace-after": ""},
            "c/d#n10": {"annis::tok": "The", "ptb::pos": "D", "annis::tok-whitespace-after": " "},
            "c/d#np": {"ptb::cat": "NP"},
        },
        "edges": [
            edge("c/d#n10", "c/d#n2", "Ordering/annis/"),
            edge("c/d#n2", "c/d#n1", "Ordering/annis/"),
            edge("c/d#np", "c/d#n10", "Coverage//"),
            edge("c/d#np", "c/d#n2", "Coverage//"),
            edge("c/d#np", "c/d#n2", "Dominance/ptb/", {"ptb::func": "HD"}),
            edge("c/d#np", "c/d", "PartOf/annis/"),
            edge("c/d#n2", "c/d", "PartOf/annis/"),
            edge("c/d", "c", "PartOf/annis/"),
        ], "annotations": {},
    }


def record(graph=None, names=None, focus=None):
    return concordance_from_graph(
        graph or fixture(), names or ["c/d#n2"], corpus="c", query='pos="N"',
        match_id="raw-match-id", number=1, focus=focus,
    )


class GraphTests(unittest.TestCase):
    def test_graphml_namespaces_defaults_empty_values_and_edge_annotations(self):
        graph = parse_graphml('''<graphml xmlns="http://graphml.graphdrawing.org/xmlns">
          <key id="t" for="node" attr.name="annis::tok"/>
          <key id="p" for="node" attr.name="pos"><default>N</default></key>
          <key id="f" for="edge" attr.name="func"/>
          <key id="g" for="graph" attr.name="source"/>
          <graph edgedefault="directed"><data key="g">test</data>
            <node id="x"><data key="t">a &amp; b</data><data key="p"></data></node>
            <node id="y"><data key="t">é</data></node>
            <edge id="e" source="x" target="y" label="Pointing/layer/relation">
              <data key="f">HD</data>
            </edge>
          </graph></graphml>''')
        self.assertEqual(graph["nodes"]["x"], {"annis::tok": "a & b", "pos": ""})
        self.assertEqual(graph["nodes"]["y"]["pos"], "N")
        self.assertEqual(graph["edges"][0]["annotations"], {"func": "HD"})
        self.assertEqual(graph["edges"][0]["component"]["name"], "relation")
        self.assertEqual(graph["annotations"], {"source": "test"})

    def test_order_is_from_edges_and_spacing_is_preserved(self):
        r = record()
        self.assertEqual(r["concordance"], {
            "left": "The", "match": "cat", "right": ".", "marked": "The [[1:cat]].",
        })
        self.assertEqual([t["id"] for t in r["token_runs"][0]], ["c/d#n10", "c/d#n2", "c/d#n1"])
        self.assertFalse(r["warnings"])

    def test_nonterminal_coverage_and_overlapping_query_nodes(self):
        r = record(names=["c/d#np", "c/d#n2"])
        self.assertEqual(r["match_nodes"][0]["token_ids"], ["c/d#n10", "c/d#n2"])
        self.assertEqual(r["token_runs"][0][1]["match_nodes"], [1, 2])
        self.assertEqual(r["concordance"]["match"], "The cat")
        focused = record(names=["c/d#np", "c/d#n2"], focus=[2])
        self.assertEqual(focused["concordance"]["match"], "cat")
        self.assertEqual(focused["token_runs"][0][0]["match_nodes"], [])

    def test_token_annotation_on_segmentation_is_not_a_base_token(self):
        graph = fixture()
        graph["nodes"]["c/d#np"]["annis::tok"] = "The cat"
        r = record(graph, ["c/d#np"])
        self.assertEqual(len(r["token_runs"][0]), 3)
        self.assertEqual(r["concordance"]["match"], "The cat")

    def test_gap_ordering_and_discontinuous_coverage(self):
        graph = fixture()
        graph["edges"] = [e for e in graph["edges"] if e["label"] != "Ordering/annis/"]
        graph["edges"].extend([
            edge("c/d#n10", "c/d#n2", "Ordering/annis/datasource-gap"),
            edge("c/d#n2", "c/d#n1", "Ordering/annis/"),
        ])
        r = record(graph, ["c/d#np"])
        self.assertEqual(r["concordance"]["match"], "The … cat")
        self.assertTrue(r["token_runs"][0][1]["gap_before"])
        self.assertEqual(len(r["token_runs"]), 1)

    def test_gap_edges_are_ignored_when_base_tokens_are_contiguous(self):
        graph = fixture()
        synthetic = [edge("c/d#n10", target, "Ordering/annis/datasource-gap")
                     for target in ("c/d#n1", "c/d#n2")]
        graph["edges"][:0] = synthetic
        r = record(graph)
        self.assertEqual(r["concordance"]["marked"], "The [[1:cat]].")
        self.assertFalse(any(token["gap_before"] for token in r["token_runs"][0]))
        for gap in synthetic:
            self.assertIn(gap, r["graph"]["edges"])

    def test_gap_at_kwic_boundary_is_not_hidden(self):
        graph = fixture()
        graph["edges"][0] = edge("c/d#n10", "c/d#n2", "Ordering/annis/datasource-gap")
        r = record(graph)
        self.assertEqual(r["concordance"]["left"], "The …")

    def test_disconnected_streams_do_not_invent_concordance(self):
        graph = fixture()
        graph["edges"] = [e for e in graph["edges"] if e["label"] != "Ordering/annis/"]
        r = record(graph)
        self.assertIsNone(r["concordance"])
        self.assertEqual(len(r["token_runs"]), 3)
        self.assertTrue(r["warnings"])

    def test_ordering_cycles_and_branches_raise(self):
        for extra in [edge("c/d#n1", "c/d#n10", "Ordering/annis/"),
                      edge("c/d#n10", "c/d#n1", "Ordering/annis/")]:
            with self.subTest(edge=extra):
                graph = fixture()
                graph["edges"].append(extra)
                with self.assertRaises(AnnisError):
                    record(graph)

    def test_metadata_is_inherited_without_losing_scoped_values(self):
        r = record()
        self.assertEqual(r["documents"], ["c/d"])
        self.assertEqual(r["metadata_flat"]["language"], "English")
        self.assertEqual(r["metadata_flat"]["period"], "new")
        self.assertEqual(r["metadata"]["c"]["period"], "old")
        self.assertIn("ptb::func", r["graph"]["edges"][4]["annotations"])

    def test_multiple_document_metadata_is_not_overwritten(self):
        graph = fixture()
        graph["nodes"]["c/d2"] = {"annis::node_type": "corpus", "annis::doc": "d2", "author": "Other"}
        graph["edges"].append(edge("c/d2", "c", "PartOf/annis/"))
        r = record(graph)
        self.assertEqual(r["metadata_flat"]["author"], ["A & B", "Other"])

    def test_invalid_focus_and_missing_nodes_raise(self):
        with self.assertRaises(AnnisError):
            record(focus=[2])
        with self.assertRaises(AnnisError):
            record(names=["missing"])

    def test_metadata_only_match_is_exportable(self):
        graph = {"nodes": {"c": {"annis::node_type": "corpus", "title": "Test"}}, "edges": [], "annotations": {}}
        r = record(graph, ["c"])
        self.assertEqual(r["metadata_flat"]["title"], "Test")
        self.assertEqual(r["concordance"]["match"], "")
        self.assertTrue(r["warnings"])


class ClientTests(unittest.TestCase):
    def test_annotation_prefixes_and_encoded_node_ids(self):
        self.assertEqual(match_node_names("ns::pos::c/d#n%20one cat::c/d#n2 c/d#n3"),
                         ["c/d#n%20one", "c/d#n2", "c/d#n3"])

    def test_pagination_respects_offset_limit_and_partial_last_page(self):
        client = AnnisClient(auth="none")
        with patch.object(client, "_request", side_effect=["c/d#a\nc/d#b\n", "c/d#c\n"]) as request:
            self.assertEqual(list(client.iter_matches("c", "tok", offset=5, limit=3, page_size=2)),
                             ["c/d#a", "c/d#b", "c/d#c"])
            self.assertEqual([call.args[1]["offset"] for call in request.call_args_list], [5, 7])
            self.assertEqual([call.args[1]["limit"] for call in request.call_args_list], [2, 1])
            self.assertTrue(all(call.args[1]["order"] == "Normal" for call in request.call_args_list))

    def test_unlimited_pagination_stops_on_empty_page_and_zero_limit_makes_no_request(self):
        client = AnnisClient(auth="none")
        with patch.object(client, "_request", side_effect=["c/d#a\n", ""]) as request:
            self.assertEqual(list(client.iter_matches("c", "tok", limit=None, page_size=1)), ["c/d#a"])
            self.assertEqual(request.call_count, 2)
        with patch.object(client, "_request") as request:
            self.assertEqual(list(client.iter_matches("c", "tok", limit=0)), [])
            request.assert_not_called()

    def test_corpus_path_is_encoded_and_api_payload_is_json(self):
        client = AnnisClient(auth="none")
        with patch.object(client, "_request", return_value='<graphml><graph/></graphml>') as request:
            client.subgraph("c / é", ["c/d#n1"], left=3, right=7)
            path, body = request.call_args.args
            self.assertEqual(path, "/corpora/c%20%2F%20%C3%A9/subgraph")
            self.assertEqual(body, {"node_ids": ["c/d#n1"], "left": 3, "right": 7})

    def test_hashes_in_aql_values_do_not_name_nodes(self):
        client = AnnisClient(auth="none")
        query = r'tok="WORD#" | tok=/a\/WORD#/'
        with patch.object(client, "subgraph", return_value=fixture()):
            with patch.object(client, "_request", return_value="c/d#n2\n") as request:
                result, = client.iter_concordances("c", query, limit=1)
        self.assertNotIn("name", result["match_nodes"][0])
        self.assertEqual(request.call_count, 1)

    def test_disjunction_uses_the_matching_alternative(self):
        client = AnnisClient(auth="none")
        query = '(tok="The" & (#1 . CAT#tok="cat" | #3 . NOUN#ptb:pos="N"))'
        descriptions = [
            {"alternative": 0, "variable": "1"}, {"alternative": 0, "variable": "CAT"},
            {"alternative": 1, "variable": "3"}, {"alternative": 1, "variable": "NOUN"},
        ]
        markers = [
            {"alternative": 0, "variable": "Term1"}, {"alternative": 0, "variable": "Term4"},
            {"alternative": 1, "variable": "Term1"}, {"alternative": 1, "variable": "Term6"},
        ]
        # Both alternatives match these node IDs, but only the second returns ptb::pos.
        responses = [
            "c/d#n10 ptb::pos::c/d#n2\nc/d#n10 ::c/d#n2\n",
            json.dumps(descriptions),
            json.dumps(markers),
            "annis::node_name::c/d#n10 annis::node_name::c/d#n2 c/d#n10 c/d#n2\n",
            "annis::node_name::c/d#n10 annis::node_name::c/d#n2 c/d#n10 ptb::pos::c/d#n2\n",
        ]
        with patch.object(client, "subgraph", return_value=fixture()):
            with patch.object(client, "_request", side_effect=responses) as request:
                result, malformed = client.iter_concordances("c", query, limit=2)
        self.assertEqual([node.get("name") for node in result["match_nodes"]], [None, "NOUN"])
        self.assertIn('#3 . CAT#tok="cat"', request.call_args_list[-2].args[1]["query"])
        self.assertIn('#3 . NOUN#ptb:pos="N"', request.call_args.args[1]["query"])
        self.assertTrue(all("name" not in node for node in malformed["match_nodes"]))
        self.assertIn("Could not map AQL node names to this match tuple.", malformed["warnings"])

    def test_desktop_auth_cannot_be_sent_to_remote_host(self):
        with self.assertRaises(AnnisError):
            AnnisClient("https://example.org/v1", desktop_config="secret.toml")

    def test_none_auth_ignores_environment_token(self):
        with patch.dict("os.environ", {"ANNIS_TOKEN": "a-secret"}):
            self.assertEqual(AnnisClient(auth="none").authentication, "anonymous")

    def test_desktop_token_signature_and_claims_for_both_generated_toml_forms(self):
        for content in [
            "auth.token_verification.type = 'HS256'\nauth.token_verification.secret = 'testsecret'\n",
            '[auth.token_verification]\ntype = "HS256"\nsecret = "testsecret"\n',
        ]:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "desktop.toml"
                path.write_text(content, encoding="utf-8")
                token = desktop_token(path)
            header, payload, signature = token.split(".")
            decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
            claims = json.loads(decode(payload))
            self.assertEqual(claims["sub"], "desktop")
            self.assertEqual(claims["https://corpus-tools.org/annis/roles"], ["admin"])
            self.assertEqual(claims["exp"] - claims["iat"], 300)
            self.assertEqual(decode(signature), hmac.new(b"testsecret", (header + "." + payload).encode(), hashlib.sha256).digest())


class ExportTests(unittest.TestCase):
    def test_named_query_nodes_are_exported_in_both_formats(self):
        client = AnnisClient(auth="none")
        query = 'ptb:cat="NP" & ABSENT#node? & WORD#tok=/ca[dt]/ & #1 > #WORD & #WORD !> #ABSENT'
        descriptions = [
            {"alternative": 0, "variable": "1", "optional": False},
            {"alternative": 0, "variable": "ABSENT", "optional": True},
            {"alternative": 0, "variable": "WORD", "optional": False},
        ]
        graph = fixture()
        graph["nodes"]["c/d#n2"]["name"] = "annotation value"
        hit = "ptb::cat::c/d#np c/d#n2\n"
        with patch.object(client, "subgraph", return_value=graph):
            with patch.object(client, "_request", side_effect=[hit, json.dumps(descriptions), hit]) as request:
                records = list(client.iter_concordances("c", query, limit=2, page_size=1, focus=[1]))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(len(records), 2)

        stream = io.StringIO(newline="")
        write_records(records, stream, format="csv")
        stream.seek(0)
        reader = csv.DictReader(stream)
        self.assertNotIn("node1_name", reader.fieldnames)
        name_position = reader.fieldnames.index("node2_name")
        self.assertEqual(reader.fieldnames[name_position + 1], "node2.annis::tok")
        for row in reader:
            self.assertEqual(row["node2_name"], "WORD")
            self.assertEqual(row["node2.name"], "annotation value")
            self.assertEqual(json.loads(row["matched_nodes_json"])[1]["name"], "WORD")

        stream = io.StringIO()
        write_records(records, stream, format="jsonl")
        for line in stream.getvalue().splitlines():
            unnamed, named = json.loads(line)["match_nodes"]
            self.assertNotIn("name", unnamed)
            self.assertEqual(named["name"], "WORD")
            self.assertEqual(named["annotations"]["annis::tok"], "cat")

    def test_csv_includes_fields_first_seen_in_later_results_and_keeps_full_graph(self):
        first = record()
        second = record()
        second["metadata_flat"]["late_field"] = "žluťoučký, quoted \"text\"\nnext line"
        second["match_nodes"][0]["annotations"]["later_annotation"] = "new"
        stream = io.StringIO(newline="")
        self.assertEqual(write_records(iter([first, second]), stream, format="csv"), 2)
        stream.seek(0)
        rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["meta.late_field"], "")
        self.assertEqual(rows[1]["meta.late_field"], second["metadata_flat"]["late_field"])
        self.assertEqual(rows[1]["node1.later_annotation"], "new")
        self.assertEqual(json.loads(rows[0]["graph_json"]), first["graph"])

    def test_jsonl_roundtrips_complete_record(self):
        stream = io.StringIO()
        r = record()
        self.assertEqual(write_records([r], stream), 1)
        self.assertEqual(json.loads(stream.getvalue()), r)

    def test_failed_export_preserves_existing_output_and_removes_temporary(self):
        def failed_records():
            yield record()
            raise AnnisError("request failed")

        for format in ("csv", "jsonl"):
            with self.subTest(format=format), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "existing"
                output.write_text("keep this", encoding="utf-8")
                with self.assertRaises(AnnisError):
                    export_records(failed_records(), output, format=format)
                self.assertEqual(output.read_text(), "keep this")
                self.assertEqual(list(Path(directory).iterdir()), [output])

    def test_empty_csv_still_has_header(self):
        stream = io.StringIO()
        self.assertEqual(write_records([], stream, format="csv"), 0)
        self.assertIn("match_id", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
