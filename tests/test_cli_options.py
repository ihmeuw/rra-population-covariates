import click
from click.testing import CliRunner

from rra_population_covariates import cli_options as clio


def test_obm_quadkey_options_parse() -> None:
    @click.command()
    @clio.with_obm_quadkey()
    @clio.with_obm_quadkey_prefix(["01", "02"])
    def command(obm_quadkey: str, obm_quadkey_prefix: str) -> None:
        click.echo(f"{obm_quadkey} {obm_quadkey_prefix}")

    result = CliRunner().invoke(
        command, ["--obm-quadkey", "012301", "--obm-quadkey-prefix", "01"]
    )

    assert result.exit_code == 0, result.output
    assert result.output == "012301 01\n"
