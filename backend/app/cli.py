"""Flask CLI commands (no database needed).

  flask --app wsgi check                       what data the backend can see
  flask --app wsgi set-role you@iiti.ac.in admin
"""
from __future__ import annotations

import click
from flask import current_app

from app.ext import data, users
from app.storage import effective_role


def register_cli(app):
    @app.cli.command("check")
    def check():
        """Show which data files were found."""
        d = current_app.config["DATA_DIR"]
        click.echo(f"DATA_DIR    : {d}  ({'found' if d.exists() else 'MISSING'})")
        click.echo(f"STORAGE_DIR : {current_app.config['STORAGE_DIR']}")
        cities = data().cities()
        click.echo(f"cities.geojson: {len(cities)} cities")
        for cid in data().city_ids_with_files():
            c = data().city(cid)
            click.echo(f"  {cid:20s} {len(c.wbs):5d} water bodies  {len(c.city_rows):4d} months  "
                       f"{len(c.rasters):2d} raster layers")
        if not cities:
            click.echo("No cities yet. Run in pipeline/:  python -m wbpipe boundaries --no-admin")

    @app.cli.command("set-role")
    @click.argument("email")
    @click.argument("role", type=click.Choice(["general", "iit", "admin", "auto"]))
    def set_role(email, role):
        """Give an email a role (creates the user if needed). 'auto' removes the override."""
        u = users().upsert(email, role_override=None if role == "auto" else role)
        click.echo(f"{u['email']}: role is now {effective_role(u)}")
