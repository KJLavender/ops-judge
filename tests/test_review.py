import json

import pytest

from judge_core.store import Store
from ops_judge import review

Q = {"key": "ci_failure_class", "kind": "choice", "instructions": "?", "criteria": {"code_bug": None, "flaky_test": None}}


def fill(path, *errors):
    s = Store(path)
    for e in errors:
        s.enqueue("ci_failure_class", f"hash-{e}", {"first_error_line": e, "error_excerpt": "log ✗"}, Q, {"repo": "o/r", "job": "test"})
    s.db.close()
    return str(path)


def test_list_show_label_export(tmp_path, capsys):
    db = fill(tmp_path / "a.sqlite", "boom", "bang")
    review.main(["--db", db, "list"])
    out = capsys.readouterr().out
    assert "#1" in out and "o/r · test" in out and "bang" in out
    review.main(["--db", db, "show", "1"])
    assert "log ✗" in capsys.readouterr().out
    review.main(["--db", db, "label", "1", "flaky_test"])
    assert "1 left" in capsys.readouterr().out
    review.main(["--db", db, "export"])
    assert json.loads(capsys.readouterr().out)["label"] == "flaky_test"


@pytest.mark.parametrize("args", [["label", "1", "nonsense"], ["label", "99", "flaky_test"], ["show", "99"]])
def test_bad_input_is_refused(tmp_path, args):
    with pytest.raises(SystemExit) as e:
        review.main(["--db", fill(tmp_path / "a.sqlite", "boom"), *args])
    assert e.value.code and len(Store(tmp_path / "a.sqlite").pending()) == 1


def test_import_adds_new_cases_and_keeps_own_labels(tmp_path, capsys):
    mine = fill(tmp_path / "mine.sqlite", "boom")
    review.main(["--db", mine, "label", "1", "flaky_test"])
    theirs = fill(tmp_path / "their dir #1.sqlite", "boom", "bang")
    review.main(["--db", mine, "import", theirs])
    review.main(["--db", mine, "import", theirs])
    assert "1 new" in capsys.readouterr().out
    s = Store(mine)
    assert s.lookup_label("ci_failure_class", "hash-boom") == (True, "flaky_test")
    assert [json.loads(x["state"])["first_error_line"] for x in s.pending()] == ["bang"]


def test_import_refuses_other_files(tmp_path):
    (tmp_path / "x.txt").write_text("hello, this is not a database at all")
    for name in ("x.txt", "missing.sqlite"):
        with pytest.raises(SystemExit):
            review.main(["--db", str(tmp_path / "a.sqlite"), "import", str(tmp_path / name)])
    assert not (tmp_path / "missing.sqlite").exists()
