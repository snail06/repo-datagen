from datagen.generation.commit_filter import (commit_intent, complexity_v2,
                                              eligible_commit, rank_key)


def test_intent():
    assert commit_intent("docs: update readme") == "chore"
    assert commit_intent("fix(auth): reject empty token") == "fix"
    assert commit_intent("Correct checkout total boundary") == "fix"
    assert commit_intent("feat: add export") == "feature"


def test_eligible_rejects_trivia_and_chores():
    ok, reason = eligible_commit("docs: update readme", changed_lines=10, files=1, hunks=1,
                                 has_tests=True)
    assert not ok and reason == "intent:chore"
    ok, reason = eligible_commit("fix: one char", changed_lines=2, files=1, hunks=1,
                                 has_tests=True)
    assert not ok and reason == "trivial:too_small"
    ok, reason = eligible_commit("fix: deep bug", changed_lines=20, files=1, hunks=2,
                                 has_tests=False, require_new_test=True)
    assert not ok and reason == "no_test_change"


def test_eligible_accepts_multifile_fix():
    ok, reason = eligible_commit("fix: correct boundary", changed_lines=30, files=3, hunks=4,
                                 has_tests=True, require_fix=True, require_new_test=True)
    assert ok and reason == "ok"


def test_complexity_v2():
    patch = "\n".join([
        "--- a/a.py", "+++ b/a.py", "@@ -1,2 +1,4 @@",
        " def f():", "-    return 1", "+    if x:", "+        return 2", "+    return 1",
        "--- a/b.py", "+++ b/b.py", "@@ -1 +1 @@", "-x = 1", "+x = 2",
    ])
    estimate = complexity_v2(patch, ["src/a.py", "server/b.py"], {"tests/test_a.py": ""},
                             message="fix #12", changed_symbols=4)
    assert estimate["files"] == 2
    assert estimate["cross_module"] is True
    assert estimate["hunks"] == 2
    assert estimate["level"] in ("medium", "hard")
    assert rank_key(estimate)[0] <= 0
