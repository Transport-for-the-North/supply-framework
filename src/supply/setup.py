"""Setup the supply-framework database and import the datasets."""

##### IMPORTS #####

import dataclasses
import logging
import pathlib

import sqlalchemy
from osgeo import gdal

##### CONSTANTS #####

LOG = logging.getLogger(__name__)

REQUIRED_EXTENSIONS = ("postgis", "pgrouting")

##### CLASSES & FUNCTIONS #####


@dataclasses.dataclass(frozen=True)
class DatabaseParameters:
    """Parameters for connecting to a PostgreSQL database."""

    host: str
    name: str
    username: str
    password: str
    port: int = 5432

    @property
    def gdal_str(self) -> str:
        """GDAL PostgreSQL connection string, e.g. "PG:host=localhost dbname=mydb"."""
        return (
            f"PG:host={self.host} port={self.port} dbname={self.name}"
            f" user={self.username} password={self.password}"
        )

    @property
    def url(self) -> sqlalchemy.URL:
        """Database URL for parameters."""
        return sqlalchemy.URL.create(
            drivername="postgresql+psycopg",
            username=self.username,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.name,
        )

    def create_engine(self) -> sqlalchemy.Engine:
        """Create database engine with parameters."""
        return sqlalchemy.create_engine(self.url)


def activate_extensions(conn: sqlalchemy.Connection) -> None:
    """Activate database extensions required for the supply-framework.

    See :const:`REQUIRED_EXTENSIONS`.
    """
    stmt = "CREATE EXTENSION {ext_name};"
    for ext in REQUIRED_EXTENSIONS:
        conn.execute(sqlalchemy.text(stmt.format(ext_name=ext)))
    LOG.info(
        "Added %s extentions (%s) to %s",
        len(REQUIRED_EXTENSIONS),
        ", ".join(REQUIRED_EXTENSIONS),
        conn.engine.url,
    )


def geopackage_to_postgis(
    path: pathlib.Path,
    database: DatabaseParameters,
    schema: str = "public",
    overwrite: bool = False,
) -> None:
    """Import all layers from a GeoPackage into PostgreSQL/PostGIS."""
    if not path.is_file():
        raise FileNotFoundError(path)

    gdal.UseExceptions()

    source = gdal.OpenEx(str(path), gdal.OF_VECTOR)
    if source is None:
        raise RuntimeError(f"Cannot open GeoPackage: {path}")

    layers = [source.GetLayerByIndex(i).GetName() for i in range(source.GetLayerCount())]
    LOG.info("Found %s layers in %s: %s", len(layers), path.name, ", ".join(layers))

    options = gdal.VectorTranslateOptions(
        format="PostgreSQL",
        layers=layers,
        accessMode="overwrite" if overwrite else None,
        layerCreationOptions=[
            f"SCHEMA={schema}",
            "GEOMETRY_NAME=geom",
            "SPATIAL_INDEX=GIST",
        ],
    )

    with gdal.config_option("PG_USE_COPY", "YES"):
        result = gdal.VectorTranslate(database.gdal_str, str(path), options=options)
        if result is None:
            raise RuntimeError("GeoPackage import failed")

    LOG.info("Inserted %s layers into %s schema of %s", len(layers), schema, database.url)
