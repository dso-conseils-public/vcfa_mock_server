import json

from app.source_profiles import enrich
from scripts.profile_source_shapes import FILES, profile, rows


def test_source_profiling_discards_values_and_unapproved_keys(tmp_path):
    roots = {source: tmp_path / source for source in FILES}
    for source, groups in FILES.items():
        for filenames in groups.values():
            for name in filenames:
                path = roots[source] / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps([{"id": "private-value", "name": "another-private-value",
                                 "private-client-key": "private-value"}]),
                    encoding="utf-8",
                )
    result = profile(roots, 5)
    encoded = json.dumps(result)
    assert "private-value" not in encoded
    assert "private-client-key" not in encoded
    assert result["deployments"]["api_export"]["fields"]["name"] == ["string"]


def test_streams_json_lines_and_array(tmp_path):
    for name, content in (
        ("rows.jsonl", '{"id": "one"}\n{"id": "two"}\n'),
        ("rows.json", '[{"id": "one"}, {"id": "two"}]'),
    ):
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        assert [row["id"] for row in rows(path, 2)] == ["one", "two"]


def test_streams_across_chunk_boundaries(tmp_path):
    path = tmp_path / "large.jsonl"
    expected = [{"id": str(index), "name": "x" * 1000} for index in range(150)]
    path.write_text("\n".join(json.dumps(item) for item in expected), encoding="utf-8")
    assert list(rows(path, None)) == expected


def test_generated_examples_use_observed_fields_with_synthetic_values():
    deployment = enrich("deployments", {})
    assert deployment["blueprintVersion"] == "1.0"
    assert deployment["description"] == "Synthetic deployment"
