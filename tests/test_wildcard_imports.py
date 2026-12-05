"""Tests for ``scripts/wildcard_imports.py``.

Java sources are inline strings; the universe is the small pinned fixture
``tests/fixtures/wildcard_universe_mini.tsv``.  The module's ``git`` seam is
replaced by a fake that serves a dict of files, so no test touches a real
repository.
"""

import json
import subprocess
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Never

import pytest

import wildcard_imports as wi

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

type UniverseEnv = tuple[Path, Path, list[Path], list[str]]

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MINI = FIXTURES / "wildcard_universe_mini.tsv"

SRC = "src/main/java"


def cp(
    cmd: Sequence[str], stdout: str = "", stderr: str = "", rc: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, rc, stdout, stderr)


def universe() -> wi.Universe:
    return wi.load_universe(MINI)


def java(
    pkg: str, imports: Sequence[str], uses: Sequence[str] = (), name: str = "A", extra: str = ""
) -> str:
    """Return a compilation unit importing `imports` and mentioning every name in `uses`."""
    refs = ", ".join(f"{u}.class" for u in uses)
    body = f"    Object[] o = {{ {refs} }};\n" if uses else ""
    imp = "\n".join(imports)
    return f"package {pkg};\n\n{imp}\n\npublic class {name} {{\n{body}{extra}}}\n"


def path_of(pkg: str, name: str) -> str:
    return f"{SRC}/{pkg.replace('.', '/')}/{name}.java"


def rewrite(
    pkg: str,
    imports: Sequence[str],
    uses: Sequence[str] = (),
    others: Mapping[str, str] | None = None,
    name: str = "A",
    **kw: int,
) -> wi.Result:
    """Rewrite one file (plus optional {path: text} siblings); returns Result."""
    text = java(pkg, imports, uses, name)
    path = path_of(pkg, name)
    texts = {path: text, **(others or {})}
    env = wi.make_env(universe(), texts)
    return wi.rewrite_text(text, path, env, **kw)


def import_block(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith("import ")]


def fake_git(files: Mapping[str, str]) -> Callable[..., str]:
    """Return a `git` seam serving {path: text} for ls-tree and show."""

    def fake(_repo: str | Path, *args: str) -> str:
        if args[0] == "ls-tree":
            assert "-z" in args  # a quoted non-ASCII path must not reach the parser
            return "\0".join(sorted(files)) + "\0"
        if args[0] == "show":
            return files[args[1].split(":", 1)[1]]
        raise AssertionError(f"unexpected git call {args}")

    return fake


# ---------- source analysis ----------


def test_mask_source_blanks_comments_and_literals_keeping_lines() -> None:
    text = 'int a; // import x.Y;\n/* b\n c */ String s = "//no";\nchar c = \'"\';\n'
    code, docs = wi.mask_source(text)
    assert code.count("\n") == text.count("\n")
    assert "import" not in code
    assert "no" not in code
    assert "b" not in code.replace("int", "")
    assert docs == []


def test_javadoc_reference() -> None:
    text = (
        "package p;\n\nimport java.util.Set;\n\n/** See {@link Map} and "
        "{@see Optional}.\n * @throws IOException on failure\n */\nclass A {}\n"
    )
    src = wi.analyse("A.java", text)
    assert {"Map", "Optional", "IOException"} <= src.refs
    assert "Set" not in src.refs  # an import line is not a mention


def test_references_skip_names_after_a_dot() -> None:
    src = wi.analyse("A.java", "package p;\n\nclass A { Object x = Foo.Bar.baz(); }\n")
    assert "Foo" in src.refs
    assert "Bar" not in src.refs
    assert "baz" not in src.refs


def test_commented_import() -> None:
    text = (
        "package p;\n\n// import java.util.Map;\n/*\nimport java.util.Set;\n*/\n"
        "import java.util.List;\n\nclass A { List l; }\n"
    )
    src = wi.analyse("A.java", text)
    assert [i.qualifier for i in src.imports] == ["java.util.List"]


def test_trailing_comment() -> None:
    text = "package p;\n\nimport java.util.List; // why\n\nclass A {}\n"
    with pytest.raises(wi.UnusableInput, match=r"A\.java:3.*comment"):
        wi.analyse("A.java", text)


def test_second_statement_on_a_line() -> None:
    text = "package p;\n\nimport java.util.List; import java.util.Map;\n\nclass A {}\n"
    with pytest.raises(wi.UnusableInput, match=r"A\.java:3"):
        wi.analyse("A.java", text)


@pytest.mark.parametrize(
    "stmt",
    [
        "import java.util.Li-st;",
        "import java.util..List;",
        "import java.util.List",
        "import 1java.List;",
    ],
)
def test_bad_qualifier(stmt: str) -> None:
    text = f"package p;\n\n{stmt}\n\nclass A {{}}\n"
    with pytest.raises(wi.UnusableInput, match=r"A\.java:3"):
        wi.analyse("A.java", text)


def test_text_block_is_unusable() -> None:
    with pytest.raises(wi.UnusableInput, match="text blocks"):
        wi.analyse("A.java", 'package p;\nclass A { String s = """\nx"""; }\n')


def test_own_packages_reads_top_level_types() -> None:
    a = wi.analyse("a/A.java", "package p;\nclass A { class Inner {} }\ninterface B {}\n")
    b = wi.analyse("q/C.java", "package q;\nenum C { X }\n")
    assert wi.own_packages([a, b]) == {"p": {"A", "B"}, "q": {"C"}}


