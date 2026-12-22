"""Script to create costs using the MRN for a localisation zoning system.

Spatial join to find nearest node from MRN for each centroid
Runs pgRouting (isochrones) for each node per centroid
"""

# pylint: disable=too-many-lines

##### IMPORTS #####

import functools
import gc
import logging
import pathlib
import time
import warnings
from abc import ABC, abstractmethod
from typing import Literal, cast

import caf.toolkit as ctk
import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pydantic
import sqlalchemy
from pydantic import dataclasses

##### CONSTANTS #####s

_NAME = pathlib.Path(__file__).stem
LOG = logging.getLogger(_NAME)
_CONFIG_FILE = pathlib.Path(__file__).with_suffix(".yml")


## Filtering where clauses ##
COST_SQL = """
        e.cost::float8 AS cost,
        e.reverse_cost::float8 AS reverse_cost
    """

TIME_COST_SQL = """
        CASE
            WHEN e.cost > 0
            THEN (
                e.cost * 3.6 /
                COALESCE(
                    s."avgspeed:forward",
                    s."avgspeed:backward"
                )
            )::float8
            ELSE -1
        END AS cost,
        CASE
            WHEN e.reverse_cost > 0
            THEN (
                e.reverse_cost * 3.6 /
                COALESCE(
                    s."avgspeed:backward",
                    s."avgspeed:forward"
                )
            )::float8
            ELSE -1
        END AS reverse_cost
    """

CAR_DISTANCE_MAX_TRAVEL_COST = 50000  # meters (50 km)
CAR_TIME_MAX_TRAVEL_COST = 3600  # seconds (50 mins)
CAR_TIME_MAX_SPEED_M_PER_S = (
    31.29  # m/s (70 mph) upper-bound for time-radius conversion
)
NETWORK_RADIUS_BUFFER = 1.2

##### Classes #####

RouteType = Literal["distance", "time"]


class Mode(ABC):
    """Base class for mode-specific network routing parameters."""

    aliases: tuple[str, ...] = ()
    allowed_route_by: tuple[RouteType, ...] = ("distance",)

    def __init__(self, route_by: RouteType = "distance") -> None:
        normalized_route_by = route_by.lower()
        self.route_by = cast(RouteType, normalized_route_by)
        if self.route_by not in self.allowed_route_by:
            raise ValueError(
                f"route_by='{self.route_by}' is not supported for mode '{self.mode}'. "
                f"Allowed values: {', '.join(self.allowed_route_by)}"
            )

    @property
    @abstractmethod
    def mode(self) -> str:
        """Mode name used in database table names."""

    @property
    @abstractmethod
    def max_travel_cost(self) -> float:
        """Maximum path cost for pgr_drivingDistance."""

    @property
    @abstractmethod
    def network_radius(self) -> float:
        """Radius for pre-filtering network before routing."""

    @property
    def cost_query(self) -> str:
        """SQL fragment defining cost."""
        return COST_SQL

    @property
    def join_clause(self) -> str:
        """Optional SQL JOIN clause for getting speeds (for routing by time)."""
        return ""

    @property
    @abstractmethod
    def where_clause(self) -> str:
        """SQL WHERE clause for filtering allowed edges by mode."""

    @classmethod
    def matches(cls, mode: str) -> bool:
        """Return True if the provided mode maps to this class."""
        return mode.lower() in cls.aliases


class FootMode(Mode):
    """Walking mode configuration."""

    aliases = ("foot", "walk")

    @property
    def mode(self) -> str:
        return "foot"

    @property
    def max_travel_cost(self) -> float:
        return 20000

    @property
    def network_radius(self) -> float:
        return self.max_travel_cost * NETWORK_RADIUS_BUFFER

    @property
    def where_clause(self) -> str:
        return "e.foot <> 'no' AND e.rail = 'no'"


