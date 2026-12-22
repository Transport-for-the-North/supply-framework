"""Entry-point for running supply-framework processes."""

##### IMPORTS #####

import logging
import pathlib
import warnings
from typing import Annotated, Literal

import caf.toolkit as ctk
import typer

import supply
from supply import setup

##### CONSTANTS #####

_NAME = supply.__package__
LOG = logging.getLogger(__name__)
_LOG_FILE = pathlib.Path(f"{_NAME}.log")

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
_LOG_LEVEL: LogLevel = "INFO"

##### CLASSES & FUNCTIONS #####

app = typer.Typer()


def set_up_logging(
    ctx: typer.Context,
    log_level: LogLevel = _LOG_LEVEL,
    log_file: pathlib.Path = _LOG_FILE,
) -> None:
    """Set up logging if log level is given."""
    if log_level is None:
        return

    details = ctk.ToolDetails(_NAME, supply.__version__)
    with warnings.catch_warnings(action="ignore", category=ctk.log_helpers.LoggingWarning):
        log = ctk.LogHelper(_NAME, details, console=False, log_file=log_file)

    log.add_console_handler(log_level=logging.getLevelNamesMapping()[log_level])
    ctx.with_resource(log)


def version_callback(value: bool) -> None:
    """Print version and exit."""
    if value:
        typer.echo(f"{_NAME} v{supply.__version__}")
        raise typer.Exit()


_DATABASE_OPTIONS = "Database Options"
_Username = Annotated[
    str,
    typer.Option(
        envvar="SUPPLY_DATABASE_USERNAME",
        help="Database username.",
        rich_help_panel=_DATABASE_OPTIONS,
    ),
]
_Password = Annotated[
    str,
    typer.Option(
        envvar="SUPPLY_DATABASE_PASSWORD",
        help="Database password.",
        rich_help_panel=_DATABASE_OPTIONS,
    ),
]
_DBName = Annotated[
    str,
    typer.Option(
        envvar="SUPPLY_DATABASE_NAME", help="Database name.", rich_help_panel=_DATABASE_OPTIONS
    ),
]
_DBPort = Annotated[
    int,
    typer.Option(
        envvar="SUPPLY_DATABASE_PORT", help="Database port.", rich_help_panel=_DATABASE_OPTIONS
    ),
]
_DBHost = Annotated[
    str,
    typer.Option(
        envvar="SUPPLY_DATABASE_HOST", help="Database host.", rich_help_panel=_DATABASE_OPTIONS
    ),
]


@app.callback()
def main(
    ctx: typer.Context,
    *,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version", help="Show version and exit", callback=version_callback, is_eager=True
        ),
    ] = None,
    log_level: Annotated[
        LogLevel,
        typer.Option(help="Log level to output to console", case_sensitive=False),
    ] = _LOG_LEVEL,
    log_file: Annotated[
        pathlib.Path, typer.Option(help="Path to save log file to")
    ] = _LOG_FILE,
    username: _Username = "postgres",
    password: _Password = "password",  # noqa: S107
    name: _DBName = "test",
    port: _DBPort = 5432,
    host: _DBHost = "localhost",
) -> None:
    """Set up logging for sub-commands."""
    del version
    set_up_logging(ctx, log_level, log_file)
    ctx.obj = {
        "database": setup.DatabaseParameters(
            host=host, name=name, username=username, password=password, port=port
        )
    }


main.__doc__ = supply.__doc__


@app.command()
def activate_extensions(ctx: typer.Context) -> None:
    """Activate required extensions in the database."""
    database: setup.DatabaseParameters = ctx.obj["database"]
    engine = database.create_engine()

    with engine.connect() as conn:
        setup.activate_extensions(conn)
        conn.commit()


@app.command()
def insert_geopackage(
    ctx: typer.Context,
    path: Annotated[pathlib.Path, typer.Argument(help="Path to GeoPackage to insert")],
    schema: Annotated[str, typer.Option(help="Database schema to insert into")] = "public",
    overwrite: Annotated[
        bool, typer.Option(help="Overwrite any data already in database tables.")
    ] = False,
) -> None:
    """Insert all layers from a GeoPackage into database."""
    database: setup.DatabaseParameters = ctx.obj["database"]
    setup.geopackage_to_postgis(path, database, schema=schema, overwrite=overwrite)


if __name__ == "__main__":
    app()
