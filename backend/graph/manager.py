import os
import pickle
import threading
from typing import Any, Dict, List, Optional, Tuple
import networkx as nx
import numpy as np
import osmnx as ox
from scipy.spatial import cKDTree
from shapely import STRtree
from shapely.geometry import LineString
from backend.db.database import get_db_connection
from backend.graph.effective_graph import EffectiveGraphView
from backend.graph.geometry_utils import edge_geometry_to_coords

GRAPHS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "graphs")


class NodeSpatialIndex:
    """3D unit-sphere cKDTree index for exact sub-millisecond geodesic node snapping."""

    def __init__(self, G: nx.MultiDiGraph):
        nids: List[int] = []
        lons: List[float] = []
        lats: List[float] = []
        for n, d in G.nodes(data=True):
            if "x" in d and "y" in d:
                nids.append(n)
                lons.append(float(d["x"]))
                lats.append(float(d["y"]))

        self.node_ids = np.array(nids, dtype=np.int64)
        self.lons = np.array(lons, dtype=np.float64)
        self.lats = np.array(lats, dtype=np.float64)

        if len(nids) > 0:
            lat_r = np.radians(self.lats)
            lon_r = np.radians(self.lons)
            cos_lat = np.cos(lat_r)
            xyz = np.column_stack((cos_lat * np.cos(lon_r), cos_lat * np.sin(lon_r), np.sin(lat_r)))
            self.tree: Optional[cKDTree] = cKDTree(xyz)
        else:
            self.tree = None


class EdgeSpatialIndex:
    """Shapely STRtree spatial index over all network edge geometries."""

    def __init__(self, G: nx.MultiDiGraph):
        edge_keys: List[Tuple[int, int, int]] = []
        geoms: List[LineString] = []
        for u, v, k, data in G.edges(keys=True, data=True):
            g = data.get("geometry")
            if g is None or not isinstance(g, LineString):
                u_node = G.nodes[u]
                v_node = G.nodes[v]
                g = LineString([
                    (float(u_node["x"]), float(u_node["y"])),
                    (float(v_node["x"]), float(v_node["y"])),
                ])
            edge_keys.append((u, v, k))
            geoms.append(g)

        self.edge_keys = edge_keys
        self.geoms = geoms
        self.tree: Optional[STRtree] = STRtree(geoms) if geoms else None


