"""In-memory local join graph with bidirectional 2-hop expansion and <=5-hop path fallback."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass

from datapilot.semantic.assets import JoinAsset, compute_asset_key

_MAX_ENUMERATION_STATES = 20_000

__all__ = [
    "JoinPathView",
    "JoinPathsResult",
    "LocalJoinGraph",
    "LocalSubgraphResult",
]


@dataclass(frozen=True, slots=True)
class JoinPathView:
    """One candidate simple path connecting two tables with original directed edges preserved."""

    from_table: str
    to_table: str
    tables: tuple[str, ...]
    edges: tuple[JoinAsset, ...]

    @property
    def hops(self) -> int:
        """Number of join edges along this path."""
        return len(self.edges)


@dataclass(frozen=True, slots=True)
class JoinPathsResult:
    """Paginated candidate join paths between two tables."""

    from_table: str
    to_table: str
    max_hops: int
    offset: int
    paths: tuple[JoinPathView, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class LocalSubgraphResult:
    """Local join edges and fallback paths assembled around matched tables."""

    edges: tuple[JoinAsset, ...]
    reached_tables: frozenset[str]
    fallback_paths: tuple[JoinPathsResult, ...]


class LocalJoinGraph:
    """Undirected connectivity multigraph preserving stored directed JoinAsset semantics."""

    def __init__(self, joins: Sequence[JoinAsset]) -> None:
        self._edges_by_key: dict[str, JoinAsset] = {}
        adj: dict[str, list[tuple[str, str, JoinAsset]]] = defaultdict(list)

        for join in sorted(joins, key=compute_asset_key):
            edge_key = compute_asset_key(join)
            self._edges_by_key[edge_key] = join
            adj[join.left_table_ref].append((join.right_table_ref, edge_key, join))
            if join.right_table_ref != join.left_table_ref:
                adj[join.right_table_ref].append((join.left_table_ref, edge_key, join))

        self._adj: dict[str, tuple[tuple[str, str, JoinAsset], ...]] = {
            node: tuple(sorted(items, key=lambda item: (item[0], item[1])))
            for node, items in adj.items()
        }

    def has_table(self, table_ref: str) -> bool:
        """Return True if table_ref participates in at least one legal join edge."""
        return table_ref in self._adj

    def direct_edges(self, table_ref: str) -> tuple[JoinAsset, ...]:
        """Return all 1-hop legal join edges incident to table_ref."""
        seen: dict[str, JoinAsset] = {}
        for _neighbor, edge_key, join in self._adj.get(table_ref, ()):
            seen[edge_key] = join
        return tuple(seen[k] for k in sorted(seen))

    def expand_hops(
        self,
        seed_tables: Sequence[str],
        *,
        max_hops: int = 2,
    ) -> tuple[tuple[JoinAsset, ...], frozenset[str]]:
        """Expand up to max_hops independently from each seed table along undirected links."""
        if max_hops <= 0:
            return (), frozenset(seed_tables)

        collected_edges: dict[str, JoinAsset] = {}
        reached: set[str] = set(seed_tables)

        for seed in dict.fromkeys(seed_tables):
            if seed not in self._adj:
                continue
            dist: dict[str, int] = {seed: 0}
            queue: deque[str] = deque([seed])
            while queue:
                node = queue.popleft()
                depth = dist[node]
                if depth >= max_hops:
                    continue
                for neighbor, edge_key, join in self._adj.get(node, ()):
                    collected_edges[edge_key] = join
                    reached.add(neighbor)
                    if neighbor not in dist:
                        dist[neighbor] = depth + 1
                        if dist[neighbor] < max_hops:
                            queue.append(neighbor)

        return tuple(collected_edges[k] for k in sorted(collected_edges)), frozenset(reached)

    def find_paths(
        self,
        from_table: str,
        to_table: str,
        *,
        max_hops: int = 5,
        max_paths: int = 5,
        offset: int = 0,
    ) -> JoinPathsResult:
        """Enumerate shortest simple paths (ascending hop count) with pagination and has_more."""
        if max_hops < 1:
            raise ValueError(f"max_hops must be >= 1, got {max_hops}")
        if max_paths < 1:
            raise ValueError(f"max_paths must be >= 1, got {max_paths}")
        if offset < 0:
            raise ValueError(f"offset must be >= 0, got {offset}")

        if from_table == to_table or from_table not in self._adj or to_table not in self._adj:
            return JoinPathsResult(
                from_table=from_table,
                to_table=to_table,
                max_hops=max_hops,
                offset=offset,
                paths=(),
                has_more=False,
            )

        target_needed = offset + max_paths + 1
        found: list[JoinPathView] = []
        # BFS over simple paths guarantees non-decreasing hop counts.
        queue: deque[tuple[str, tuple[str, ...], tuple[JoinAsset, ...]]] = deque(
            [(from_table, (from_table,), ())]
        )
        states_explored = 0

        while queue and len(found) < target_needed and states_explored < _MAX_ENUMERATION_STATES:
            current, path_tables, path_edges = queue.popleft()
            states_explored += 1
            hops_used = len(path_edges)
            if hops_used >= max_hops:
                continue

            visited_set = set(path_tables)
            for neighbor, _edge_key, join in self._adj.get(current, ()):
                if neighbor in visited_set:
                    continue
                next_tables = (*path_tables, neighbor)
                next_edges = (*path_edges, join)
                if neighbor == to_table:
                    found.append(
                        JoinPathView(
                            from_table=from_table,
                            to_table=to_table,
                            tables=next_tables,
                            edges=next_edges,
                        )
                    )
                    if len(found) >= target_needed:
                        break
                elif hops_used + 1 < max_hops:
                    queue.append((neighbor, next_tables, next_edges))

        page = tuple(found[offset : offset + max_paths])
        has_more = len(found) > offset + max_paths
        return JoinPathsResult(
            from_table=from_table,
            to_table=to_table,
            max_hops=max_hops,
            offset=offset,
            paths=page,
            has_more=has_more,
        )

    def collect_local_subgraph(
        self,
        matched_tables: Sequence[str],
        *,
        default_hops: int = 2,
        fallback_max_hops: int = 5,
        fallback_max_paths: int = 5,
    ) -> LocalSubgraphResult:
        """Expand 2 hops from each matched table and fallback to <=5 hops for disconnected pairs."""
        unique_seeds = list(dict.fromkeys(matched_tables))
        expanded_edges, reached = self.expand_hops(unique_seeds, max_hops=default_hops)
        edge_map: dict[str, JoinAsset] = {compute_asset_key(edge): edge for edge in expanded_edges}
        reached_set = set(reached)

        # Build connected components inside the 2-hop expanded edge set.
        sub_adj: dict[str, set[str]] = defaultdict(set)
        for edge in expanded_edges:
            sub_adj[edge.left_table_ref].add(edge.right_table_ref)
            sub_adj[edge.right_table_ref].add(edge.left_table_ref)

        comp_id: dict[str, int] = {}
        next_comp = 0
        for seed in unique_seeds:
            if seed in comp_id:
                continue
            queue: deque[str] = deque([seed])
            comp_id[seed] = next_comp
            while queue:
                cur = queue.popleft()
                for nxt in sub_adj.get(cur, ()):
                    if nxt not in comp_id:
                        comp_id[nxt] = next_comp
                        queue.append(nxt)
            next_comp += 1

        fallback_results: list[JoinPathsResult] = []
        active_seeds = [seed for seed in unique_seeds if seed in self._adj]
        for idx, left_seed in enumerate(active_seeds):
            for right_seed in active_seeds[idx + 1 :]:
                if comp_id.get(left_seed) == comp_id.get(right_seed):
                    continue
                res = self.find_paths(
                    left_seed,
                    right_seed,
                    max_hops=fallback_max_hops,
                    max_paths=fallback_max_paths,
                    offset=0,
                )
                if res.paths:
                    fallback_results.append(res)
                    for path in res.paths:
                        reached_set.update(path.tables)
                        for edge in path.edges:
                            edge_map[compute_asset_key(edge)] = edge

        return LocalSubgraphResult(
            edges=tuple(edge_map[k] for k in sorted(edge_map)),
            reached_tables=frozenset(reached_set),
            fallback_paths=tuple(fallback_results),
        )