def test_member_names_lists_declared_members_only() -> None:
    code, _ = wi.mask_source(
        "package p;\npublic class C {\n  public static final int X = 1, Y;\n"
        "  static int f(int local, String arg) { int inner = 2; return inner; }\n"
        "  static class Nested { int deep; }\n}\n"
    )
    names = wi.member_names(code)
    assert {"X", "Y", "f", "Nested"} <= names
    assert not {"local", "arg", "inner", "deep", "static", "int"} & names


# ---------- universe file ----------


def test_universe_without_the_pin_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "u.tsv"
    bad.write_text("# wildcard-type-universe v1\n# runelite: 1.13.5\njava.util\tList\n")
    with pytest.raises(wi.UnusableInput, match=r"1\.13\.6"):
        wi.load_universe(bad)


def test_universe_with_a_wrong_first_line_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "u.tsv"
    bad.write_text("# runelite: 1.13.6\njava.util\tList\n")
    with pytest.raises(wi.UnusableInput, match="first line"):
        wi.load_universe(bad)


def test_rewrite_exits_2_on_an_unpinned_universe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "u.tsv"
    bad.write_text("# wildcard-type-universe v1\njava.lang\tObject\n")
    (tmp_path / SRC).mkdir(parents=True)
    (tmp_path / SRC / "A.java").write_text("class A {}\n")
    assert wi.main(["rewrite", "--repo", str(tmp_path), "--universe", str(bad)]) == 2
    assert "1.13.6" in capsys.readouterr().err


# ---------- clash-safe collapsing ----------


def test_list_clash() -> None:
    res = rewrite(
        "shortestpath",
        [
            "import java.awt.Color;",
            "import java.awt.Dimension;",
            "import java.util.ArrayList;",
            "import java.util.List;",
            "import java.util.Map;",
        ],
        uses=["Color", "Dimension", "ArrayList", "List", "Map"],
    )
    assert import_block(res.new) == [
        "import java.awt.*;",
        "import java.util.*;",
        "import java.util.List;",
    ]
    assert res.new.splitlines()[2:6] == [
        "import java.awt.*;",
        "import java.util.*;",
        "import java.util.List;",
        "",
    ]
    assert {"name": "List", "package": "java.util", "reason": "clash:java.awt"} in res.report[
        "kept_explicit"
    ]


def test_point_clash() -> None:
    res = rewrite(
        "shortestpath",
        [
            "import java.awt.Color;",
            "import java.awt.Dimension;",
            "import net.runelite.api.Client;",
            "import net.runelite.api.Player;",
            "import net.runelite.api.Point;",
        ],
        uses=["Color", "Dimension", "Client", "Player", "Point"],
    )
    assert import_block(res.new) == [
        "import java.awt.*;",
        "import net.runelite.api.*;",
        "import net.runelite.api.Point;",
    ]


def test_gameval_clash() -> None:
    res = rewrite(
        "shortestpath",
        [
            "import net.runelite.api.Client;",
            "import net.runelite.api.Player;",
            "import net.runelite.api.gameval.ItemID;",
            "import net.runelite.api.gameval.NpcID;",
            "import net.runelite.api.gameval.ObjectID;",
        ],
        uses=["Client", "Player", "ItemID", "NpcID", "ObjectID"],
    )
    assert import_block(res.new) == [
        "import net.runelite.api.*;",
        "import net.runelite.api.gameval.ItemID;",
        "import net.runelite.api.gameval.*;",
    ]


def test_package_below_the_clash_adjusted_threshold_stays_explicit() -> None:
    # gameval keeps ItemID (api has one) and is left with one name: all explicit
    res = rewrite(
        "shortestpath",
        [
            "import net.runelite.api.Client;",
            "import net.runelite.api.Player;",
            "import net.runelite.api.gameval.ItemID;",
            "import net.runelite.api.gameval.NpcID;",
        ],
        uses=["Client", "Player", "ItemID", "NpcID"],
    )
    assert import_block(res.new) == [
        "import net.runelite.api.*;",
        "import net.runelite.api.gameval.ItemID;",
        "import net.runelite.api.gameval.NpcID;",
    ]


def test_single_import_of_a_package_stays_explicit() -> None:
    imports = ["import java.util.List;", "import net.runelite.api.Client;"]
    res = rewrite("shortestpath", imports, uses=["List", "Client"])
    assert res.new == java("shortestpath", imports, ["List", "Client"])
    assert not res.changed


def test_own_package_shadow() -> None:
    others = {path_of("shortestpath.x", "Bar"): "package shortestpath.x;\nclass Bar {}\n"}
    for n in ("Bar", "Baz", "Qux"):
        others[path_of("shortestpath.y", n)] = f"package shortestpath.y;\nclass {n} {{}}\n"
    res = rewrite(
        "shortestpath.x",
        ["import shortestpath.y.Bar;", "import shortestpath.y.Baz;", "import shortestpath.y.Qux;"],
        uses=["Bar", "Baz", "Qux"],
        others=others,
    )
    assert import_block(res.new) == ["import shortestpath.y.Bar;", "import shortestpath.y.*;"]
    assert res.report["kept_explicit"][0]["reason"] == "own-package"


def test_java_lang_keep() -> None:
    res = rewrite(
        "shortestpath",
        ["import acme.util.Alpha;", "import acme.util.Beta;", "import acme.util.Number;"],
        uses=["Alpha", "Beta", "Number"],
    )
    assert import_block(res.new) == ["import acme.util.*;", "import acme.util.Number;"]
    assert res.report["kept_explicit"][0]["reason"] == "java.lang"