class CarMode(Mode):
    """Car mode configuration."""

    aliases = ("car", "drive")
    allowed_route_by = ("distance", "time")

    @property
    def mode(self) -> str:
        return "car"

    @property
    def max_travel_cost(self) -> float:
        if self.route_by == "time":
            return CAR_TIME_MAX_TRAVEL_COST
        return CAR_DISTANCE_MAX_TRAVEL_COST

    @property
    def network_radius(self) -> float:
        if self.route_by == "time":
            return (
                self.max_travel_cost
                * CAR_TIME_MAX_SPEED_M_PER_S
                * NETWORK_RADIUS_BUFFER
            )
        return self.max_travel_cost * NETWORK_RADIUS_BUFFER

    @property
    def where_clause(self) -> str:
        return """
        e.rail = 'no' AND e.highway IN (
            'motorway',
            'motorway_link',
            'trunk',
            'trunk_link',
            'primary',
            'primary_link',
            'secondary',
            'secondary_link',
            'tertiary',
            'tertiary_link',
            'unclassified',
            'residential'
        )
    """

    @property
    def cost_query(self) -> str:
        """Return distance-based or time-based cost SQL for cars."""
        if self.route_by == "time":
            return TIME_COST_SQL
        return COST_SQL

    @property
    def join_clause(self) -> str:
        """Extra JOINs for car routing SQL (time workflow hook)."""
        if self.route_by == "time":
            return "LEFT JOIN tfn.mrn_ntwk_transportlink s ON s.wayid = e.id"
        return ""


class BikeMode(Mode):
    """Cycling mode configuration."""

    aliases = ("bike", "cycle")

    @property
    def mode(self) -> str:
        return "bike"

    @property
    def max_travel_cost(self) -> float:
        return 50000

    @property
    def network_radius(self) -> float:
        return self.max_travel_cost * NETWORK_RADIUS_BUFFER

    @property
    def where_clause(self) -> str:
        return """
        e.rail = 'no' AND e.highway NOT IN (
            'motorway',
            'motorway_link'
            )
    """


def get_mode_config(mode: str, route_by: RouteType = "distance") -> Mode:
    """Return the mode configuration object from input mode string."""
    mode_classes: tuple[type[Mode], ...] = (FootMode, CarMode, BikeMode)
    for mode_class in mode_classes:
        if mode_class.matches(mode):
            return mode_class(route_by=route_by)
    raise ValueError(f"Unknown mode: {mode}")


##### CLASSES & FUNCTIONS #####


@dataclasses.dataclass
class GeoFile:
    """Class to store information needed for geodata from a shapefile."""

    name: str
    path: pathlib.Path
    id_col: str

    def validate(self) -> None:
        """Check the file contains the id column."""
        if not self.path.is_file():
            raise FileNotFoundError(self.path)

        gpd.read_file(self.path, rows=2, columns=[self.id_col])

    def read(self) -> gpd.GeoDataFrame:
        """Read the full file."""
        return gpd.read_file(self.path, engine="pyogrio")


@dataclasses.dataclass
class Zones(GeoFile):
    """GeoFile class for the zones shapefile."""

    zone_name_col: str
    zone_system_col: str
    internal_zone_system: str

    @property
    def columns(self) -> list[str]:
        """List of the data columns in the zones shapefile."""
        return [self.id_col, self.zone_name_col, self.zone_system_col]

    def validate(self) -> None:
        """Check the file contains the right columns."""
        if not self.path.is_file():
            raise FileNotFoundError(self.path)

        gpd.read_file(self.path, rows=2, columns=self.columns)

    def internal_zones(self) -> gpd.GeoDataFrame:
        """Filter to internal zones."""
        zones = self.read()
        return zones[zones[self.zone_system_col] == self.internal_zone_system]


@dataclasses.dataclass
class DatabaseConfig:
    """Connection parameters for PostGIS database."""

    username: str
    password: str
    host: str
    database: str
    port: int
    driver: str = "postgresql"

    def create_url(self) -> sqlalchemy.URL:
        """Create database URL from config parameters."""
        return sqlalchemy.URL.create(
            self.driver,
            username=self.username,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.database,
            query={"application_name": "costs"},
        )

    def create_engine(self, **kwargs) -> sqlalchemy.Engine:
        """Create database engine from given database parameters.

        Parameters
        ----------
        kwargs
            Keyword arguments passed directly to :func:`sqlalchemy.create_engine`.
        """
        plugins = kwargs.pop("plugins", ["geoalchemy2"])

        return sqlalchemy.create_engine(self.create_url(), plugins=plugins, **kwargs)


