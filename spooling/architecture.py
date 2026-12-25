"""Architecture graph: canonical model, DOT/render, versioning, and diff.

Source of truth is a normalized graph (JSON) per project, versioned and
optionally linked to a session/commit. Render/export is a projection:
  - dot  (always available, pure generation)
  - svg/png/jpg (via `diagrams` if installed, else `dot` binary from Graphviz)

Providers are normalized (aws|azure|gcp|oci|k8s|saas|generic) so the same
model can be remapped across clouds ("choice").
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from spooling.db import get_connection

PROVIDERS = {"aws", "azure", "gcp", "oci", "k8s", "saas", "generic"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str = "arch") -> str:
    return f"{prefix}_{uuid4().hex[:16]}"


def _norm_provider(p: Optional[str]) -> str:
    if not p:
        return "generic"
    p = p.lower().strip()
    aliases = {
        "amazon": "aws", "amazonwebservices": "aws",
        "microsoft": "azure", "az": "azure",
        "google": "gcp", "googlecloud": "gcp",
        "oracle": "oci", "oraclecloud": "oci",
        "kubernetes": "k8s",
    }
    p = aliases.get(p, p)
    return p if p in PROVIDERS else "generic"


@dataclass
class Node:
    id: str
    label: str
    kind: str = "service"          # service|database|queue|cache|gateway|user|storage|function|network|group
    provider: str = "generic"      # aws|azure|gcp|oci|k8s|saas|generic
    resource_type: str = ""        # e.g. aws.lambda.Function, gcp.compute.Run
    cluster: str = ""              # logical group/cluster name
    meta: dict[str, Any] = field(default_factory=dict)

    def normalize(self) -> "Node":
        self.provider = _norm_provider(self.provider)
        self.id = str(self.id)
        self.label = str(self.label or self.id)
        self.kind = str(self.kind or "service")
        return self


@dataclass
class Edge:
    source: str
    target: str
    label: str = ""
    kind: str = ""                 # sync|async|data|deploys|depends_on
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ArchGraph:
    project: str
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    provider: str = "generic"      # primary provider hint
    meta: dict[str, Any] = field(default_factory=dict)

    def normalize(self) -> "ArchGraph":
        self.provider = _norm_provider(self.provider)
        self.nodes = [n.normalize() if isinstance(n, Node) else Node(**n).normalize() for n in self.nodes]
        norm_edges = []
        for e in self.edges:
            e = e if isinstance(e, Edge) else Edge(**e)
            norm_edges.append(Edge(str(e.source), str(e.target), str(e.label or ""), str(e.kind or ""), dict(e.meta or {})))
        self.edges = norm_edges
        # drop edges referencing unknown nodes
        ids = {n.id for n in self.nodes}
        self.edges = [e for e in self.edges if e.source in ids and e.target in ids]
        return self

    def to_dict(self) -> dict:
        return {
            "project": self.project,
            "provider": self.provider,
            "nodes": [asdict(n) for n in self.nodes],
            "edges": [asdict(e) for e in self.edges],
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ArchGraph":
        return cls(
            project=d.get("project") or d.get("name") or "unknown",
            provider=d.get("provider", "generic"),
            nodes=[Node(**n) for n in d.get("nodes", [])],
            edges=[Edge(**e) for e in d.get("edges", [])],
            meta=d.get("meta") or {},
        ).normalize()


# ---------------------------------------------------------------------------
# DOT generation (no external deps)
# ---------------------------------------------------------------------------

_KIND_SHAPES = {
    "database": "cylinder",
    "queue": "cds",
    "cache": "box3d",
    "gateway": "hexagon",
    "user": "ellipse",
    "storage": "folder",
    "function": "component",
    "network": "diamond",
    "service": "box",
    "group": "box",
}

_PROVIDER_COLORS = {
    "aws": "#FF9900",
    "azure": "#0078D4",
    "gcp": "#4285F4",
    "oci": "#C74634",
    "k8s": "#326CE5",
    "saas": "#6B7280",
    "generic": "#4B5563",
}


def _esc(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def to_dot(graph: ArchGraph, title: Optional[str] = None) -> str:
    g = ArchGraph.from_dict(graph.to_dict())  # normalized copy
    lines = [
        "digraph Architecture {",
        "  rankdir=LR;",
        "  compound=true;",
        '  graph [fontname="Helvetica", fontsize=12, labelloc=t, labeljust=l, pad="0.4"];',
        '  node  [fontname="Helvetica", fontsize=10, style="rounded,filled", fillcolor="#F9FAFB"];',
        '  edge  [fontname="Helvetica", fontsize=9, color="#6B7280"];',
    ]
    label = title or f"{g.project} ({g.provider})"
    lines.append(f'  label="{_esc(label)}";')

    # group by cluster
    clusters: dict[str, list[Node]] = {}
    top: list[Node] = []
    for n in g.nodes:
        (clusters.setdefault(n.cluster, []) if n.cluster else top).append(n)

    def emit_node(n: Node, indent: str = "  ") -> None:
        shape = _KIND_SHAPES.get(n.kind, "box")
        color = _PROVIDER_COLORS.get(n.provider, "#4B5563")
        nlabel = n.label
        if n.resource_type:
            nlabel = f"{n.label}\\n<{n.resource_type}>"
        lines.append(
            f'{indent}"{_esc(n.id)}" [label="{_esc(nlabel)}", shape={shape}, color="{color}"];'
        )

    for n in top:
        emit_node(n)

    for i, (cname, cnodes) in enumerate(sorted(clusters.items())):
        lines.append(f'  subgraph "cluster_{i}_{_esc(cname)}" {{')
        lines.append(f'    label="{_esc(cname)}";')
        lines.append('    style="rounded,dashed"; color="#9CA3AF";')
        for n in cnodes:
            emit_node(n, "    ")
        lines.append("  }")

    for e in g.edges:
        attrs = []
        if e.label:
            attrs.append(f'label="{_esc(e.label)}"')
        if e.kind == "async":
            attrs.append('style="dashed"')
        elif e.kind == "data":
            attrs.append('color="#2563EB"')
        attr_s = f" [{', '.join(attrs)}]" if attrs else ""
        lines.append(f'  "{_esc(e.source)}" -> "{_esc(e.target)}"{attr_s};')

    lines.append("}")
    return "\n".join(lines) + "\n"

# ---------------------------------------------------------------------------
# Rendering / export
# ---------------------------------------------------------------------------

def _render_with_diagrams(graph: ArchGraph, out_path: Path, fmt: str) -> bool:
    """Try rendering via mingrammer/diagrams (gives real cloud icons)."""
    try:
        from diagrams import Diagram, Cluster, Edge as DEdge  # type: ignore
        from diagrams import aws as d_aws, azure as d_azure, gcp as d_gcp, oci as d_oci, k8s as d_k8s, generic as d_generic  # type: ignore
    except Exception:
        return False

    fmt = fmt.lower()
    if fmt == "jpg":
        fmt = "png"  # diagrams uses graphviz; we'll convert below if needed
    # diagrams picks format by outformat and writes to filename without ext
    out_base = out_path.with_suffix("")
    # Build a flat mapping of node ids to diagram nodes using generic icons per provider.
    provider_mod = {"aws": d_aws, "azure": d_azure, "gcp": d_gcp, "oci": d_oci, "k8s": d_k8s, "generic": d_generic}
    def pick_node(n: Node):
        mod = provider_mod.get(n.provider, d_generic)
        # best-effort generic per kind
        try:
            if n.kind == "database":
                if n.provider == "aws":
                    return d_aws.database.RDS(n.label)
                if n.provider == "gcp":
                    return d_gcp.database.SQL(n.label)
                if n.provider == "azure":
                    return d_azure.database.SQLDatabases(n.label)
            if n.kind == "function":
                if n.provider == "aws":
                    return d_aws.compute.Lambda(n.label)
                if n.provider == "gcp":
                    return d_gcp.compute.Functions(n.label)
                if n.provider == "azure":
                    return d_azure.compute.FunctionApps(n.label)
            if n.kind == "queue":
                if n.provider == "aws":
                    return d_aws.integration.SQS(n.label)
            if n.kind == "storage":
                if n.provider == "aws":
                    return d_aws.storage.S3(n.label)
                if n.provider == "gcp":
                    return d_gcp.storage.GCS(n.label)
        except Exception:
            pass
        # fallback generic
        mapping = {
            "database": getattr(d_generic, "database", d_generic.compute).SQL if hasattr(getattr(d_generic, "database", object), "SQL") else d_generic.compute.Rack,
            "user": d_generic.os.Ubuntu if False else None,
        }
        # simplest safe fallback
        try:
            return d_generic.compute.Rack(n.label)
        except Exception:
            return None

    g = graph.normalize()
    # diagrams renders on construction; it chdirs-like behavior is avoided by filename.
    try:
        with Diagram(g.project, filename=str(out_base), outformat=fmt, show=False):
            nodes: dict[str, Any] = {}
            clusters: dict[str, list[Node]] = {}
            top: list[Node] = []
            for n in g.nodes:
                (clusters.setdefault(n.cluster, []) if n.cluster else top).append(n)
            for n in top:
                obj = pick_node(n)
                if obj:
                    nodes[n.id] = obj
            for cname, cnodes in clusters.items():
                with Cluster(cname):
                    for n in cnodes:
                        obj = pick_node(n)
                        if obj:
                            nodes[n.id] = obj
            for e in g.edges:
                s, t = nodes.get(e.source), nodes.get(e.target)
                if s and t:
                    if e.label:
                        s >> DEdge(label=e.label) >> t
                    else:
                        s >> t
        return out_path.exists() or out_path.with_suffix("." + fmt).exists()
    except Exception:
        return False


def _render_with_dot(dot_src: str, out_path: Path, fmt: str) -> None:
    dot_bin = shutil.which("dot")
    if not dot_bin:
        raise RuntimeError(
            "Graphviz 'dot' not found. Install graphviz (e.g. `brew install graphviz`) "
            "or `pip install diagrams` for icon rendering."
        )
    fmt = fmt.lower()
    if fmt not in {"svg", "png", "jpg", "jpeg", "pdf", "dot"}:
        raise ValueError(f"unsupported format: {fmt}")
    if fmt == "dot":
        out_path.write_text(dot_src)
        return
    # graphviz uses -Tjpg for jpeg
    gv_fmt = "jpg" if fmt in {"jpg", "jpeg"} else fmt
    proc = subprocess.run(
        [dot_bin, f"-T{gv_fmt}", "-o", str(out_path)],
        input=dot_src.encode(),
        capture_output=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="ignore").strip()
        raise RuntimeError(f"dot render failed: {err}")


def export_graph(graph: ArchGraph, out_path: str | Path, fmt: str = "svg") -> Path:
    """Render graph to out_path in fmt (dot|svg|png|jpg). Returns out_path."""
    g = graph.normalize()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = fmt.lower().lstrip(".")
    if fmt == "jpeg":
        fmt = "jpg"

    # Always able to emit DOT.
    dot_src = to_dot(g)
    if fmt == "dot":
        out_path.write_text(dot_src)
        return out_path

    # Prefer diagrams for rich icons when available; fall back to dot.
    used_diagrams = False
    if fmt in {"png", "jpg", "svg"}:
        used_diagrams = _render_with_diagrams(g, out_path, fmt)

    if not used_diagrams:
        _render_with_dot(dot_src, out_path, fmt)

    # diagrams may emit .png when jpg requested; convert if needed
    if fmt == "jpg" and not out_path.exists():
        png_alt = out_path.with_suffix(".png")
        if png_alt.exists():
            try:
                from PIL import Image  # type: ignore
                Image.open(png_alt).convert("RGB").save(out_path, "JPEG")
                png_alt.unlink(missing_ok=True)
            except Exception:
                # leave the png as-is but report the actual path
                return png_alt
    # diagrams names by base+ext; normalize
    if not out_path.exists():
        alt = out_path.with_suffix("." + fmt)
        if alt.exists():
            return alt
    return out_path

# ---------------------------------------------------------------------------
# Persistence (versioned, session-linked)
# ---------------------------------------------------------------------------

def _ensure_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS architecture_versions (
            id TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            provider TEXT,
            graph_json TEXT NOT NULL,
            dot TEXT,
            source TEXT,              -- manual|iac|session|import
            session_id TEXT,
            commit_sha TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_arch_project ON architecture_versions(project)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_arch_created ON architecture_versions(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_arch_session ON architecture_versions(session_id)")
    conn.commit()


def save_version(
    graph: ArchGraph | dict,
    *,
    source: str = "manual",
    session_id: Optional[str] = None,
    commit_sha: Optional[str] = None,
    note: Optional[str] = None,
) -> dict:
    g = graph if isinstance(graph, ArchGraph) else ArchGraph.from_dict(graph)
    g = g.normalize()
    dot = to_dot(g)
    vid = _new_id("arch")
    created_at = _now()
    conn = get_connection()
    try:
        _ensure_tables(conn)
        conn.execute(
            """INSERT INTO architecture_versions
               (id, project, provider, graph_json, dot, source, session_id, commit_sha, note, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (vid, g.project, g.provider, json.dumps(g.to_dict()), dot, source, session_id, commit_sha, note, created_at),
        )
        conn.commit()
    finally:
        conn.close()
    return {"id": vid, "project": g.project, "provider": g.provider, "source": source,
            "session_id": session_id, "commit_sha": commit_sha, "created_at": created_at,
            "node_count": len(g.nodes), "edge_count": len(g.edges)}