def test_java_lang_shadow_skip() -> None:
    # the file means java.lang.Number; acme.util.* would make it ambiguous
    imports = ["import acme.util.Alpha;", "import acme.util.Beta;"]
    res = rewrite("shortestpath", imports, uses=["Alpha", "Beta", "Number"])
    assert not res.changed
    assert res.report["skipped"] == [{"package": "acme.util", "reason": "java.lang:Number"}]


def test_nested_qualifier() -> None:
    imports = [
        "import java.util.AbstractMap.SimpleEntry;",
        "import java.util.AbstractMap.SimpleImmutableEntry;",
    ]
    res = rewrite("shortestpath", imports, uses=["SimpleEntry", "SimpleImmutableEntry"])
    assert not res.changed
    assert res.report["collapsed"] == []


def test_threshold_one_collapses_a_single_import() -> None:
    res = rewrite("shortestpath", ["import net.runelite.api.Client;"], uses=["Client"], threshold=1)
    assert import_block(res.new) == ["import net.runelite.api.*;"]


# ---------- existing wildcards ----------


def test_existing_wildcard_fold() -> None:
    res = rewrite(
        "shortestpath", ["import java.util.*;", "import java.util.Set;"], uses=["Set", "Map"]
    )
    assert import_block(res.new) == ["import java.util.*;"]


def test_existing_wildcard_expand() -> None:
    res = rewrite("shortestpath", ["import java.util.*;"], uses=["List"])
    assert import_block(res.new) == ["import java.util.List;"]
    assert res.report["expanded"] == [{"package": "java.util", "members": 1}]


def test_existing_wildcard_with_two_mentioned_members_is_unchanged() -> None:
    text = (
        "package shortestpath;\n\nimport java.util.*;\n\n/** Uses {@link Set}. */\n"
        "public class A { Object o = Map.class; }\n"
    )
    env = wi.make_env(universe(), {path_of("shortestpath", "A"): text})
    res = wi.rewrite_text(text, path_of("shortestpath", "A"), env)
    assert not res.changed  # Map and Set are both mentioned, so the wildcard resolves them


def test_javadoc_reference_keeps_a_wildcard_member_during_expansion() -> None:
    text = (
        "package shortestpath;\n\nimport java.util.*;\n\n/** Uses {@link Set}. */\n"
        "public class A {}\n"
    )
    env = wi.make_env(universe(), {path_of("shortestpath", "A"): text})
    res = wi.rewrite_text(text, path_of("shortestpath", "A"), env)
    assert import_block(res.new) == ["import java.util.Set;"]


def test_unresolved_wildcard() -> None:
    res = rewrite("shortestpath", ["import java.util.*;"], uses=["Color"])
    assert res.unresolved == ["java.util.*"]
    assert import_block(res.new) == []
    assert res.report["removed_unresolved"] == ["java.util"]


def test_ambiguous_wildcards() -> None:
    with pytest.raises(wi.UnusableInput, match="List is provided by both"):
        rewrite("shortestpath", ["import java.awt.*;", "import java.util.*;"], uses=["List"])


def test_expansion_keeps_a_name_that_would_clash() -> None:
    # java.util.* is existing; java.awt gets collapsed from singles; List is a
    # use of java.util's List, so it must stay explicit next to java.awt.*
    res = rewrite(
        "shortestpath",
        ["import java.awt.Color;", "import java.awt.Dimension;", "import java.util.*;"],
        uses=["Color", "Dimension", "List", "Map", "Set"],
    )
    assert import_block(res.new) == [
        "import java.awt.*;",
        "import java.util.*;",
        "import java.util.List;",
    ]


NESTED_SHADOW = (
    "package shortestpath;\n\nimport java.util.*;\n\n"
    "class A { class List {} java.util.List<String> l; }\n"
    "class Z { Map<String, String> m; List<String> q; }\n"
)


def rewrite_text_alone(
    text: str, pkg: str = "shortestpath", name: str = "A", **kw: int
) -> wi.Result:
    path = path_of(pkg, name)
    return wi.rewrite_text(text, path, wi.make_env(universe(), {path: text}), **kw)


def test_expansion_keeps_a_name_that_only_a_nested_type_shadows() -> None:
    # a nested List shadows the import inside A alone; Z still uses
    # java.util.List, so the expansion must keep it and the wildcard stays.
    res = rewrite_text_alone(NESTED_SHADOW)
    assert res.new == NESTED_SHADOW
    assert res.unresolved == []


def test_expansion_keeps_a_nested_shadowed_name_when_the_wildcard_is_replaced() -> None:
    text = NESTED_SHADOW.replace("List<String> q; }", "List<String> q; Set<String> s; }")
    res = rewrite_text_alone(text, threshold=4)
    assert import_block(res.new) == [
        "import java.util.List;",
        "import java.util.Map;",
        "import java.util.Set;",
    ]


def test_expansion_drops_a_name_that_a_nested_type_shadows_everywhere_it_is_used() -> None:
    # every mention of List lies inside A, whose nested List shadows the import
    text = (
        "package shortestpath;\n\nimport java.util.*;\n\n"
        "class A { class List {} List q; }\nclass Z { Map<String, String> m; "
        "Set<String> s; }\n"
    )
    res = rewrite_text_alone(text, threshold=3)
    assert import_block(res.new) == ["import java.util.Map;", "import java.util.Set;"]