class _Config(ctk.BaseConfig):
    """Config for running localisation costs script."""

    output_path: pydantic.DirectoryPath
    mode: str
    route_by: RouteType = "distance"
    zones: Zones
    centroids: GeoFile
    database: DatabaseConfig

    @functools.cached_property
    def output_folder(self) -> pathlib.Path:
        """Folder to save outputs to."""
        folder = self.output_path / self.mode / f"{self.zones.name}_costs"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @functools.cached_property
    def mode_config(self) -> Mode:
        """Mode-specific parameters represented as a class instance."""
        return get_mode_config(self.mode, self.route_by)


def write_centroids_to_db(
    zones: Zones, centroids: GeoFile, conn: sqlalchemy.Connection
):
    """Function to write the centroids within the internal zoning area to database."""
    # Load data
    local_zones = zones.internal_zones()
    centroids_gdf = centroids.read()

    # Check if there are missing centroids
    attr_join = local_zones.merge(
        centroids_gdf,
        how="left",
        left_on=zones.zone_name_col,
        right_on=centroids.id_col,
    )
    if len(attr_join[attr_join.isna().any(axis=1)]) > 0:
        LOG.info("There are missing centroids from the localised zones.")

    # Filter centroids to internal area
    local_centroids = centroids_gdf.merge(
        local_zones.drop(columns=local_zones.geometry.name),
        how="inner",
        left_on=centroids.id_col,
        right_on=zones.zone_name_col,
    )

    # Store the centroids in the postgis db (temporary)
    local_centroids.to_postgis(
        f"centroids_{zones.name}", conn, if_exists="replace", schema="tfn"
    )


def create_network_costs(
    mode_config: Mode, zone_name: str, conn: sqlalchemy.Connection
) -> None:
    """Function to create distance costs on the mrn network.

    It expects a table on the database with OA centroids (population weighted).

    The first query will create a table node_centroids with the nodes nearest to each centroid,
    these must be at the start or end of an edge or they might not be picked up by pgr.

    The second query will run the pgr driving distance function to find the cost to each
    point (node) that is reachable within the distance of the max_travel_cost parameter.
    It uses a subset of the edge table within the network_radius of each node_centroid.
    Option 'directed' == True detects cost and reverse_cost.
    If reverse_cost is -1 it considers the edge as one-way.

    Then the result is joined back to the node_centroid table to keep only the reachable nodes
    that correspond to an OA centroid.
    """

    # Start committing to db
    trans = conn.begin()

    # Create table with nodes nearest to centroids
    node_centroids_query = f"""
        DROP TABLE IF EXISTS tfn.node_centroids_{zone_name};
        CREATE TABLE tfn.node_centroids_{zone_name} AS
        SELECT
            c.zone_id AS centroid_id,
            n.nodeid AS node_id,
            n.dist,
            n.geom
        FROM tfn.centroids_{zone_name} c
        CROSS JOIN LATERAL (
            SELECT n.nodeid, n.geom, n.geom <-> c.geometry AS dist
            FROM tfn.node_table AS n
            WHERE EXISTS (
                SELECT 1
                FROM tfn.edge_table e
                WHERE (e.source = n.nodeid
                OR e.target = n.nodeid)
                AND {mode_config.where_clause}
            )
            ORDER BY dist
            LIMIT 1
        ) n;
        """
    conn.execute(sqlalchemy.text(node_centroids_query))

    # Create isochrones
    isochrones_query = f"""
        DROP TABLE IF EXISTS tfn.{mode_config.mode}_isochrones_{zone_name};
        CREATE TABLE tfn.{mode_config.mode}_isochrones_{zone_name} AS
        SELECT * FROM tfn.node_centroids_{zone_name} n
        CROSS JOIN LATERAL pgr_drivingDistance(
            format('
            SELECT 
                e.id,
                e.source::int4 AS source,
                e.target::int4 AS target,
                {mode_config.cost_query}
            FROM tfn.edge_table e
            {mode_config.join_clause}
            WHERE
                {mode_config.where_clause.replace("'", "''")}
            AND
                st_dwithin(
                    e.geometry,
                    st_geomfromtext(''%s'', %s),
                    {mode_config.network_radius}
                )',
                ST_AsText(n.geom),
                ST_SRID(n.geom)
                )::text,
            array[n.node_id],
            {mode_config.max_travel_cost},
            directed => {str(mode_config.mode == "car").lower()}
            ) as route;

        DROP TABLE IF EXISTS tfn.{mode_config.mode}_isochrones_centroids_{zone_name};
        CREATE TABLE tfn.{mode_config.mode}_isochrones_centroids_{zone_name} AS
        SELECT 
            a.centroid_id as start_centroid,
            a.node_id as start_node,
            a.node as target_node,
            a.seq,
            a.depth,
            a.start_vid,
            a.pred,
            a.edge,
            a.cost,
            a.agg_cost,
            b.centroid_id as target_centroid,
            b.dist as node_centroid_dist,
            b.geom
        FROM tfn.{mode_config.mode}_isochrones_{zone_name} a
        INNER JOIN (
            SELECT * FROM tfn.node_centroids_{zone_name}
        ) b
        ON a.node = b.node_id;
    """
    conn.execute(sqlalchemy.text(isochrones_query))

    # Commit to db
    trans.commit()


