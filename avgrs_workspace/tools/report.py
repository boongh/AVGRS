"""Offline self-contained HTML + inline SVG status report generator for AVGRS v0.4."""

from __future__ import annotations

import argparse
import html
import json
import math
import sys
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import load_config, resolve_path, resolve_workspace_root
from tools.db_cli import init_db, list_all_edges, list_all_literature, list_experiments

ACTIVE_STATUSES = {"PROPOSED", "IN_PROGRESS", "IMPL_READY", "QUEUED", "RUNNING"}

STATUS_COLORS: dict[str, str] = {
    "PROPOSED": "#38bdf8",
    "IN_PROGRESS": "#60a5fa",
    "IMPL_READY": "#34d399",
    "IMPL_FAILED": "#f87171",
    "QUEUED": "#fbbf24",
    "RUNNING": "#a78bfa",
    "COMPLETED": "#10b981",
    "ABORTED": "#fb923c",
    "FAILED": "#ef4444",
}


def _finite_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _truncate_label(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def _format_score(score: float) -> str:
    if abs(score) >= 1e6 or (0.0 < abs(score) < 1e-4):
        return f"{score:.4g}"
    return f"{score:.4f}"


def _render_score_chart_svg(experiments: list[dict[str, Any]]) -> str:
    scored: list[tuple[dict[str, Any], float]] = []
    for exp in experiments:
        val = _finite_float(exp.get("primary_score"))
        if val is not None:
            scored.append((exp, val))
    scored.sort(key=lambda item: item[1], reverse=True)
    scored = scored[:12]

    if not scored:
        return (
            '<svg viewBox="0 0 680 120" width="100%" height="120" role="img" '
            'aria-label="Score chart empty state">'
            '<rect x="1" y="1" width="678" height="118" rx="8" fill="#0f172a" stroke="#1e293b"/>'
            '<text x="340" y="65" text-anchor="middle" fill="#94a3b8" '
            'font-family="monospace" font-size="13">'
            "No benchmark-scored experiments recorded yet."
            "</text></svg>"
        )

    width = 720
    bar_h = 26
    gap = 10
    pad_top = 24
    pad_left = 140
    pad_right = 92
    height = pad_top + len(scored) * (bar_h + gap) + 18
    plot_w = width - pad_left - pad_right

    scores_only = [s for _, s in scored]
    min_score = min(scores_only)
    max_score = max(scores_only)
    has_negative = min_score < 0.0

    parts = [
        (
            f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
            'role="img" aria-label="Experiment primary score bar chart">'
        ),
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="8" fill="#0f172a" stroke="#1e293b"/>',
    ]

    if has_negative:
        min_bound = min(min_score, 0.0)
        max_bound = max(max_score, 0.0)
        span = max(max_bound - min_bound, 1e-9)
        zero_x = pad_left + ((-min_bound) / span) * plot_w
        parts.append(
            f'<line x1="{zero_x:.1f}" y1="{pad_top - 6}" x2="{zero_x:.1f}" '
            f'y2="{height - 12}" stroke="#475569" stroke-width="1" stroke-dasharray="3,3"/>'
        )
    else:
        max_val = max(max_score, 1.0)
        span = max_val
        zero_x = float(pad_left)

    for idx, (exp, score) in enumerate(scored):
        y = pad_top + idx * (bar_h + gap)
        if has_negative:
            if score >= 0.0:
                max_avail = max(2.0, pad_left + plot_w - zero_x)
                bar_w = min(max(2.0, (score / span) * plot_w), max_avail)
                bar_x = min(zero_x, pad_left + plot_w - bar_w)
                val_x = bar_x + bar_w + 8.0
            else:
                max_avail = max(2.0, zero_x - pad_left)
                bar_w = min(max(2.0, (abs(score) / span) * plot_w), max_avail)
                bar_x = max(float(pad_left), zero_x - bar_w)
                val_x = zero_x + 8.0
        else:
            bar_x = float(pad_left)
            bar_w = min(max(2.0, (score / span) * plot_w), float(plot_w))
            val_x = bar_x + bar_w + 8.0

        color = STATUS_COLORS.get(str(exp["status"]), "#38bdf8")
        full_id = str(exp["exp_id"])
        disp_id = _truncate_label(full_id, 16)
        parts.append(
            f'<text x="{pad_left - 10}" y="{y + 17}" text-anchor="end" '
            'fill="#e2e8f0" font-family="monospace" font-size="12">'
            f"<title>{html.escape(full_id)}</title>{html.escape(disp_id)}</text>"
        )
        parts.append(
            f'<rect x="{bar_x:.1f}" y="{y}" width="{bar_w:.1f}" height="{bar_h}" '
            f'rx="4" fill="{color}" fill-opacity="0.85">'
            f"<title>{html.escape(full_id)}: {score:.4f}</title></rect>"
        )
        parts.append(
            f'<text x="{val_x:.1f}" y="{y + 17}" '
            'fill="#cbd5e1" font-family="monospace" font-size="12">'
            f"{_format_score(score)}</text>"
        )
    parts.append("</svg>")
    return "\n".join(parts)


def _render_lineage_dag_svg(
    experiments: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> str:
    if not experiments:
        return (
            '<svg viewBox="0 0 680 120" width="100%" height="120" role="img" '
            'aria-label="Experiment lineage DAG empty state">'
            '<rect x="1" y="1" width="678" height="118" rx="8" fill="#0f172a" stroke="#1e293b"/>'
            '<text x="340" y="65" text-anchor="middle" fill="#94a3b8" '
            'font-family="monospace" font-size="13">'
            "No experiments in lineage graph yet."
            "</text></svg>"
        )

    exp_map = {str(e["exp_id"]): e for e in experiments}
    sorted_eids = sorted(exp_map)
    raw_adj: dict[str, list[str]] = {eid: [] for eid in exp_map}
    raw_indegree: dict[str, int] = {eid: 0 for eid in exp_map}
    seen_pairs: set[tuple[str, str]] = set()
    for edge in edges:
        src = str(edge["src_exp_id"])
        dst = str(edge["dst_exp_id"])
        if src in exp_map and dst in exp_map and src != dst and (src, dst) not in seen_pairs:
            seen_pairs.add((src, dst))
            raw_adj[src].append(dst)
            raw_indegree[dst] += 1
    for targets in raw_adj.values():
        targets.sort()

    # Break cycles via 3-color DFS so layering operates on a guaranteed DAG.
    # Start from indegree-0 roots first, then any remaining nodes in cycle components.
    dag_adj: dict[str, list[str]] = {eid: [] for eid in exp_map}
    dag_indegree: dict[str, int] = {eid: 0 for eid in exp_map}
    color_state: dict[str, int] = {eid: 0 for eid in exp_map}  # 0=unvisited, 1=visiting, 2=done

    dfs_order = sorted(eid for eid, deg in raw_indegree.items() if deg == 0) + [
        eid for eid in sorted_eids if raw_indegree[eid] > 0
    ]
    for start in dfs_order:
        if color_state[start] != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        color_state[start] = 1
        while stack:
            node, idx = stack[-1]
            neighbors = raw_adj[node]
            if idx < len(neighbors):
                stack[-1] = (node, idx + 1)
                nxt = neighbors[idx]
                if color_state[nxt] == 1:
                    # Back-edge forming a cycle: omit from DAG layering.
                    continue
                dag_adj[node].append(nxt)
                dag_indegree[nxt] += 1
                if color_state[nxt] == 0:
                    color_state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                color_state[node] = 2
                stack.pop()

    # Kahn's topological longest-path layering: O(V + E), layer_of in [0, len(exp_map) - 1].
    max_layer_idx = max(0, len(exp_map) - 1)
    layer_of: dict[str, int] = {}
    queue: deque[str] = deque(sorted(eid for eid, deg in dag_indegree.items() if deg == 0))
    for eid in queue:
        layer_of[eid] = 0

    while queue:
        cur = queue.popleft()
        cur_layer = layer_of[cur]
        for nxt in dag_adj[cur]:
            cand_layer = min(max_layer_idx, cur_layer + 1)
            if nxt not in layer_of or cand_layer > layer_of[nxt]:
                layer_of[nxt] = cand_layer
            dag_indegree[nxt] -= 1
            if dag_indegree[nxt] == 0:
                queue.append(nxt)

    for eid in sorted_eids:
        if eid not in layer_of:
            layer_of[eid] = 0

    layers: dict[int, list[str]] = {}
    for eid, lyr in layer_of.items():
        layers.setdefault(min(lyr, max_layer_idx), []).append(eid)
    for nodes in layers.values():
        nodes.sort()

    num_layers = max(layers.keys()) + 1
    max_per_layer = max(len(nodes) for nodes in layers.values())
    node_w = 152
    node_h = 46
    col_gap = 78
    row_gap = 28
    margin_x = 30
    margin_y = 36

    svg_w = max(720, margin_x * 2 + num_layers * node_w + max(0, num_layers - 1) * col_gap)
    svg_h = max(180, margin_y * 2 + max_per_layer * node_h + max(0, max_per_layer - 1) * row_gap)

    pos: dict[str, tuple[float, float]] = {}
    for lyr, nodes in sorted(layers.items()):
        x = margin_x + lyr * (node_w + col_gap)
        total_col_h = len(nodes) * node_h + max(0, len(nodes) - 1) * row_gap
        start_y = (svg_h - total_col_h) / 2.0
        for idx, eid in enumerate(nodes):
            y = start_y + idx * (node_h + row_gap)
            pos[eid] = (x, y)

    ordered_pos = list(pos.items())
    clip_defs = "".join(
        f'<clipPath id="node-clip-{idx}">'
        f'<rect x="{x + 4:.1f}" y="{y + 2:.1f}" width="{node_w - 8}" height="{node_h - 4}" rx="4"/>'
        "</clipPath>"
        for idx, (_, (x, y)) in enumerate(ordered_pos)
    )

    parts = [
        (
            f'<svg viewBox="0 0 {svg_w} {svg_h}" width="100%" height="{svg_h}" '
            'role="img" aria-label="Experiment lineage DAG">'
        ),
        (
            "<defs>"
            '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
            'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
            '<path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/>'
            "</marker>"
            f"{clip_defs}"
            "</defs>"
        ),
        f'<rect x="0" y="0" width="{svg_w}" height="{svg_h}" rx="8" fill="#0f172a" stroke="#1e293b"/>',
    ]

    for edge in edges:
        src = str(edge["src_exp_id"])
        dst = str(edge["dst_exp_id"])
        if src not in pos or dst not in pos:
            continue
        sx, sy = pos[src]
        dx, dy = pos[dst]
        full_rel = str(edge["relation"])
        disp_rel = _truncate_label(full_rel, 18)

        if src == dst:
            lx1 = sx + node_w * 0.35
            lx2 = sx + node_w * 0.65
            top_y = max(6.0, sy - 24.0)
            parts.append(
                f'<path d="M {lx1:.1f} {sy:.1f} C {sx + node_w * 0.2:.1f} {top_y:.1f}, '
                f'{sx + node_w * 0.8:.1f} {top_y:.1f}, {lx2:.1f} {sy:.1f}" '
                'fill="none" stroke="#64748b" stroke-width="1.6" marker-end="url(#arrow)"/>'
            )
            mid_x = sx + node_w * 0.5
            mid_y = max(12.0, top_y - 2.0)
        elif dx <= sx:
            x1 = sx + node_w * 0.5
            y1 = sy + node_h
            x2 = dx + node_w * 0.5
            y2 = dy + node_h
            arc_y = min(svg_h - 10.0, max(y1, y2) + 26.0)
            parts.append(
                f'<path d="M {x1:.1f} {y1:.1f} C {x1:.1f} {arc_y:.1f}, '
                f'{x2:.1f} {arc_y:.1f}, {x2:.1f} {y2:.1f}" '
                'fill="none" stroke="#64748b" stroke-width="1.6" '
                'stroke-dasharray="4,2" marker-end="url(#arrow)"/>'
            )
            mid_x = (x1 + x2) / 2.0
            mid_y = arc_y - 4.0
        else:
            x1 = sx + node_w
            y1 = sy + node_h / 2.0
            x2 = dx
            y2 = dy + node_h / 2.0
            cx1 = x1 + (x2 - x1) * 0.45
            cx2 = x2 - (x2 - x1) * 0.45
            parts.append(
                f'<path d="M {x1:.1f} {y1:.1f} C {cx1:.1f} {y1:.1f}, {cx2:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}" '
                'fill="none" stroke="#64748b" stroke-width="1.6" marker-end="url(#arrow)"/>'
            )
            mid_x = (x1 + x2) / 2.0
            mid_y = (y1 + y2) / 2.0 - 6.0

        parts.append(
            f'<text x="{mid_x:.1f}" y="{mid_y:.1f}" text-anchor="middle" '
            'fill="#94a3b8" font-family="monospace" font-size="10">'
            f"<title>{html.escape(full_rel)}</title>{html.escape(disp_rel)}</text>"
        )

    for idx, (eid, (x, y)) in enumerate(ordered_pos):
        exp = exp_map[eid]
        status = str(exp["status"])
        stroke = STATUS_COLORS.get(status, "#38bdf8")
        score_val = _finite_float(exp.get("primary_score"))
        score_txt = f" | {score_val:.3f}" if score_val is not None else ""
        full_status_line = status + score_txt
        disp_eid = _truncate_label(eid, 18)
        disp_status = _truncate_label(full_status_line, 22)
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{node_w}" height="{node_h}" '
            f'rx="6" fill="#1e293b" stroke="{stroke}" stroke-width="2">'
            f"<title>{html.escape(eid)} ({html.escape(full_status_line)})</title></rect>"
        )
        parts.append(f'<g clip-path="url(#node-clip-{idx})">')
        parts.append(
            f'<text x="{x + 10:.1f}" y="{y + 19:.1f}" fill="#f8fafc" '
            'font-family="monospace" font-size="12" font-weight="bold">'
            f"<title>{html.escape(eid)}</title>{html.escape(disp_eid)}</text>"
        )
        parts.append(
            f'<text x="{x + 10:.1f}" y="{y + 36:.1f}" fill="{stroke}" '
            'font-family="monospace" font-size="10">'
            f"<title>{html.escape(full_status_line)}</title>{html.escape(disp_status)}</text>"
        )
        parts.append("</g>")

    parts.append("</svg>")
    return "\n".join(parts)


def _render_leaderboard_row(e: dict[str, Any]) -> str:
    exp_id_str = str(e["exp_id"])
    title_str = str(e["title"])
    status_str = str(e["status"])
    tier_val = int(e.get("tier_reached") or 0)

    score_num = _finite_float(e.get("primary_score"))
    score_disp = _format_score(score_num) if score_num is not None else "-"
    score_sort = f"{score_num:.12g}" if score_num is not None else ""

    wc_num = _finite_float(e.get("wall_clock_sec"))
    wc_disp = f"{wc_num:.2f}s" if wc_num is not None else "-"
    wc_sort = f"{wc_num:.12g}" if wc_num is not None else ""

    vram_num = _finite_float(e.get("peak_vram_mb"))
    vram_disp = f"{vram_num:.1f} MB" if vram_num is not None else "-"
    vram_sort = f"{vram_num:.12g}" if vram_num is not None else ""

    color = STATUS_COLORS.get(status_str, "#38bdf8")
    return (
        "        <tr>\n"
        f'          <td data-type="text" data-sort="{html.escape(exp_id_str, quote=True)}">'
        f"<code>{html.escape(exp_id_str)}</code></td>\n"
        f'          <td data-type="text" data-sort="{html.escape(title_str, quote=True)}">'
        f"{html.escape(title_str)}</td>\n"
        f'          <td data-type="text" data-sort="{html.escape(status_str, quote=True)}">'
        f'<span class="badge" style="border-color:{color}">{html.escape(status_str)}</span></td>\n'
        f'          <td data-type="num" data-sort="{tier_val}">{tier_val}</td>\n'
        f'          <td data-type="num" data-sort="{score_sort}">{score_disp}</td>\n'
        f'          <td data-type="num" data-sort="{wc_sort}">{wc_disp}</td>\n'
        f'          <td data-type="num" data-sort="{vram_sort}">{vram_disp}</td>\n'
        "        </tr>"
    )


def render_report_html(
    experiments: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    literature: list[dict[str, Any]],
    generated_at: str | None = None,
) -> str:
    """Render a completely offline, self-contained HTML5 report string."""
    ts_str = generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    total_exp = len(experiments)
    active_exps = [e for e in experiments if str(e["status"]) in ACTIVE_STATUSES]
    completed_exps = [e for e in experiments if str(e["status"]) == "COMPLETED"]
    failed_exps = [e for e in experiments if str(e["status"]) in ("IMPL_FAILED", "ABORTED", "FAILED")]
    scored_exps = [e for e in experiments if _finite_float(e.get("primary_score")) is not None]
    best_exp = max(scored_exps, key=lambda e: float(e["primary_score"]), default=None)
    dead_ends = [item for item in literature if str(item["category"]) == "KNOWN_DEAD_END"]

    best_score_disp = (
        f"{_format_score(float(best_exp['primary_score']))} ({html.escape(str(best_exp['exp_id']))})"
        if best_exp is not None
        else "N/A"
    )

    active_rows_html = "\n".join(
        f"""
        <tr>
          <td><code>{html.escape(str(e['exp_id']))}</code></td>
          <td>{html.escape(str(e['title']))}</td>
          <td><span class="badge" style="border-color:{STATUS_COLORS.get(str(e['status']), '#38bdf8')}">{html.escape(str(e['status']))}</span></td>
          <td>{int(e.get('worker_attempts') or 0)}</td>
          <td>{html.escape(str(e['updated_at']))}</td>
        </tr>
        """
        for e in active_exps
    ) or '<tr><td colspan="5" class="muted">No active experiments.</td></tr>'

    def _leaderboard_sort_key(e: dict[str, Any]) -> tuple[bool, float]:
        val = _finite_float(e.get("primary_score"))
        return (val is not None, val if val is not None else float("-inf"))

    sorted_leaderboard = sorted(experiments, key=_leaderboard_sort_key, reverse=True)
    leaderboard_rows_html = (
        "\n".join(_render_leaderboard_row(e) for e in sorted_leaderboard)
        or '<tr><td colspan="7" class="muted">No experiments recorded yet.</td></tr>'
    )

    lit_rows_html = "\n".join(
        f"""
        <tr>
          <td><code>{html.escape(str(item['lit_id']))}</code></td>
          <td><span class="badge lit-{html.escape(str(item['category']).lower())}">{html.escape(str(item['category']))}</span></td>
          <td>{html.escape(str(item['title']))}</td>
          <td>{html.escape(str(item['summary']))}</td>
          <td>{html.escape(", ".join(item.get('linked_exp_ids') or []) or "-")}</td>
        </tr>
        """
        for item in literature
    ) or '<tr><td colspan="5" class="muted">No literature or dead-end records yet.</td></tr>'

    score_svg = _render_score_chart_svg(experiments)
    dag_svg = _render_lineage_dag_svg(experiments, edges)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>AVGRS v0.4 Research Status Report</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #020617;
      --panel: #0f172a;
      --border: #1e293b;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 24px;
      background: var(--bg); color: var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
      line-height: 1.5;
    }}
    h1, h2 {{ margin: 0 0 12px 0; font-weight: 600; }}
    h1 {{ font-size: 1.6rem; color: #f8fafc; }}
    h2 {{ font-size: 1.15rem; color: var(--accent); margin-top: 24px; }}
    .meta {{ color: var(--muted); font-size: 0.9rem; margin-bottom: 20px; }}
    .kpi-grid {{
      display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px; margin-bottom: 20px;
    }}
    .card {{
      background: var(--panel); border: 1px solid var(--border);
      border-radius: 8px; padding: 14px;
    }}
    .kpi-label {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi-val {{ font-size: 1.35rem; font-weight: 700; margin-top: 4px; font-family: monospace; }}
    table {{ width: 100%; border-collapse: collapse; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 0.9rem; }}
    th {{ background: #1e293b; color: #cbd5e1; cursor: pointer; user-select: none; }}
    tr:last-child td {{ border-bottom: none; }}
    .badge {{
      display: inline-block; padding: 2px 8px; border-radius: 999px;
      border: 1px solid var(--accent); font-size: 0.78rem; font-family: monospace;
    }}
    .lit-known_dead_end {{ border-color: #ef4444; color: #fca5a5; }}
    .lit-known_baseline {{ border-color: #10b981; color: #6ee7b7; }}
    .lit-related_prior_art {{ border-color: #38bdf8; color: #bae6fd; }}
    .muted {{ color: var(--muted); text-align: center; }}
    .svg-wrap {{ background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 12px; overflow-x: auto; }}
  </style>
</head>
<body>
  <header>
    <h1>AVGRS v0.4 — Autonomous Verifier-Gated Research Swarm Report</h1>
    <div class="meta">Generated UTC: <code>{html.escape(ts_str)}</code> | Offline Self-Contained Snapshot</div>
  </header>

  <section id="executive-snapshot">
    <h2>1. Executive Snapshot</h2>
    <div class="kpi-grid">
      <div class="card"><div class="kpi-label">Total Experiments</div><div class="kpi-val">{total_exp}</div></div>
      <div class="card"><div class="kpi-label">Active</div><div class="kpi-val">{len(active_exps)}</div></div>
      <div class="card"><div class="kpi-label">Completed</div><div class="kpi-val">{len(completed_exps)}</div></div>
      <div class="card"><div class="kpi-label">Failed / Aborted</div><div class="kpi-val">{len(failed_exps)}</div></div>
      <div class="card"><div class="kpi-label">Top Primary Score</div><div class="kpi-val">{best_score_disp}</div></div>
      <div class="card"><div class="kpi-label">Literature / Dead Ends</div><div class="kpi-val">{len(literature)} / {len(dead_ends)}</div></div>
    </div>
  </section>

  <section id="active-experiments">
    <h2>2. Active Experiments</h2>
    <table>
      <thead>
        <tr><th>Exp ID</th><th>Title</th><th>Status</th><th>Worker Attempts</th><th>Updated UTC</th></tr>
      </thead>
      <tbody>
        {active_rows_html}
      </tbody>
    </table>
  </section>

  <section id="leaderboard">
    <h2>3. Sortable Leaderboard &amp; Primary Score Chart</h2>
    <div class="svg-wrap" style="margin-bottom: 14px;">{score_svg}</div>
    <table id="leaderboard-table">
      <thead>
        <tr>
          <th data-col="0" data-type="text">Exp ID</th>
          <th data-col="1" data-type="text">Title</th>
          <th data-col="2" data-type="text">Status</th>
          <th data-col="3" data-type="num">Tier</th>
          <th data-col="4" data-type="num">Primary Score</th>
          <th data-col="5" data-type="num">Wall Clock</th>
          <th data-col="6" data-type="num">Peak VRAM</th>
        </tr>
      </thead>
      <tbody>
        {leaderboard_rows_html}
      </tbody>
    </table>
  </section>

  <section id="lineage-dag">
    <h2>4. Experiment Lineage DAG</h2>
    <div class="svg-wrap">{dag_svg}</div>
  </section>

  <section id="literature-summary">
    <h2>5. Literature &amp; Dead-Ends Summary</h2>
    <table>
      <thead>
        <tr><th>Lit ID</th><th>Category</th><th>Title</th><th>Summary</th><th>Linked Experiments</th></tr>
      </thead>
      <tbody>
        {lit_rows_html}
      </tbody>
    </table>
  </section>

  <script>
    (function () {{
      const table = document.getElementById("leaderboard-table");
      if (!table) return;
      const headers = table.querySelectorAll("th[data-col]");
      let sortDir = {{}};
      headers.forEach((th) => {{
        th.addEventListener("click", () => {{
          const col = parseInt(th.getAttribute("data-col"), 10);
          const asc = !sortDir[col];
          sortDir[col] = asc;
          const tbody = table.tBodies[0];
          const rows = Array.from(tbody.querySelectorAll("tr"));
          if (rows.length <= 1 && rows[0] && rows[0].cells.length === 1) return;
          rows.sort((a, b) => {{
            const cellA = a.cells[col];
            const cellB = b.cells[col];
            const colType =
              (cellA && cellA.getAttribute("data-type")) ||
              th.getAttribute("data-type") ||
              "text";
            const rawA = cellA && cellA.hasAttribute("data-sort")
              ? cellA.getAttribute("data-sort")
              : (cellA ? cellA.textContent.trim() : "");
            const rawB = cellB && cellB.hasAttribute("data-sort")
              ? cellB.getAttribute("data-sort")
              : (cellB ? cellB.textContent.trim() : "");
            if (colType === "num") {{
              const missingA = rawA === "" || rawA === "-";
              const missingB = rawB === "" || rawB === "-";
              if (missingA && missingB) return 0;
              if (missingA) return 1;
              if (missingB) return -1;
              const an = Number(rawA);
              const bn = Number(rawB);
              const validA = Number.isFinite(an);
              const validB = Number.isFinite(bn);
              if (!validA && !validB) return 0;
              if (!validA) return 1;
              if (!validB) return -1;
              return asc ? an - bn : bn - an;
            }}
            return asc ? rawA.localeCompare(rawB) : rawB.localeCompare(rawA);
          }});
          rows.forEach((r) => tbody.appendChild(r));
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def generate_report(
    out_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Read state.db and write an offline HTML report under state/reports/."""
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    db_path = resolve_path(cfg, "db_path")
    reports_dir = resolve_path(cfg, "reports_dir")

    init_db(db_path=db_path)
    experiments = list_experiments(limit=100000, db_path=db_path)
    edges = list_all_edges(db_path=db_path)
    literature = list_all_literature(db_path=db_path)

    now = datetime.now(UTC)
    html_text = render_report_html(
        experiments=experiments,
        edges=edges,
        literature=literature,
        generated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    if out_path is not None:
        target = Path(out_path)
    else:
        reports_dir.mkdir(parents=True, exist_ok=True)
        target = reports_dir / f"avgrs_report_{now.strftime('%Y%m%dT%H%M%SZ')}.html"

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_text, encoding="utf-8")

    return {
        "ok": True,
        "report_path": str(target.resolve()),
        "experiments_count": len(experiments),
        "edges_count": len(edges),
        "literature_count": len(literature),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate offline HTML status report from AVGRS state.db")
    parser.add_argument("--workspace", help="Override avgrs_workspace root path")
    parser.add_argument("--out", help="Output HTML file path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    res = generate_report(out_path=args.out, workspace_root=args.workspace)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