def test_expansion_drops_a_name_that_a_top_level_type_shadows() -> None:
    text = (
        "package shortestpath;\n\nimport java.util.*;\n\n"
        "class List {}\nclass Z { Map<String, String> m; Set<String> s; List q; }\n"
    )
    res = rewrite_text_alone(text, threshold=3)
    assert import_block(res.new) == ["import java.util.Map;", "import java.util.Set;"]


# ---------- statics ----------

POH = (
    "package shortestpath.poh;\npublic class PohService {\n"
    "    public static final int POH_LANDING_X = 1;\n"
    "    public static final int POH_LANDING_Y = 2;\n"
    "    public static int other() { return 0; }\n}\n"
)
OTHER = (
    "package shortestpath.other;\npublic class Other {\n"
    "    public static final int A = 1;\n    public static final int B = 2;\n}\n"
)


def static_file(imports: Sequence[str]) -> str:
    return (
        "package shortestpath.pathfinder;\n\n"
        + "\n".join(imports)
        + "\n\npublic class T { int v = POH_LANDING_X + POH_LANDING_Y + A + B; }\n"
    )


def rewrite_static(imports: Sequence[str], **kw: int) -> wi.Result:
    text = static_file(imports)
    path = path_of("shortestpath.pathfinder", "T")
    texts = {
        path: text,
        path_of("shortestpath.poh", "PohService"): POH,
        path_of("shortestpath.other", "Other"): OTHER,
    }
    return wi.rewrite_text(text, path, wi.make_env(universe(), texts), **kw)


def test_static_collapse() -> None:
    res = rewrite_static(
        [
            "import static shortestpath.poh.PohService.POH_LANDING_X;",
            "import static shortestpath.poh.PohService.POH_LANDING_Y;",
        ]
    )
    assert import_block(res.new) == ["import static shortestpath.poh.PohService.*;"]
    assert res.report["static_collapsed"] == [
        {"class": "shortestpath.poh.PohService", "members": 2}
    ]


def test_single_static_import_stays() -> None:
    imports = ["import static shortestpath.poh.PohService.POH_LANDING_X;"]
    res = rewrite_static(imports)
    assert import_block(res.new) == imports


def test_static_two_classes() -> None:
    imports = [
        "import static shortestpath.other.Other.A;",
        "import static shortestpath.other.Other.B;",
        "import static shortestpath.poh.PohService.POH_LANDING_X;",
        "import static shortestpath.poh.PohService.POH_LANDING_Y;",
    ]
    res = rewrite_static(imports)
    assert import_block(res.new) == imports
    assert res.report["static_left_explicit"] == [
        {"class": "shortestpath.other.Other", "members": 2, "reason": "two-or-more-static-classes"},
        {
            "class": "shortestpath.poh.PohService",
            "members": 2,
            "reason": "two-or-more-static-classes",
        },
    ]
    totals = wi.summarize([res])["totals"]
    assert totals["static_groups_left_explicit"] == 2


def test_static_threshold_zero_disables_collapsing() -> None:
    imports = [
        "import static shortestpath.poh.PohService.POH_LANDING_X;",
        "import static shortestpath.poh.PohService.POH_LANDING_Y;",
    ]
    res = rewrite_static(imports, static_threshold=0)
    assert import_block(res.new) == imports
    assert res.report["static_left_explicit"] == []


def test_static_group_of_a_class_outside_the_tree_stays_explicit() -> None:
    text = (
        "package shortestpath;\n\nimport static java.lang.Math.max;\n"
        "import static java.lang.Math.min;\n\npublic class A { int v = max(1, min(2, 3)); }\n"
    )
    env = wi.make_env(universe(), {path_of("shortestpath", "A"): text})
    res = wi.rewrite_text(text, path_of("shortestpath", "A"), env)
    assert not res.changed
    assert res.report["static_left_explicit"][0]["reason"] == "class-not-in-tree"


def test_duplicate_import_lines_collapse_together() -> None:
    res = rewrite(
        "shortestpath",
        ["import java.awt.Color;", "import java.awt.Color;", "import java.awt.Dimension;"],
        uses=["Color", "Dimension"],
    )
    assert import_block(res.new) == ["import java.awt.*;"]


def test_duplicate_wildcards_fold_into_one() -> None:
    res = rewrite(
        "shortestpath", ["import java.util.*;", "import java.util.*;"], uses=["Map", "Set"]
    )
    assert import_block(res.new) == ["import java.util.*;"]


def test_static_group_next_to_an_existing_static_wildcard_stays_explicit() -> None:
    text = static_file(
        [
            "import static shortestpath.other.Other.*;",
            "import static shortestpath.poh.PohService.POH_LANDING_X;",
            "import static shortestpath.poh.PohService.POH_LANDING_Y;",
        ]
    )
    path = path_of("shortestpath.pathfinder", "T")
    texts = {
        path: text,
        path_of("shortestpath.poh", "PohService"): POH,
        path_of("shortestpath.other", "Other"): OTHER,
    }
    res = wi.rewrite_text(text, path, wi.make_env(universe(), texts))
    assert not res.changed
    assert res.report["static_left_explicit"] == [
        {"class": "shortestpath.poh.PohService", "members": 2, "reason": "existing-static-wildcard"}
    ]


