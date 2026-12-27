import ast
from pathlib import Path
from types import SimpleNamespace

from vezina.services.cogs import loaded_cog

SRC = Path(__file__).resolve().parents[2] / "src" / "vezina"


def test_loaded_cog_by_name():
    jar = object()
    bot = SimpleNamespace(get_cog={"SwearJar": jar}.get)
    assert loaded_cog(bot, "SwearJar") is jar
    assert loaded_cog(bot, "Stocks") is None
    assert loaded_cog(SimpleNamespace(), "SwearJar") is None  # a stand-in without cogs


def runtime_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    """The imports that run: all but those under `if TYPE_CHECKING:`."""
    for_pyright = {
        id(n)
        for block in ast.walk(tree)
        if isinstance(block, ast.If) and ast.unparse(block.test) == "TYPE_CHECKING"
        for statement in block.body
        for n in ast.walk(statement)
    }
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom)) and id(n) not in for_pyright
    ]


def class_like(name: str) -> bool:
    return name[:1].isupper() and not name.isupper()


def cog_package(path: Path) -> str | None:
    """`vezina.cogs.<name>` when `path` is a module of that cog package (an
    extension split into modules: they import one another, loaded with it)."""
    parts = path.relative_to(SRC).parts
    return f"vezina.cogs.{parts[1]}" if len(parts) > 2 and parts[0] == "cogs" else None


def test_only_a_cog_package_s_own_modules_are_exempt():
    assert cog_package(SRC / "cogs" / "moderation" / "buttons.py") == "vezina.cogs.moderation"
    assert cog_package(SRC / "cogs" / "moderation" / "__init__.py") == "vezina.cogs.moderation"
    assert cog_package(SRC / "cogs" / "skrum.py") is None
    assert cog_package(SRC / "services" / "cogs.py") is None


def test_no_cog_class_or_module_is_imported_at_run_time():
    """load_extension runs a cog module anew, so a class (or module) imported
    from it can be another copy than the loaded cog's: services.cogs. Modules
    of one cog package may import one another."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        package = cog_package(path)
        for node in runtime_imports(ast.parse(path.read_text())):
            if (
                package is not None
                and isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith(f"{package}.")
            ):
                continue
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names if a.name.startswith("vezina.cogs.")]
            elif node.module == "vezina.cogs":
                names = [a.name for a in node.names]  # a cog module itself
            elif (node.module or "").startswith("vezina.cogs."):
                names = [a.name for a in node.names if class_like(a.name)]
            else:
                names = []
            found += [f"{path.relative_to(SRC)}:{node.lineno} {n}" for n in names]
    assert found == []


def test_cogs_are_looked_up_only_through_loaded_cog():
    found = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in sorted(SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Attribute) and node.attr == "get_cog"
    ]
    assert found == []