class GraphManager:
    """
    Singleton manager holding immutable base graphs in memory
    and producing cached dynamic scenario EffectiveGraphViews and spatial indexes.
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(GraphManager, cls).__new__(cls)
                    cls._instance._graphs: Dict[str, nx.MultiDiGraph] = {}
                    cls._instance._street_indexes: Dict[str, List[Dict[str, Any]]] = {}
                    cls._instance._node_indexes: Dict[str, NodeSpatialIndex] = {}
                    cls._instance._edge_indexes: Dict[str, EdgeSpatialIndex] = {}
                    cls._instance._way_indexes: Dict[str, Dict[int, List[Tuple[int, int, int]]]] = {}
                    cls._instance._effective_views: Dict[Tuple[str, Optional[str]], Tuple[int, EffectiveGraphView]] = {}
        return cls._instance

    def register_graph(self, network_id: str, G: nx.MultiDiGraph) -> None:
        """Register a graph directly (useful for tests and newly imported networks)."""
        with self._lock:
            self._graphs[network_id] = G
            self._street_indexes.pop(network_id, None)
            self._node_indexes.pop(network_id, None)
            self._edge_indexes.pop(network_id, None)
            self._way_indexes.pop(network_id, None)
            stale_keys = [k for k in self._effective_views if k[0] == network_id]
            for k in stale_keys:
                self._effective_views.pop(k, None)

    def _resolve_graph_paths(self, network_id: str, db_file_path: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """Resolve GraphML and pickle paths, falling back to local graphs dir if workspace moved."""
        candidates: List[str] = []
        if db_file_path:
            candidates.append(db_file_path)
            candidates.append(os.path.join(GRAPHS_DIR, os.path.basename(db_file_path)))
        candidates.append(os.path.join(GRAPHS_DIR, f"{network_id}.graphml"))

        for graphml_path in candidates:
            pickle_path = graphml_path.replace(".graphml", ".pickle")
            if os.path.exists(pickle_path) or os.path.exists(graphml_path):
                return graphml_path, pickle_path
        return None, None

    def get_base_graph(self, network_id: str) -> nx.MultiDiGraph:
        """
        Retrieve immutable base graph by network ID.
        Loads from disk if not yet in memory.
        """
        with self._lock:
            if network_id in self._graphs:
                return self._graphs[network_id]

        # Load from disk via SQLite metadata
        with get_db_connection() as conn:
            cur = conn.execute("SELECT file_path FROM networks WHERE id = ?", (network_id,))
            row = cur.fetchone()
            db_file_path = row["file_path"] if row else None

        if not row:
            raise ValueError(f"Network '{network_id}' not found in database or disk cache.")

        file_path, pickle_path = self._resolve_graph_paths(network_id, db_file_path)
        if not file_path or not pickle_path:
            raise ValueError(f"Network '{network_id}' not found in database or disk cache.")

        # Self-heal DB path if workspace folder was moved/renamed
        if db_file_path != file_path and os.path.exists(file_path):
            try:
                with get_db_connection() as conn:
                    conn.execute("UPDATE networks SET file_path = ? WHERE id = ?", (file_path, network_id))
            except Exception:
                pass

        if os.path.exists(pickle_path):
            with open(pickle_path, "rb") as f:
                G = pickle.load(f)
        else:
            G = ox.load_graphml(file_path)
            try:
                with open(pickle_path, "wb") as f:
                    pickle.dump(G, f, protocol=pickle.HIGHEST_PROTOCOL)
            except Exception:
                pass

        with self._lock:
            self._graphs[network_id] = G
        return G

    def get_node_spatial_index(self, network_id: str) -> NodeSpatialIndex:
        """Return cached cKDTree spatial index for graph nodes."""
        with self._lock:
            if network_id in self._node_indexes:
                return self._node_indexes[network_id]

        G = self.get_base_graph(network_id)
        idx = NodeSpatialIndex(G)
        with self._lock:
            self._node_indexes[network_id] = idx
        return idx

    def get_edge_spatial_index(self, network_id: str) -> EdgeSpatialIndex:
        """Return cached Shapely STRtree spatial index for graph edges."""
        with self._lock:
            if network_id in self._edge_indexes:
                return self._edge_indexes[network_id]

        G = self.get_base_graph(network_id)
        idx = EdgeSpatialIndex(G)
        with self._lock:
            self._edge_indexes[network_id] = idx
        return idx

    def get_way_index(self, network_id: str) -> Dict[int, List[Tuple[int, int, int]]]:
        """Return cached OSM way_id -> list of (u, v, key) edges for instant entire_way lookup."""
        with self._lock:
            if network_id in self._way_indexes:
                return self._way_indexes[network_id]

        G = self.get_base_graph(network_id)
        way_map: Dict[int, List[Tuple[int, int, int]]] = {}
        for u, v, k, data in G.edges(keys=True, data=True):
            osmid = data.get("osmid")
            if isinstance(osmid, list):
                for wid in osmid:
                    if wid is not None:
                        way_map.setdefault(int(wid), []).append((u, v, k))
            elif osmid is not None:
                way_map.setdefault(int(osmid), []).append((u, v, k))

        with self._lock:
            self._way_indexes[network_id] = way_map
        return way_map

    def get_effective_view(self, network_id: str, scenario_id: Optional[str] = None) -> EffectiveGraphView:
        """
        Return a cached dynamic scenario view keyed by (network_id, scenario_id, scenario_version)
        without mutating the base graph.
        """
        base_g = self.get_base_graph(network_id)
        if not scenario_id:
            cache_key = (network_id, None)
            with self._lock:
                cached = self._effective_views.get(cache_key)
                if cached is not None:
                    return cached[1]
                view = EffectiveGraphView(base_g, None)
                self._effective_views[cache_key] = (0, view)
                return view

        with get_db_connection() as conn:
            row = conn.execute("SELECT version FROM scenarios WHERE id = ?", (scenario_id,)).fetchone()
        version = int(row["version"]) if row else -1

        cache_key = (network_id, scenario_id)
        with self._lock:
            cached = self._effective_views.get(cache_key)
            if cached is not None and cached[0] == version and version >= 0:
                return cached[1]

        edge_idx = self.get_edge_spatial_index(network_id)
        view = EffectiveGraphView(base_g, scenario_id, edge_spatial_index=edge_idx)
        with self._lock:
            self._effective_views[cache_key] = (version, view)
        return view

    def get_network_geojson(self, network_id: str, scenario_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Export network edges as a GeoJSON FeatureCollection for MapLibre layer rendering.
        Includes state (OPEN, BLOCKED, HIGH_RISK, RESTRICTED) from the active scenario.
        """
        base_g = self.get_base_graph(network_id)
        view = EffectiveGraphView(base_g, scenario_id)

        features: List[Dict[str, Any]] = []
        for u, v, k, data in base_g.edges(data=True, keys=True):
            u_node = base_g.nodes[u]
            v_node = base_g.nodes[v]
            coords = edge_geometry_to_coords(
                data,
                (float(u_node["x"]), float(u_node["y"])),
                (float(v_node["x"]), float(v_node["y"]))
            )

            state, reason = view.get_edge_state(u, v, k)
            penalty, is_restricted = view.get_edge_penalty(u, v, k)

            way_id = data.get("osmid")
            if isinstance(way_id, list):
                way_id = way_id[0] if way_id else None

            highway_raw = data.get("highway", "road")
            if isinstance(highway_raw, list):
                highway_raw = highway_raw[0] if highway_raw else "road"
            highway_str = str(highway_raw).lower()

            # Classify road hierarchy for distinct, high-clarity GIS map rendering
            if any(h in highway_str for h in ["motorway", "trunk", "primary"]):
                road_tier = "major"
            elif any(h in highway_str for h in ["secondary", "tertiary"]):
                road_tier = "secondary"
            elif any(h in highway_str for h in ["residential", "unclassified"]):
                road_tier = "residential"
            else:
                road_tier = "minor"  # service, living_street, alley, pathway, track, etc.

            features.append({
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": coords,
                },
                "properties": {
                    "u": u,
                    "v": v,
                    "key": k,
                    "way_id": way_id,
                    "name": str(data.get("name", "Unnamed Road")),
                    "highway": highway_str,
                    "road_tier": road_tier,
                    "is_minor": (road_tier == "minor"),
                    "length_m": round(float(data.get("length", 0.0)), 1),
                    "oneway": bool(data.get("oneway", False)),
                    "state": state,
                    "closure_reason": reason,
                    "risk_penalty": penalty,
                },
            })

        return {
            "type": "FeatureCollection",
            "features": features,
        }

    def get_street_index(self, network_id: str) -> List[Dict[str, Any]]:
        """
        Return cached list of unique named streets in the network for instant autocomplete search (<1ms).
        """
        with self._lock:
            if network_id in self._street_indexes:
                return self._street_indexes[network_id]

        G = self.get_base_graph(network_id)
        streets_map: Dict[str, Dict[str, Any]] = {}

        for u, v, k, data in G.edges(keys=True, data=True):
            name = data.get("name")
            if not name or not isinstance(name, str) or len(name.strip()) < 2:
                continue

            name_clean = name.strip()
            name_key = name_clean.lower()

            if name_key not in streets_map:
                u_node = G.nodes[u]
                hw = data.get("highway", "residential")
                if isinstance(hw, list):
                    hw = hw[0]
                streets_map[name_key] = {
                    "name": name_clean,
                    "lat": float(u_node.get("y", 0.0)),
                    "lon": float(u_node.get("x", 0.0)),
                    "highway": str(hw),
                }

        street_list = list(streets_map.values())
        with self._lock:
            self._street_indexes[network_id] = street_list
        return street_list


graph_manager = GraphManager()