def test_package_that_falls_below_the_threshold_reports_the_clashes_it_still_has() -> None:
    res = rewrite(
        "shortestpath",
        [
            "import java.util.List;",
            "import java.util.Map;",
            "import java.awt.Color;",
            "import java.awt.Dimension;",
        ],
        uses=["List", "Map", "Color", "Dimension"],
    )
    assert import_block(res.new) == [
        "import java.util.List;",
        "import java.util.Map;",
        "import java.awt.*;",
    ]
    assert res.report["collapsed"] == [{"package": "java.awt", "members": 2}]
    assert [k["name"] for k in res.report["kept_explicit"]] == ["List"]


def test_import_from_the_default_package_is_unusable() -> None:
    with pytest.raises(wi.UnusableInput, match="default package"):
        rewrite("shortestpath", ["import Thing;"], uses=["Thing"])


def test_the_files_option_rejects_a_path_outside_the_tree(tmp_path: Path) -> None:
    write_tree(tmp_path, tree_files())
    assert (
        wi.main(
            [
                "rewrite",
                "--repo",
                str(tmp_path),
                "--universe",
                str(MINI),
                "--files",
                "src/main/java/nope/X.java",
            ]
        )
        == 2
    )


# ---------- unusable input ----------


def test_unknown_package() -> None:
    with pytest.raises(wi.UnusableInput, match="regenerate the universe"):
        rewrite(
            "shortestpath",
            ["import com.unknown.Foo;", "import com.unknown.Bar;"],
            uses=["Foo", "Bar"],
        )


def test_import_of_a_name_the_package_lacks() -> None:
    with pytest.raises(wi.UnusableInput, match=r"Nope is not a type of java\.util"):
        rewrite("shortestpath", ["import java.util.Nope;"], uses=["Nope"])


# ---------- layout ----------


def test_unreferenced_single_import_is_neither_counted_nor_removed() -> None:
    res = rewrite(
        "shortestpath", ["import java.util.List;", "import java.util.Map;"], uses=["List"]
    )
    assert not res.changed


def test_crlf_line_endings_are_preserved() -> None:
    text = java(
        "shortestpath",
        ["import java.awt.Color;", "import java.awt.Dimension;"],
        ["Color", "Dimension"],
    ).replace("\n", "\r\n")
    path = path_of("shortestpath", "A")
    res = wi.rewrite_text(text, path, wi.make_env(universe(), {path: text}))
    assert "import java.awt.*;\r\n" in res.new
    assert "\r\n\r\n" in res.new
    assert "\n" not in res.new.replace("\r\n", "")


# ---------- idempotence ----------


def tree_files() -> dict[str, str]:
    return {
        path_of("shortestpath", "A"): java(
            "shortestpath",
            [
                "import java.awt.Color;",
                "import java.awt.Dimension;",
                "import java.util.ArrayList;",
                "import java.util.List;",
                "import java.util.Map;",
                "import net.runelite.api.Client;",
                "import net.runelite.api.Player;",
                "import net.runelite.api.Point;",
            ],
            ["Color", "Dimension", "ArrayList", "List", "Map", "Client", "Player", "Point"],
        ),
        path_of("shortestpath", "B"): java(
            "shortestpath",
            [
                "import java.util.*;",
                "import java.util.Set;",
                "import acme.util.Alpha;",
                "import acme.util.Beta;",
                "import acme.util.Number;",
            ],
            ["Set", "Map", "Alpha", "Beta", "Number"],
            name="B",
        ),
        path_of("shortestpath", "C"): java(
            "shortestpath",
            ["import java.util.AbstractMap.SimpleEntry;", "import java.io.File;"],
            ["SimpleEntry", "File"],
            name="C",
        ),
        path_of("shortestpath.poh", "PohService"): POH,
        path_of("shortestpath.pathfinder", "T"): static_file(
            [
                "import static shortestpath.poh.PohService.POH_LANDING_X;",
                "import static shortestpath.poh.PohService.POH_LANDING_Y;",
            ]
        ),
    }


def write_tree(root: Path, files: Mapping[str, str]) -> None:
    for path, text in files.items():
        target = Path(root) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())


def test_idempotent(tmp_path: Path) -> None:
    write_tree(tmp_path, tree_files())
    args = ["rewrite", "--repo", str(tmp_path), "--universe", str(MINI)]
    assert wi.main(args) == 0
    first = {p: (tmp_path / p).read_bytes() for p in tree_files()}
    assert first != {p: t.encode() for p, t in tree_files().items()}
    assert wi.main(args) == 0
    assert {p: (tmp_path / p).read_bytes() for p in tree_files()} == first
    results = wi.process_tree(wi.DiskTree(tmp_path), universe())
    assert not any(r.changed for r in results)


def test_rewrite_writes_only_changed_files_and_never_src_test(tmp_path: Path) -> None:
    files = tree_files()
    test_file = "src/test/java/shortestpath/ATest.java"
    files[test_file] = java(
        "shortestpath",
        ["import java.awt.Color;", "import java.awt.Dimension;"],
        ["Color", "Dimension"],
        name="ATest",
    )
    write_tree(tmp_path, files)
    before_c = (tmp_path / path_of("shortestpath", "C")).stat().st_mtime_ns
    assert wi.main(["rewrite", "--repo", str(tmp_path), "--universe", str(MINI)]) == 0
    assert (tmp_path / test_file).read_text() == files[test_file]
    assert (tmp_path / path_of("shortestpath", "C")).stat().st_mtime_ns == before_c