def create_crowfly_matrix(conn: sqlalchemy.Connection, zone_name: str) -> pd.DataFrame:
    """Create matrix with crow-fly distances using point locations."""
    centroids = gpd.read_postgis(
        f"SELECT centroid_id, geom FROM tfn.node_centroids_{zone_name}",
        conn,
        geom_col="geom",
        index_col="centroid_id",
    )

    crow_matrix = (
        centroids.geometry.apply(centroids.distance).sort_index().sort_index(axis=1)
    )

    return crow_matrix


def check_reverse_cost(matrix: pd.DataFrame) -> None:
    """Check if the two halves of the matrix are identical (10 decimals)."""
    # Check that costs are the same both ways
    rounded = matrix.round(10)
    diff_matrix = rounded - rounded.T
    diff = diff_matrix.stack().sum()
    if diff != 0:
        warnings.warn(
            "The costs A->B and B->A are not the same, for walk/cycle they should be, "
            "for car they can be different.",
            RuntimeWarning,
            stacklevel=2,
        )


def get_largest_factors(ratio_matrix: pd.DataFrame, n: int = 5) -> pd.DataFrame:
    """Extract the OD pairs with the highest wiggle factor."""
    stack = ratio_matrix.stack().reset_index()
    stack.columns = ["origin", "target", "value"]

    stack["o_min"] = stack[["origin", "target"]].min(axis=1)
    stack["o_max"] = stack[["origin", "target"]].max(axis=1)

    topn = (
        stack[stack["origin"] != stack["target"]]
        .drop_duplicates(["o_min", "o_max"])
        .nlargest(n, "value")
    )

    return topn[["origin", "target", "value"]]


def create_scatterplot(
    network_matrix: pd.DataFrame,
    crowfly_matrix: pd.DataFrame,
    wiggle_factor: float,
    output_folder: pathlib.Path,
) -> None:
    """Create a scatterplot comparing the network matrix with the crow-fly matrix."""
    # only where you have real network values
    mask = network_matrix.notna()

    x = cast(pd.Series, crowfly_matrix[mask].stack())
    y = cast(pd.Series, network_matrix[mask].stack())

    plt.scatter(x, y, alpha=0.05)

    # perfect straight-line relationship
    max_val = float(np.nanmax(x.to_numpy(dtype=float)))
    plt.plot([0, max_val], [0, max_val], color="grey", linestyle="--", label="1:1")

    # your average factor line
    plt.plot(
        [0, max_val],
        [0, max_val * wiggle_factor],
        color="red",
        label=f"factor = {wiggle_factor:.2f}",
    )

    plt.xlabel("Crow-fly distance")
    plt.ylabel("Network distance")
    plt.legend()
    plt.savefig(output_folder / "scatterplot.png")


def calc_wiggle_factor(
    network_matrix: pd.DataFrame, crow_matrix: pd.DataFrame
) -> float:
    """Function to calculate a wiggle factor to apply to the crow-fly distance matrix."""
    ratio_matrix = network_matrix / crow_matrix
    ratio_values = ratio_matrix.stack()
    if not isinstance(ratio_values, pd.Series):
        raise TypeError("Expected ratio_matrix.stack() to return a pandas Series.")
    avg_wiggle_factor = float(np.nanmean(ratio_values.to_numpy(dtype=float)))
    if ratio_values.min() < 1:
        raise ValueError(
            "The minimum ratio between mrn matrix and crow-fly matrix is smaller than 1."
        )

    LOG.info(
        "The wiggle factor (mean) is %.2f and the median is %.2f. "
        "The min is %.2f and the max is %.2f.",
        ratio_values.mean(),
        ratio_values.median(),
        ratio_values.min(),
        ratio_values.max(),
    )
    top5 = get_largest_factors(ratio_matrix)
    LOG.info("The largest factors are for the following ID pairs: %s", top5)

    return avg_wiggle_factor


