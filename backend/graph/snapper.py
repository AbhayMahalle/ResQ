import math
from typing import Any, Callable, Dict, Optional
import networkx as nx
from backend.graph.geometry_utils import haversine_distance_m


def snap_coordinate_to_accessible_node(
    G: nx.MultiDiGraph,
    lon: float,
    lat: float,
    max_snap_distance_m: float = 1500.0,
    is_node_unavailable_fn: Optional[Callable[[int], bool]] = None,
    is_edge_blocked_fn: Optional[Callable[[int, int, int], bool]] = None,
    node_index: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Snap a coordinate to the nearest accessible road node in the graph within max_snap_distance_m.
    Evaluates node availability and edge closures.
    Uses a cached 3D unit-sphere cKDTree when provided, with exact Haversine refinement.
    """
    if is_node_unavailable_fn is None:
        is_node_unavailable_fn = lambda n: False
    if is_edge_blocked_fn is None:
        is_edge_blocked_fn = lambda u, v, k: False

    if G.number_of_nodes() == 0:
        return {
            "original_coords": [lon, lat],
            "snapped_coords": [lon, lat],
            "node_id": -1,
            "distance_m": float("inf"),
            "accessible": False,
        }

    def is_accessible(n: int) -> bool:
        if is_node_unavailable_fn(n):
            return False
        # Must have at least one unblocked outgoing or incoming edge
        for v in G.neighbors(n):
            for k in G[n][v]:
                if not is_edge_blocked_fn(n, v, k):
                    return True
        for pred in G.predecessors(n):
            for k in G[pred][n]:
                if not is_edge_blocked_fn(pred, n, k):
                    return True
        return False

    closest_any_node: Optional[int] = None
    min_any_dist = float("inf")

    best_accessible_node: Optional[int] = None
    min_accessible_dist = float("inf")

    if node_index is not None and getattr(node_index, "tree", None) is not None and len(node_index.node_ids) > 0:
        lat_r = math.radians(lat)
        lon_r = math.radians(lon)
        cos_lat = math.cos(lat_r)
        q_xyz = [cos_lat * math.cos(lon_r), cos_lat * math.sin(lon_r), math.sin(lat_r)]

        k_init = min(64, len(node_index.node_ids))
        dists_chord, idxs = node_index.tree.query(q_xyz, k=k_init)
        if k_init == 1:
            dists_chord = [float(dists_chord)]
            idxs = [int(idxs)]

        first_idx = int(idxs[0])
        closest_any_node = int(node_index.node_ids[first_idx])
        min_any_dist = haversine_distance_m(
            lat, lon, float(node_index.lats[first_idx]), float(node_index.lons[first_idx])
        )

        max_chord = 2.0 * math.sin(min(math.pi / 2.0, max_snap_distance_m / (2.0 * 6371000.0)))

        for c_dist, idx in zip(dists_chord, idxs):
            idx_i = int(idx)
            nid = int(node_index.node_ids[idx_i])
            dist = haversine_distance_m(lat, lon, float(node_index.lats[idx_i]), float(node_index.lons[idx_i]))
            if dist > max_snap_distance_m:
                break
            if is_accessible(nid):
                best_accessible_node = nid
                min_accessible_dist = dist
                break

        # If all k_init neighbors were within max_snap_distance_m and none were accessible,
        # expand to all nodes within the exact geodesic ball.
        if best_accessible_node is None and float(dists_chord[-1]) <= max_chord and len(node_index.node_ids) > k_init:
            ball_idxs = node_index.tree.query_ball_point(q_xyz, r=max_chord * 1.001)
            candidates = []
            for idx_i in ball_idxs:
                nid = int(node_index.node_ids[idx_i])
                dist = haversine_distance_m(lat, lon, float(node_index.lats[idx_i]), float(node_index.lons[idx_i]))
                if dist <= max_snap_distance_m:
                    candidates.append((dist, nid))
            candidates.sort(key=lambda item: item[0])
            for dist, nid in candidates:
                if is_accessible(nid):
                    best_accessible_node = nid
                    min_accessible_dist = dist
                    break
    else:
        # Direct scan fallback (used when called without a prebuilt spatial index, e.g. small test graphs)
        for n, data in G.nodes(data=True):
            if "x" not in data or "y" not in data:
                continue
            n_lon = float(data["x"])
            n_lat = float(data["y"])
            dist = haversine_distance_m(lat, lon, n_lat, n_lon)

            if dist < min_any_dist:
                min_any_dist = dist
                closest_any_node = n

            if dist <= max_snap_distance_m and dist < min_accessible_dist:
                if is_accessible(n):
                    min_accessible_dist = dist
                    best_accessible_node = n

    if best_accessible_node is not None:
        best_data = G.nodes[best_accessible_node]
        return {
            "original_coords": [lon, lat],
            "snapped_coords": [float(best_data["x"]), float(best_data["y"])],
            "node_id": best_accessible_node,
            "distance_m": round(min_accessible_dist, 2),
            "accessible": True,
        }

    # Closest node exceeded max_snap_distance_m or all nearby nodes/edges were inaccessible
    fallback_node = closest_any_node if closest_any_node is not None else -1
    fallback_coords = (
        [float(G.nodes[fallback_node]["x"]), float(G.nodes[fallback_node]["y"])]
        if fallback_node != -1
        else [lon, lat]
    )
    return {
        "original_coords": [lon, lat],
        "snapped_coords": fallback_coords,
        "node_id": fallback_node,
        "distance_m": round(min_any_dist, 2),
        "accessible": False,
    }