def test_rewrite_files_option_limits_the_rewrite(tmp_path: Path) -> None:
    write_tree(tmp_path, tree_files())
    only = path_of("shortestpath", "A")
    assert (
        wi.main(["rewrite", "--repo", str(tmp_path), "--universe", str(MINI), "--files", only]) == 0
    )
    assert (tmp_path / path_of("shortestpath", "B")).read_text() == tree_files()[
        path_of("shortestpath", "B")
    ]
    assert "import java.awt.*;" in (tmp_path / only).read_text()


# ---------- check ----------


def run_check(monkeypatch: pytest.MonkeyPatch, files: Mapping[str, str], *extra: str) -> int:
    monkeypatch.setattr(wi, "git", fake_git(files))
    return wi.main(["check", "--repo", "r", "--ref", "REF", "--universe", str(MINI), *extra])


def canonical_files(tmp_path: Path) -> dict[str, str]:
    write_tree(tmp_path, tree_files())
    assert wi.main(["rewrite", "--repo", str(tmp_path), "--universe", str(MINI)]) == 0
    return {p: (tmp_path / p).read_text() for p in tree_files()}


def test_check_exits_0_on_canonical_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_check(monkeypatch, canonical_files(tmp_path)) == 0
    assert "canonical" in capsys.readouterr().out


def test_check_exits_1_on_an_unrewritten_tree(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_check(monkeypatch, tree_files()) == 1
    assert "not canonical" in capsys.readouterr().out


def test_check_unresolved_wildcard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {path_of("shortestpath", "A"): java("shortestpath", ["import java.util.*;"], ["Color"])}
    assert run_check(monkeypatch, files) == 1
    assert "resolves no name" in capsys.readouterr().out


def test_check_ambiguous_wildcards_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        path_of("shortestpath", "A"): java(
            "shortestpath", ["import java.awt.*;", "import java.util.*;"], ["List"]
        )
    }
    assert run_check(monkeypatch, files) == 2
    assert "List is provided by both" in capsys.readouterr().err


OUTER = (
    "package shortestpath.nest;\npublic class Outer {\n"
    "    public static int bar;\n"
    "    public static class Inner { public static int foo; }\n}\n"
)


def nested_static_files(use: str, member: str = "Inner") -> dict[str, str]:
    return {
        path_of("shortestpath.nest", "Outer"): OUTER,
        path_of("shortestpath", "A"): (
            f"package shortestpath;\n\nimport static shortestpath.nest.Outer.{member}.*;\n\n"
            f"public class A {{ int v = {use}; }}\n"
        ),
    }


def foreign_static_files() -> dict[str, str]:
    text = (
        "package shortestpath;\n\nimport static java.lang.Math.*;\n\n"
        "public class A { int v = max(1, 2); }\n"
    )
    return {path_of("shortestpath", "A"): text}


def unresolved_static_files() -> dict[str, str]:
    return {
        path_of("shortestpath.poh", "PohService"): POH,
        path_of("shortestpath", "A"): (
            "package shortestpath;\n\nimport static shortestpath.poh.PohService.*;\n\n"
            "public class A { int v = 1; }\n"
        ),
    }


# A static wildcard must name a class of the tree and must provide a name the
# file uses.  Each case gives the files, the exit code, the stream that
# carries the message and the text expected in it.  The ids are the former
# test names without the check_static_wildcard prefix.
STATIC_WILDCARD_CASES = [
    pytest.param(
        foreign_static_files, 2, "err", "not a class of the tree", id="of_a_foreign_class_exits_2"
    ),
    pytest.param(
        unresolved_static_files,
        1,
        "out",
        "static shortestpath.poh.PohService.*",
        id="that_resolves_nothing",
    ),
    # foo is a member of Inner; reading Outer's members called it unresolved
    pytest.param(
        lambda: nested_static_files("foo"),
        0,
        "out",
        "canonical",
        id="of_a_nested_class_resolves_its_own_members",
    ),
    # bar belongs to Outer, which Inner.* does not provide
    pytest.param(
        lambda: nested_static_files("bar"),
        1,
        "out",
        "static shortestpath.nest.Outer.Inner.*",
        id="of_a_nested_class_ignores_the_outer_members",
    ),
    pytest.param(
        lambda: nested_static_files("foo", member="Missing"),
        2,
        "err",
        "not a class of the tree",
        id="of_a_nested_class_that_cannot_be_located_exits_2",
    ),
]


@pytest.mark.parametrize(("make_files", "code", "stream", "needle"), STATIC_WILDCARD_CASES)
def test_check_static_wildcard(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make_files: Callable[[], dict[str, str]],
    code: int,
    stream: str,
    needle: str,
) -> None:
    assert run_check(monkeypatch, make_files()) == code
    assert needle in getattr(capsys.readouterr(), stream)


def test_nested_body_finds_a_direct_member_type_only() -> None:
    code, _ = wi.mask_source("class O { class I { int x; class J { int y; } } }\nclass Q { }\n")
    inner = wi.nested_body(code, "I")
    assert inner is not None
    assert "int x" in inner
    assert inner.startswith("{")
    assert inner.endswith("}")
    assert wi.nested_body(code, "J") is None  # J sits in I, not directly in a top-level type
    nested = wi.nested_body(inner, "J")
    assert nested is not None
    assert "int y" in nested


def non_ascii_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for name, imports in (
        ("A", ["import java.util.List;", "import java.util.Map;"]),
        ("\u00c9", ["import java.util.Set;", "import java.util.Map;"]),
    ):
        path = repo / SRC / "shortestpath" / f"{name}.java"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            java("shortestpath", imports, ["List", "Map", "Set"], name=name), encoding="utf-8"
        )
    for cmd in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)
    return repo


