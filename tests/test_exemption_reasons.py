"""The reasons that the mutation report prints for a function's exempted mutants."""

import pytest

from engsys.mutation import exemption_groups, reasons, strip_exemptions

PLAIN = "def a(x):\n    y = x + 1\n    return y * 2\n"


@pytest.mark.parametrize(
    "source",
    [
        # On the header line, above the function's first mutant.
        "def a(x):  # pragma: no mutate block - why\n    y = x + 1\n    return y * 2\n",
        # A range that opens before the function and closes after it.
        f"# pragma: no mutate start - why\n{PLAIN}# pragma: no mutate end\n",
        # A block comment above the function, at the module's level.
        f"import os\n\n\n# pragma: no mutate block - why\n{PLAIN}",
    ],
)
def test_a_reason_outside_the_mutants_lines_is_reported(source):
    assert reasons("sample.py", source) == {"x_a": ["why"]}


def test_a_comment_that_exempts_nothing_is_not_reported():
    source = (
        "def a(x):\n"
        "    # pragma: no mutate - alone on its line\n"
        "    y = x + 1  # pragma: no mutate - real\n"
        "    pass  # pragma: no mutate - nothing here\n"
        "    return y * 2\n"
    )
    assert reasons("sample.py", source) == {"x_a": ["real"]}


def test_each_function_gets_only_the_reasons_of_its_own_exemptions():
    source = (
        "def a(x):\n    return x + 1  # pragma: no mutate - first\n\n\n"
        "def b(x):\n"
        "    y = x + 1  # pragma: no mutate - second\n"
        "    return y * 2  # pragma: no mutate\n"
    )
    assert reasons("sample.py", source) == {
        "x_a": ["first"],
        "x_b": ["second", "no reason given"],
    }


def test_a_block_on_a_class_reaches_each_method():
    source = (
        "class C:  # pragma: no mutate block - generated\n"
        "    def a(self, x):\n        return x + 1\n\n"
        "    def b(self, x):\n        return x - 1\n"
    )
    assert sorted(reasons("sample.py", source).values()) == [["generated"], ["generated"]]


@pytest.mark.parametrize(
    ("start", "end", "reason"),
    [
        (" - opens", " - closes", "opens"),
        ("", " - closes", "closes"),
        ("", "", "no reason given"),
    ],
)
def test_a_range_is_one_exemption_with_one_reason(start, end, reason):
    source = (
        f"def a(x):\n    # pragma: no mutate start{start}\n    y = x + 1\n"
        f"    # pragma: no mutate end{end}\n    return y * 2\n"
    )
    assert exemption_groups(source) == [((2, 4), reason)]
    assert reasons("sample.py", source) == {"x_a": [reason]}


def test_each_end_closes_the_latest_open_start():
    source = (
        "# pragma: no mutate start - outer\n"
        "def a(x):\n"
        "    y = x + 1\n"
        "    # pragma: no mutate start - inner\n"
        "    z = y + 2\n"
        "    # pragma: no mutate end\n"
        "    return z * 3\n"
        "\n"
        "# pragma: no mutate end - outer close\n"
        "def b(x):\n"
        "    return x - 5\n"
    )
    assert exemption_groups(source) == [((4, 6), "inner"), ((1, 9), "outer")]
    assert reasons("sample.py", source) == {"x_a": ["inner", "outer"]}


def test_a_start_after_code_is_its_own_exemption_as_the_engine_reads_it():
    source = (
        "def a(x):\n"
        "    y = x + 1  # pragma: no mutate start - trailing\n"
        "    return y * 2  # pragma: no mutate end - other\n"
    )
    assert exemption_groups(source) == [((2,), "trailing"), ((3,), "other")]
    assert reasons("sample.py", source) == {"x_a": ["trailing", "other"]}


def test_strip_exemptions_keeps_the_comments_on_the_named_lines():
    source = "x = 1  # pragma: no mutate a\ny = 2  # pragma: no mutate b\n"
    blank = " " * len("# pragma: no mutate a")
    assert strip_exemptions(source, (2,)) == f"x = 1  {blank}\ny = 2  # pragma: no mutate b\n"