def count_bin_values(final_matrix: pd.DataFrame) -> pd.Series:
    """Function to count values in normits distance bins, write to log file."""
    # Count bins
    final_values = cast(pd.Series, final_matrix.stack())
    max_distance_km = float(np.nanmax(final_values.to_numpy(dtype=float)) / 1000)
    bins = [0.0, 1.0, 2.0, 5.0, 9.0, 14.0, 20.0, max_distance_km]
    labels = ["0-1", "1-2", "2-5", "5-9", "9-14", "14-20", ">20"]
    long_matrix = cast(pd.Series, final_matrix.stack()) / 1000
    distance_bins = pd.cut(
        long_matrix,
        bins=bins,
        labels=labels,
        include_lowest=True,
    )
    distance_bin_counts = distance_bins.value_counts().sort_index()
    LOG.info("The value counts in each distance bin are: %s", distance_bin_counts)

    return distance_bin_counts


def create_final_matrix(
    conn: sqlalchemy.Connection,
    network_matrix: pd.DataFrame,
    zone_name: str,
    output_folder: pathlib.Path,
) -> None:
    """Function to create final cost matrix.

    The final matrix will consist of costs from the network matrix where they exist,
    and crow-fly costs multiplied with a wiggle factor where there are no network costs.
    It writes all matrices and summary statistics to the given output folder.
    It also writes a scatterplot to that folder.

    The crow-fly costs are calculated for internal zones only, using the centroid ids and
    the spatial position of the network nodes linked to the centroids (nearest).
    The function could be adapted to include external zones for crow-fly costs,
    which would require using the centroid positions instead of the network node
    positions (see module external_costs.py).
    """

    crow_matrix = create_crowfly_matrix(conn, zone_name)

    wiggle_factor = calc_wiggle_factor(network_matrix, crow_matrix)

    # Fill the missing values in mrn_matrix with the estimated distances
    final_matrix = network_matrix.reindex_like(crow_matrix)
    mask = network_matrix.isna()
    final_matrix = final_matrix.where(~mask, crow_matrix * wiggle_factor)

    # Check diagonal for zeros
    diag_sum = np.diag(final_matrix).sum()
    if diag_sum != 0:
        warnings.warn(
            f"The diagonal (intrazonal costs) should be zero but it is: {diag_sum}",
            RuntimeWarning,
            stacklevel=2,
        )

    # Write some stats to excel
    final_matrix_description = cast(pd.Series, final_matrix.stack()).describe()
    distance_bin_counts = count_bin_values(final_matrix)
    # Summary Excel
    summary_path = output_folder / "summary.xlsx"
    with pd.ExcelWriter(summary_path) as writer:
        distance_bin_counts.to_frame(name="count").to_excel(
            writer, sheet_name="distance_bins"
        )
        final_matrix_description.to_frame(name="value").to_excel(
            writer, sheet_name="final_matrix_description"
        )

    # Visualisation
    create_scatterplot(network_matrix, crow_matrix, wiggle_factor, output_folder)

    # Meters to kilometers
    network_matrix /= 1000
    crow_matrix /= 1000
    final_matrix /= 1000

    # Write matrices
    network_matrix.to_csv(output_folder / "network_matrix.csv")
    crow_matrix.to_csv(output_folder / "crow_matrix.csv")
    final_matrix.to_csv(output_folder / "internal_combined_cost_matrix.csv")


def insert_network_costs(
    network_costs: gpd.GeoDataFrame,
    conn: sqlalchemy.engine.Connection,
    table_name_costs: str,
) -> None:
    """Insert network costs into the final cost table."""
    output = network_costs[
        ["start_centroid", "target_centroid", "start_node", "target_node", "agg_cost"]
    ].copy()
    output["travel_time_sec"] = pd.Series(dtype=float)
    output = output.rename(
        columns={
            "agg_cost": "distance_m",
        }
    )
    output.to_sql(
        table_name_costs.split(".")[1],
        conn,
        schema=table_name_costs.split(".")[0],
        if_exists="replace",
        index=False,
    )
    conn.commit()


