"""Use the parameter sources and exceptions of the active Typer parser."""

import click
import typer

if issubclass(typer.Context, click.Context):
    from click.core import ParameterSource
    from click.exceptions import ClickException, UsageError
else:
    # Typer 0.28 ships a separate Click implementation with its own enums.
    from typer._click.core import ParameterSource
    from typer._click.exceptions import ClickException, UsageError


def explicit_workspace(ctx: typer.Context) -> bool:
    return ctx.find_root().get_parameter_source("workspace") is ParameterSource.COMMANDLINE