def test_git_tree_lists_a_non_ascii_path_instead_of_dropping_it(tmp_path: Path) -> None:
    # without -z git quotes the path and the .java suffix test failed on it
    repo = non_ascii_repo(tmp_path)
    assert wi.GitTree(repo, "HEAD").paths() == [
        f"{SRC}/shortestpath/A.java",
        f"{SRC}/shortestpath/\u00c9.java",
    ]
    assert wi.GitTree(repo, "HEAD").read(f"{SRC}/shortestpath/\u00c9.java").startswith("package")


def test_check_examines_a_non_ascii_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = non_ascii_repo(tmp_path)
    assert wi.main(["check", "--repo", str(repo), "--ref", "HEAD", "--universe", str(MINI)]) == 1
    out = capsys.readouterr().out
    assert "\u00c9.java: not canonical" in out
    assert "2 of 2 files offend" in out


def test_collect_packages_reads_a_non_ascii_path(tmp_path: Path) -> None:
    repo = non_ascii_repo(tmp_path)
    assert wi.collect_packages(str(repo), "HEAD", []) == {"java.util", "java.lang"}


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--threshold", "0"),
        ("--threshold", "-1"),
        ("--threshold", "x"),
        ("--static-threshold", "-1"),
    ],
)
def test_a_threshold_below_its_minimum_is_refused_before_any_work(
    flag: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # --threshold 0 used to reach min() of an empty list (ValueError, exit 1)
    with pytest.raises(SystemExit) as exc:
        wi.main(["check", "--repo", "r", "--ref", "REF", flag, value])
    assert exc.value.code == 2
    assert flag in capsys.readouterr().err


def test_static_threshold_zero_is_still_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_check(monkeypatch, tree_files(), "--static-threshold", "0") in (0, 1)


@pytest.mark.usefixtures("capsys")
def test_check_exits_2_on_a_ref_without_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wi, "git", lambda _repo, *_a: "")
    assert wi.main(["check", "--repo", "r", "--ref", "REF", "--universe", str(MINI)]) == 2


def test_check_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = tree_files()
    write_tree(tmp_path / "wt", files)
    rewrite_report = tmp_path / "rewrite.json"
    check_report = tmp_path / "check.json"
    assert run_check(monkeypatch, files, "--report", str(check_report)) == 1
    assert (
        wi.main(
            [
                "rewrite",
                "--repo",
                str(tmp_path / "wt"),
                "--universe",
                str(MINI),
                "--report",
                str(rewrite_report),
            ]
        )
        == 0
    )
    assert json.loads(check_report.read_text()) == json.loads(rewrite_report.read_text())
    totals = json.loads(check_report.read_text())["totals"]
    assert totals["static_collapsed"] == 1
    assert totals["kept_by_name"]["List"] == 1


# ---------- universe subcommand ----------


