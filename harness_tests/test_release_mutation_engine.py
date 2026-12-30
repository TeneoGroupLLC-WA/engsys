"""The release comparison's adapter to the mutation engine's mutant names. It lives here,
not in tests/, because the mutation workspace refuses tests that name the engine."""

from pathlib import Path

from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.utils.format_utils import get_mutant_name

from engsys.release_mutation import engine_units

SOURCE = b"""def alpha(x):
    return x + 5


class Box:
    def size(self, x):
        return x * 2

    def other(self, x):
        return x - 1
"""


def test_engine_units_match_the_engines_own_names():
    path = "src/engsys/sample.py"
    names = [
        str(get_mutant_name(Path(path), raw))
        for raw in mutate_file_contents(path, SOURCE.decode()).mutant_names
    ]
    alpha = [name for name in names if engine_units(path, name, {("", "alpha")})]
    size = [name for name in names if engine_units(path, name, {("Box", "size")})]
    assert alpha and size and not set(alpha) & set(size)
    assert all(".x_alpha__" in name for name in alpha)
    assert len(alpha) + len(size) < len(names)
    assert not [name for name in names if engine_units(path, name, set())]
    assert not [
        name for name in names if engine_units("src/engsys/other.py", name, {("", "alpha")})
    ]
