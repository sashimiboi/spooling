import json
from spooling.architecture import ArchGraph, Node, Edge, to_dot, diff_versions, save_version, get_version, list_versions, diff_project, export_graph


def sample_graph(name="proj"):
    return ArchGraph(
        project=name,
        provider="aws",
        nodes=[
            Node(id="api", label="API", kind="service", provider="aws", resource_type="aws.lambda.Function"),
            Node(id="db", label="DB", kind="database", provider="aws", resource_type="aws.rds.Instance"),
            Node(id="user", label="User", kind="user", provider="generic"),
        ],
        edges=[
            Edge(source="user", target="api", label="https"),
            Edge(source="api", target="db", label="sql", kind="data"),
        ],
    )


def test_to_dot_contains_nodes_and_edges():
    dot = to_dot(sample_graph())
    assert "digraph Architecture" in dot
    assert '"api"' in dot
    assert '"user" -> "api"' in dot
    assert "cluster_" not in dot  # no clusters


def test_diff_versions_detects_changes():
    a = sample_graph().to_dict()
    b = sample_graph().to_dict()
    b["nodes"].append({"id": "cache", "label": "Cache", "kind": "cache", "provider": "aws", "resource_type": "aws.elasticache.Redis", "cluster": "", "meta": {}})
    b["edges"].append({"source": "api", "target": "cache", "label": "get", "kind": "", "meta": {}})
    d = diff_versions(a, b)
    assert d["summary"]["added_nodes"] == 1
    assert d["summary"]["added_edges"] == 1
    assert d["summary"]["removed_nodes"] == 0


def test_save_get_list_diff_roundtrip(monkeypatch, tmp_path):
    # isolate DB
    import spooling.config as cfg
    import spooling.db as db
    monkeypatch.setattr(cfg, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.get_connection().close()

    g = sample_graph("myproj")
    v1 = save_version(g, source="manual", note="v1")
    assert v1["project"] == "myproj"
    g2 = sample_graph("myproj")
    g2.nodes.append(Node(id="q", label="Queue", kind="queue", provider="aws"))
    g2.edges.append(Edge(source="api", target="q", label="enqueue", kind="async"))
    v2 = save_version(g2, source="session", session_id="ses_123", note="added queue")

    latest = get_version(project="myproj")
    assert latest["id"] == v2["id"]
    assert latest["graph"]["project"] == "myproj"

    vers = list_versions(project="myproj")
    assert [v["id"] for v in vers] == [v2["id"], v1["id"]]

    d = diff_project("myproj")
    assert d["summary"]["added_nodes"] == 1
    assert d["new_version"] == v2["id"]


def test_export_dot(tmp_path, monkeypatch):
    import spooling.config as cfg
    import spooling.db as db
    monkeypatch.setattr(cfg, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.get_connection().close()
    out = tmp_path / "arch.dot"
    p = export_graph(sample_graph(), out, fmt="dot")
    assert p.exists()
    content = p.read_text()
    assert "digraph Architecture" in content