def create_time_isochrones_distance_table(
    mode_config: Mode,
    zone_name: str,
    conn: sqlalchemy.engine.Connection,
) -> str:
    """Create isochrones table with edge distances for time-based routing."""
    table_name = f"tfn.{mode_config.mode}_isochrones_distance_{zone_name}"
    source_table = f"tfn.{mode_config.mode}_isochrones_{zone_name}"
    index_name = f"{mode_config.mode}_isochrones_distance_{zone_name}_start_vid_idx"
    query = f"""
        DROP TABLE IF EXISTS {table_name};
        CREATE TABLE {table_name} AS
        SELECT
            i.start_vid,
            i.node,
            i.pred,
            i.edge,
            i.agg_cost,
            COALESCE(e.length::float8, 0.0) AS edge_distance
        FROM {source_table} i
        LEFT JOIN tfn.edge_table e
            ON i.edge = e.id;

        CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} (start_vid);
    """
    conn.execute(sqlalchemy.text(query))
    conn.commit()
    return table_name


# Functions for getting distance cost (aggregated) when routed by time
def get_distance(
    node: int,
    pred_lookup: dict,
    edge_distance_lookup: dict,
    agg_distance: dict,
) -> float:
    """
    Calculate cumulative distance from the origin to a node.

    Distances already calculated are stored in agg_distance
    and reused.
    """

    path = []
    current = node

    # Walk backwards until we find a node whose
    # cumulative distance is already known (origin).
    while current not in agg_distance:
        path.append(current)
        current = pred_lookup[current]

    # Get the known cumulative distance
    distance = agg_distance[current]

    # Walk forwards through the stored path,
    # aggregating and caching distances
    while path:
        current = path.pop()

        distance += edge_distance_lookup[current]
        agg_distance[current] = distance

    return distance


def calculate_agg_distances(
    tree: pd.DataFrame,
    start_vid: int,
) -> pd.DataFrame:
    """
    Calculate distance along the fastest route for
    every node in a shortest-path tree (pg_drivingDistance output).
    """

    pred_lookup = dict(zip(tree["node"], tree["pred"]))

    edge_distance_lookup = dict(zip(tree["node"], tree["edge_distance"]))

    agg_distance = {start_vid: 0.0}

    tree["agg_distance"] = tree["node"].apply(
        lambda node: get_distance(
            node,
            pred_lookup,
            edge_distance_lookup,
            agg_distance,
        )
    )

    return tree


def write_distance_per_origin(
    network_costs: pd.DataFrame,
    conn: sqlalchemy.engine.Connection,
    table_name_isochrones: str,
    table_name_costs: str,
) -> None:
    """
    Loop through origins to calculate distance along the fastest route for each OD pair.
    Write to database.
    """
    overall_start = time.perf_counter()

    origins = network_costs["start_vid"].unique()
    for i, start_vid in enumerate(origins, start=1):
        LOG.info("Processing start_vid %d (%d/%d)", start_vid, i, len(origins))

        query_start = time.perf_counter()

        # Retrieve the shortest-path tree (isochrones) for the current origin (start_vid)
        query = f"""
                SELECT
                    start_vid,
                    node,
                    pred,
                    edge,
                    edge_distance,
                    agg_cost
                FROM {table_name_isochrones}
                WHERE start_vid = {start_vid} -- ONE ORIGIN ONLY
        """
        tree = pd.read_sql(query, conn, params={"start_vid": start_vid})
        tree = calculate_agg_distances(tree, start_vid)

        # filter the tree to origin-destination pairs we are intested in
        od = network_costs.loc[
            network_costs["start_vid"] == start_vid,
            [
                "start_centroid",
                "target_centroid",
                "start_node",
                "target_node",
                "agg_cost",
            ],
        ].copy()
        od = od.merge(
            tree[["node", "agg_distance"]].drop_duplicates(subset="node"),
            left_on="target_node",
            right_on="node",
            how="left",
        )

        output = od[
            [
                "start_centroid",
                "target_centroid",
                "start_node",
                "target_node",
                "agg_cost",
                "agg_distance",
            ]
        ].copy()
        output = output.rename(
            columns={
                "agg_cost": "travel_time_sec",
                "agg_distance": "distance_m",
            }
        )
        missing = output["distance_m"].isna().sum()
        if missing:
            LOG.warning(
                "%d rows have NULL distance_m for start_vid %d",
                missing,
                start_vid,
            )

        # write output to final table
        output.to_sql(
            table_name_costs.split(".")[1],
            conn,
            schema=table_name_costs.split(".")[0],
            if_exists="append",
            index=False,
        )
        conn.commit()

        timing_info = {
            "query_time": time.perf_counter() - query_start,
            "elapsed": time.perf_counter() - overall_start,
        }
        timing_info["avg_time"] = timing_info["elapsed"] / i
        timing_info["remaining"] = len(origins) - i

        del tree
        del od
        del output
        gc.collect()

        LOG.info(
            "For %d: "
            "Query time: %.2f sec, Elapsed: %.2f sec, Avg time: %.2f sec, Remaining: %d, "
            "ETA: %.2f sec",
            start_vid,
            timing_info["query_time"],
            timing_info["elapsed"],
            timing_info["avg_time"],
            timing_info["remaining"],
            timing_info["remaining"] * timing_info["avg_time"],
        )