def make_jar(path: Path, entries: Iterable[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for e in entries:
            z.writestr(e, b"")
    return path


def gradle_jar(root: Path, group: str, module: str, version: str, entries: Iterable[str]) -> Path:
    return make_jar(
        root / "files-2.1" / group / module / version / ("a" * 40) / f"{module}-{version}.jar",
        entries,
    )


@pytest.fixture
def universe_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UniverseEnv:
    jars = [
        gradle_jar(
            tmp_path,
            "net.runelite",
            "client",
            "1.13.6",
            [
                "net/runelite/client/ui/PluginPanel.class",
                "net/runelite/client/ui/PluginPanel$Inner.class",
                "net/runelite/client/ui/package-info.class",
            ],
        ),
        gradle_jar(
            tmp_path, "net.runelite", "runelite-api", "1.13.6", ["net/runelite/api/Client.class"]
        ),
        gradle_jar(tmp_path, "net.runelite", "discord", "1.4", ["net/runelite/discord/X.class"]),
        gradle_jar(tmp_path, "org.projectlombok", "lombok", "1.18.30", ["lombok/Getter.class"]),
    ]
    jdk = tmp_path / "jdk"
    make_jar(
        jdk / "lib" / "ct.sym",
        [
            "BCDEFG/java.base/java/lang/Object.sig",
            "BCDEFG/java.base/java/util/List.sig",
            "9A/java.base/java/util/Old.sig",
            "BCDEFG/java.base/java/util/Map$Entry.sig",
            "BCDEFG/java.desktop/java/awt/Color.sig",
        ],
    )
    cp_file = tmp_path / "cp.txt"
    cp_file.write_text("\n".join(str(j) for j in jars) + "\n")
    base_text = (
        "package shortestpath;\n\nimport java.util.List;\nimport java.awt.Color;\n"
        "import net.runelite.api.Client;\nimport net.runelite.client.ui.PluginPanel;\n"
        "import shortestpath.other.Thing;\n\nclass A {}\n"
    )
    log = (
        "+import java.util.Map;\n+import static java.lang.Math.max;\n"
        "+import net.runelite.discord.*;\n+import java.util.Map.Entry;\n"
    )

    def fake(_repo: str | Path, *args: str) -> str:
        if args[0] == "ls-tree":
            return f"{SRC}/shortestpath/A.java\0"
        if args[0] == "show":
            return base_text
        if args[0] == "log":
            return log
        if args[0] == "rev-parse":
            return "f" * 40 + "\n"
        raise AssertionError(args)

    monkeypatch.setattr(wi, "git", fake)
    monkeypatch.setattr(wi, "run", lambda argv: cp(argv, stdout="javac 17.0.18\n"))
    args = [
        "universe",
        "--repo",
        "r",
        "--classpath-file",
        str(cp_file),
        "--jdk-home",
        str(jdk),
        "--base-ref",
        "base",
        "--head-refs",
        "head",
        "--out",
        str(tmp_path / "u.tsv"),
    ]
    return tmp_path, cp_file, jars, args


def test_universe_subcommand(universe_env: UniverseEnv) -> None:
    tmp_path, _, _, args = universe_env
    assert wi.main(args) == 0
    text = (tmp_path / "u.tsv").read_text()
    lines = text.splitlines()
    assert lines[0] == "# wildcard-type-universe v1"
    assert lines[1] == "# runelite: 1.13.6"
    assert "# runelite-pinned: net.runelite:client:1.13.6" in lines
    assert "# runelite-pinned: net.runelite:runelite-api:1.13.6" in lines
    assert any(
        ln.startswith("# runelite-unpinned: net.runelite:discord:1.4 sha256 ")
        and len(ln.split()[-1]) == 64
        for ln in lines
    )
    assert any(
        ln.startswith("# jdk-api: release 11 from ct.sym of javac 17.0.18, sha256 ") for ln in lines
    )
    assert "# packages-from: base=" + "f" * 40 + " head=" + "f" * 40 in lines
    rows = [ln for ln in lines if not ln.startswith("#")]
    assert rows == sorted(rows)
    assert "java.util\tList" in rows
    assert "java.util\tMap" not in rows
    assert "java.util\tOld" not in rows
    assert not any("$" in r for r in rows)
    assert "net.runelite.client.ui\tPluginPanel" in rows
    assert not any(r.startswith("net.runelite.client.ui\tpackage-info") for r in rows)
    assert "net.runelite.discord\tX" in rows
    assert not any(r.startswith("shortestpath") for r in rows)


def test_universe_names_the_javac_of_the_jdk_home_not_the_one_on_path(
    universe_env: UniverseEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path, _, _, args = universe_env
    calls = []
    monkeypatch.setattr(
        wi, "run", lambda argv: calls.append(argv) or cp(argv, stderr="javac 11.0.2\n")
    )
    assert wi.main(args) == 0
    assert calls == [[str(tmp_path / "jdk" / "bin" / "javac"), "-version"]]
    assert "from ct.sym of javac 11.0.2, sha256 " in (tmp_path / "u.tsv").read_text()


def test_universe_exits_2_when_the_jdk_home_has_no_runnable_javac(
    universe_env: UniverseEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp_path, _, _, args = universe_env

    def missing(argv: Sequence[str]) -> Never:
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    monkeypatch.setattr(wi, "run", missing)
    assert wi.main(args) == 2
    assert "bin/javac" in capsys.readouterr().err
    assert not (tmp_path / "u.tsv").exists()


def test_universe_unknown_package_exits_2(
    universe_env: UniverseEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, _, args = universe_env
    base_text = "package shortestpath;\n\nimport com.nowhere.Thing;\n\nclass A {}\n"
    orig = wi.git
    monkeypatch.setattr(wi, "git", lambda repo, *a: base_text if a[0] == "show" else orig(repo, *a))
    assert wi.main(args) == 2
    assert "com.nowhere" in capsys.readouterr().err


def test_universe_release_module_at_another_version_exits_2(
    universe_env: UniverseEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    tmp_path, cp_file, jars, args = universe_env
    bad = gradle_jar(tmp_path / "other", "net.runelite", "client", "1.13.5", [])
    cp_file.write_text("\n".join(str(j) for j in [bad, *jars[1:]]) + "\n")
    assert wi.main(args) == 2
    assert "1.13.6" in capsys.readouterr().err


def test_universe_missing_runelite_api_exits_2(
    universe_env: UniverseEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    _, cp_file, jars, args = universe_env
    cp_file.write_text("\n".join(str(j) for j in jars if "runelite-api" not in str(j)) + "\n")
    assert wi.main(args) == 2
    assert "runelite-api" in capsys.readouterr().err


def test_universe_jar_outside_a_known_layout_exits_2(
    universe_env: UniverseEnv, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, cp_file, jars, args = universe_env
    stray = make_jar(tmp_path / "stray" / "x.jar", [])
    cp_file.write_text("\n".join(str(j) for j in [*jars, stray]) + "\n")
    assert wi.main(args) == 2
    assert "cannot tell the group" in capsys.readouterr().err


def test_jar_coordinates_reads_gradle_and_maven_layouts() -> None:
    assert wi.jar_coordinates(
        "/h/.gradle/caches/modules-2/files-2.1/net.runelite.arn/http-api/"
        "1.2.26/" + "b" * 40 + "/http-api-1.2.26.jar"
    ) == ("net.runelite.arn", "http-api", "1.2.26")
    assert wi.jar_coordinates(
        "/h/.m2/repository/com/google/code/findbugs/jsr305/3.0.2/jsr305-3.0.2.jar"
    ) == ("com.google.code.findbugs", "jsr305", "3.0.2")


def test_universe_is_a_pure_function_of_its_inputs(universe_env: UniverseEnv) -> None:
    tmp_path, _, _, args = universe_env
    assert wi.main(args) == 0
    first = (tmp_path / "u.tsv").read_bytes()
    assert wi.main(args) == 0
    assert (tmp_path / "u.tsv").read_bytes() == first