def list_versions(project: Optional[str] = None, limit: int = 20) -> list[dict]:
    conn = get_connection()
    try:
        _ensure_tables(conn)
        if project:
            rows = conn.execute(
                """SELECT id, project, provider, source, session_id, commit_sha, note, created_at
                   FROM architecture_versions WHERE project = ? ORDER BY created_at DESC, id DESC LIMIT ?""",
                (project, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT id, project, provider, source, session_id, commit_sha, note, created_at
                   FROM architecture_versions ORDER BY created_at DESC, id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_version(version_id: Optional[str] = None, project: Optional[str] = None) -> Optional[dict]:
    """Fetch a version by id, or latest for a project."""
    conn = get_connection()
    try:
        _ensure_tables(conn)
        if version_id:
            row = conn.execute("SELECT * FROM architecture_versions WHERE id = ?", (version_id,)).fetchone()
            if not row:
                # prefix match
                row = conn.execute(
                    "SELECT * FROM architecture_versions WHERE id LIKE ? ORDER BY created_at DESC, id DESC LIMIT 1",
                    (version_id + "%",),
                ).fetchone()
        elif project:
            row = conn.execute(
                "SELECT * FROM architecture_versions WHERE project = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (project,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM architecture_versions ORDER BY created_at DESC, id DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["graph"] = json.loads(d.pop("graph_json"))
        return d
    finally:
        conn.close()


def diff_versions(old: dict, new: dict) -> dict:
    """Structural diff between two graph dicts (or version records containing 'graph')."""
    og = old["graph"] if "graph" in old else old
    ng = new["graph"] if "graph" in new else new
    o_nodes = {n["id"]: n for n in og.get("nodes", [])}
    n_nodes = {n["id"]: n for n in ng.get("nodes", [])}
    o_edges = {(e["source"], e["target"], e.get("label", "")): e for e in og.get("edges", [])}
    n_edges = {(e["source"], e["target"], e.get("label", "")): e for e in ng.get("edges", [])}

    added_nodes = [n_nodes[k] for k in n_nodes.keys() - o_nodes.keys()]
    removed_nodes = [o_nodes[k] for k in o_nodes.keys() - n_nodes.keys()]
    changed_nodes = []
    for k in n_nodes.keys() & o_nodes.keys():
        if n_nodes[k] != o_nodes[k]:
            changed_nodes.append({"id": k, "before": o_nodes[k], "after": n_nodes[k]})

    added_edges = [n_edges[k] for k in n_edges.keys() - o_edges.keys()]
    removed_edges = [o_edges[k] for k in o_edges.keys() - n_edges.keys()]

    return {
        "added_nodes": added_nodes,
        "removed_nodes": removed_nodes,
        "changed_nodes": changed_nodes,
        "added_edges": added_edges,
        "removed_edges": removed_edges,
        "summary": {
            "added_nodes": len(added_nodes),
            "removed_nodes": len(removed_nodes),
            "changed_nodes": len(changed_nodes),
            "added_edges": len(added_edges),
            "removed_edges": len(removed_edges),
        },
    }


def diff_project(project: str, since_version: Optional[str] = None) -> dict:
    """Diff latest vs previous (or since a specific version id) for a project."""
    conn = get_connection()
    try:
        _ensure_tables(conn)
        rows = conn.execute(
            "SELECT * FROM architecture_versions WHERE project = ? ORDER BY created_at DESC, id DESC LIMIT 50",
            (project,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return {"error": f"no architecture versions for project: {project}"}
    versions = []
    for r in rows:
        d = dict(r); d["graph"] = json.loads(d.pop("graph_json")); versions.append(d)
    latest = versions[0]
    if since_version:
        old = next((v for v in versions if v["id"] == since_version or v["id"].startswith(since_version)), None)
        if not old:
            return {"error": f"version not found: {since_version}"}
    else:
        if len(versions) < 2:
            return {"error": "only one version exists; nothing to diff against", "latest": {"id": latest["id"]}}
        old = versions[1]
    d = diff_versions(old, latest)
    d["old_version"] = old["id"]
    d["new_version"] = latest["id"]
    d["project"] = project
    return d
