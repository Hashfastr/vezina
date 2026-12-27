from tests.scripts import load_script

commands_yml = load_script("commands_yml")


async def test_commands_yml_lists_the_commands_as_the_cogs_define_them():
    stale = "commands.yml is stale: run `uv run python scripts/commands_yml.py`"
    assert commands_yml.OUTPUT.read_text() == await commands_yml.render(), stale
