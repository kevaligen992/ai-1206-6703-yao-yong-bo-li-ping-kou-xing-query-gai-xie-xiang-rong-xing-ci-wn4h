"""Non-recursive iterative Tarjan SCC cycle breaker, delamination blocker, and bounded beam planner."""

from __future__ import annotations

from dataclasses import dataclass

from glass_vial_query.closure_syn_graph.contracts import (
    ClosureSynonymEdge,
    CycleBreakReport,
    DelaminationBlockTicket,
    RewriteBranch,
    is_legal_bio_transition,
)


def iterative_tarjan_scc(
    nodes: list[str],
    adjacency: dict[str, list[ClosureSynonymEdge]],
) -> list[tuple[str, ...]]:
    """Compute strongly connected components iteratively without Python recursion limits."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    tarjan_stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[str, list[ClosureSynonymEdge], int]] = []
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        call_stack.append((start, list(adjacency.get(start, ())), 0))

        while call_stack:
            u, edges, edge_pos = call_stack[-1]
            if edge_pos < len(edges):
                edge = edges[edge_pos]
                call_stack[-1] = (u, edges, edge_pos + 1)
                v = edge.dst
                if v not in indices:
                    indices[v] = index_counter
                    lowlink[v] = index_counter
                    index_counter += 1
                    tarjan_stack.append(v)
                    on_stack.add(v)
                    call_stack.append((v, list(adjacency.get(v, ())), 0))
                elif v in on_stack:
                    if indices[v] < lowlink[u]:
                        lowlink[u] = indices[v]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[u] < lowlink[parent]:
                        lowlink[parent] = lowlink[u]
                if lowlink[u] == indices[u]:
                    component: list[str] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        component.append(member)
                        if member == u:
                            break
                    sccs.append(tuple(sorted(component)))

    return sccs


def break_graph_cycles(
    edges: list[ClosureSynonymEdge],
) -> tuple[list[ClosureSynonymEdge], CycleBreakReport]:
    """Iteratively detect SCCs and self-loops, breaking minimum-weight cycle edges to form a DAG."""
    self_loops_removed: list[str] = []
    working: list[ClosureSynonymEdge] = []
    for edge in edges:
        if edge.src == edge.dst:
            self_loops_removed.append(edge.src)
        else:
            working.append(edge)

    detected_sccs: list[tuple[str, ...]] = []
    broken_edges: list[ClosureSynonymEdge] = []

    while True:
        node_set: set[str] = set()
        adjacency: dict[str, list[ClosureSynonymEdge]] = {}
        for edge in working:
            node_set.add(edge.src)
            node_set.add(edge.dst)
            adjacency.setdefault(edge.src, []).append(edge)
        for src in adjacency:
            adjacency[src].sort(key=lambda e: (-e.weight, e.dst))

        sccs = iterative_tarjan_scc(sorted(node_set), adjacency)
        cyclic_comps = [comp for comp in sccs if len(comp) > 1]
        if not cyclic_comps:
            break

        for comp in cyclic_comps:
            if comp not in detected_sccs:
                detected_sccs.append(comp)
            comp_set = set(comp)
            internal_edges = [e for e in working if e.src in comp_set and e.dst in comp_set]
            if not internal_edges:
                continue
            # Break the lowest-weight edge (deterministic tie-break on src/dst).
            weakest = min(internal_edges, key=lambda e: (e.weight, e.src, e.dst))
            broken_edges.append(weakest)
            working.remove(weakest)

    report = CycleBreakReport(
        sccs_detected=tuple(detected_sccs),
        self_loops_removed=tuple(sorted(set(self_loops_removed))),
        broken_edges=tuple(broken_edges),
        is_acyclic_after_break=True,
    )
    return working, report


def _has_repeated_ngram(tokens: tuple[str, ...], ngram_size: int) -> bool:
    if ngram_size <= 0 or len(tokens) < ngram_size:
        return False
    seen: set[tuple[str, ...]] = set()
    for i in range(len(tokens) - ngram_size + 1):
        gram = tokens[i : i + ngram_size]
        if gram in seen:
            return True
        seen.add(gram)
    return False


@dataclass(frozen=True)
class _BeamState:
    current_term: str
    path_terms: tuple[str, ...]
    bio_tags: tuple[str, ...]
    raw_score: float
    normalized_score: float
    hydrolytic_class: int


def run_bounded_beam_rewrite(
    seed_terms: list[tuple[str, int, str]],
    dag_edges: list[ClosureSynonymEdge],
    *,
    beam_width: int = 4,
    max_steps: int = 5,
    length_alpha: float = 0.72,
    no_repeat_ngram_size: int = 2,
) -> tuple[tuple[RewriteBranch, ...], tuple[DelaminationBlockTicket, ...]]:
    """Expand seed terms over the acyclic synonym graph with delamination & transition guards."""
    adj: dict[str, list[ClosureSynonymEdge]] = {}
    for edge in dag_edges:
        adj.setdefault(edge.src.lower(), []).append(edge)
    for key in adj:
        adj[key].sort(key=lambda e: (-e.weight, e.dst))

    blocked: list[DelaminationBlockTicket] = []
    seen_blocked: set[tuple[str, str]] = set()
    completed: list[RewriteBranch] = []

    for seed_term, seed_class, seed_tag in seed_terms:
        init_tag = seed_tag if is_legal_bio_transition("START", seed_tag) else "B-VIAL"
        beam: list[_BeamState] = [
            _BeamState(
                current_term=seed_term,
                path_terms=(seed_term,),
                bio_tags=(init_tag,),
                raw_score=1.0,
                normalized_score=1.0,
                hydrolytic_class=seed_class,
            )
        ]

        for _step in range(max_steps):
            next_candidates: list[_BeamState] = []
            for state in beam:
                outgoing = adj.get(state.current_term.lower(), [])
                expanded_any = False
                for edge in outgoing:
                    effective_src_class = min(state.hydrolytic_class, edge.src_hydrolytic_class)
                    if edge.dst_hydrolytic_class > effective_src_class:
                        pair = (edge.src, edge.dst)
                        if pair not in seen_blocked:
                            seen_blocked.add(pair)
                            blocked.append(
                                DelaminationBlockTicket(
                                    ticket_code="ERR_DELAMINATION_DOWNGRADE",
                                    src_term=edge.src,
                                    dst_term=edge.dst,
                                    src_hydrolytic_class=effective_src_class,
                                    dst_hydrolytic_class=edge.dst_hydrolytic_class,
                                    reason=(
                                        f"Blocked glass hydrolytic downgrade from Class {effective_src_class} "
                                        f"to Class {edge.dst_hydrolytic_class} due to alkaline delamination risk"
                                    ),
                                )
                            )
                        continue

                    prev_tag = state.bio_tags[-1]
                    if not is_legal_bio_transition(prev_tag, edge.slot_tag):
                        continue

                    candidate_terms = state.path_terms + (edge.dst,)
                    if edge.dst in state.path_terms or _has_repeated_ngram(candidate_terms, no_repeat_ngram_size):
                        continue

                    new_raw = state.raw_score + edge.weight
                    norm_denom = float(max(1, len(candidate_terms))) ** length_alpha
                    new_norm = new_raw / norm_denom
                    next_candidates.append(
                        _BeamState(
                            current_term=edge.dst,
                            path_terms=candidate_terms,
                            bio_tags=state.bio_tags + (edge.slot_tag,),
                            raw_score=new_raw,
                            normalized_score=new_norm,
                            hydrolytic_class=min(effective_src_class, edge.dst_hydrolytic_class),
                        )
                    )
                    expanded_any = True

                if not expanded_any or len(state.path_terms) >= 1:
                    next_candidates.append(state)

            # Deduplicate identical paths keeping highest normalized score.
            dedup: dict[tuple[str, ...], _BeamState] = {}
            for cand in next_candidates:
                existing = dedup.get(cand.path_terms)
                if existing is None or cand.normalized_score > existing.normalized_score:
                    dedup[cand.path_terms] = cand
            ordered = sorted(
                dedup.values(),
                key=lambda s: (-s.normalized_score, -len(s.path_terms), s.path_terms),
            )
            beam = ordered[:beam_width]

        for state in beam:
            completed.append(
                RewriteBranch(
                    path_terms=state.path_terms,
                    bio_tags=state.bio_tags,
                    raw_score=state.raw_score,
                    normalized_score=state.normalized_score,
                    effective_hydrolytic_class=state.hydrolytic_class,
                )
            )

    completed.sort(key=lambda b: (-b.normalized_score, -len(b.path_terms), b.path_terms))
    return tuple(completed[: max(beam_width * 2, 6)]), tuple(blocked)