def create_cost_table(
    name: str,
    conn: sqlalchemy.engine.Connection,
) -> None:
    """Create the final cost table."""
    create_table_sql = f"""
        DROP TABLE IF EXISTS {name};
        CREATE TABLE {name} (
            start_centroid       text,
            target_centroid      text,
            start_node			 bigint,
            target_node			 bigint,
            travel_time_sec      float8,
            distance_m           float8
        );
    """
    conn.execute(sqlalchemy.text(create_table_sql))
    conn.commit()


def main() -> None:
    """Create costs for localisation zones."""
    parameters = _Config.load_yaml(_CONFIG_FILE)
    details = ctk.ToolDetails(_NAME, "0.1.0")
    log_file = pathlib.Path(parameters.output_folder / f"{_NAME}.log")

    with ctk.LogHelper(_NAME, details, log_file=log_file):
        LOG.debug("Config\n%s", parameters.to_yaml())
        mode_config = parameters.mode_config

        # Connect to DB
        engine = parameters.database.create_engine()
        with engine.connect() as conn:
            ## Select centroids and write to db
            write_centroids_to_db(parameters.zones, parameters.centroids, conn)

            ## Create the network costs using mrn (<20kms)
            LOG.info(
                "Creating network costs on the database, this might take several hours."
            )
            create_network_costs(mode_config, parameters.zones.name, conn)
            # this takes about 2.5 hrs for Cumbria OA level 20km
            LOG.info("Finished creating network costs.")

            network_costs = gpd.read_postgis(
                f"SELECT * FROM tfn.{mode_config.mode}_isochrones_centroids_"
                f"{parameters.zones.name}",
                conn,
                geom_col="geom",
            )

            # create and write to final table
            final_table_name = (
                f"tfn.{mode_config.mode}_costs_{parameters.zones.name}_meters"
            )
            create_cost_table(final_table_name, conn)
            if mode_config.route_by == "time":
                table_name_isochrones_distance = create_time_isochrones_distance_table(
                    mode_config,
                    parameters.zones.name,
                    conn,
                )
                write_distance_per_origin(
                    network_costs.drop(columns=["geom"]),
                    conn,
                    table_name_isochrones=table_name_isochrones_distance,
                    table_name_costs=final_table_name,
                )
            else:
                insert_network_costs(
                    network_costs.drop(columns=["geom"]), conn, final_table_name
                )

            final_costs = pd.read_sql_table(
                table_name=final_table_name.split(".")[1],
                con=conn,
                schema=final_table_name.split(".", maxsplit=1)[0],
            )
            for column in ("start_centroid", "target_centroid"):
                final_costs[column] = final_costs[column].astype(
                    network_costs[column].dtype
                )

            # Network matrix
            network_matrix = (
                final_costs.pivot(
                    index="start_centroid",
                    columns="target_centroid",
                    values="distance_m",
                )
                .sort_index()
                .sort_index(axis=1)
            )
            check_reverse_cost(network_matrix)

            create_final_matrix(
                conn, network_matrix, parameters.zones.name, parameters.output_folder
            )


##### MAIN #####
if __name__ == "__main__":
    main()
