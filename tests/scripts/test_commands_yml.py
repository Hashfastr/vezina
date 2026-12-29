from tests.scripts import load_script

commands_yml = load_script("commands_yml")


async def test_commands_yml_lists_the_commands_as_the_cogs_define_them():
    stale = "commands.yml is stale: run `uv run python scripts/commands_yml.py`"
    assert commands_yml.OUTPUT.read_text() == await commands_yml.render(), stale


def test_commands_yml_lists_every_macro_word_from_the_table():
    from vezina.macros.table import MACROS

    lines = commands_yml.macro_lines()
    assert lines[0] == "macros:"
    assert len(lines) - 1 == sum(len(m.words) for m in MACROS)
    assert '  "!bal": "Your /balance by DM"  # only when [parlays] enabled = true' in lines
    assert '  "!report": "Points to /report @user [message]"' in lines
