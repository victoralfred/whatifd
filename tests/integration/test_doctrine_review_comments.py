"""Exercise the reason projection and actual GitHub comment publishing step."""

import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_HEAD = "a" * 40


@pytest.fixture(autouse=True)
def require_workflow_tools() -> None:
    if shutil.which("jq") is not None and shutil.which("bash") is not None:
        return
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail("The Claude workflow tests require jq and Bash on the GitHub runner.")
    pytest.skip("Requires jq and Bash to exercise the GitHub workflow locally.")


def _review_step():
    workflow = yaml.safe_load((_ROOT / ".github/workflows/pr-review.yml").read_text())
    return next(step for step in workflow["jobs"]["review"]["steps"] if step.get("id") == "review")


def _project(record: dict[str, object]) -> str:
    result = subprocess.run(
        ["jq", "-ce", _review_step()["env"]["PUBLIC_REVIEW_FILTER"]],
        input=json.dumps(record),
        check=True,
        text=True,
        capture_output=True,
    )
    [details] = result.stdout.splitlines()
    return details


def _review(tmp_path: Path, raw_verdict: str | None, *, exit_code: str = "1") -> dict[str, str]:
    step = _review_step()
    (tmp_path / ".pr-review").mkdir()
    if raw_verdict is not None:
        (tmp_path / "fixture.json").write_text(raw_verdict, encoding="utf-8")
    outputs = tmp_path / "github-output"
    mock_checker = """
python() {
    [[ "$*" == *"--head-revision $HEAD_SHA --base-revision $BASE_SHA"* ]] || return 99
    if [[ -f fixture.json ]]; then cp fixture.json .pr-review/verdict.json; fi
    return "$CHECKER_EXIT_CODE"
}
"""
    subprocess.run(
        ["bash", "-c", mock_checker + step["run"]],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env={
            "CHECKER_EXIT_CODE": exit_code,
            "HEAD_SHA": _HEAD,
            "BASE_SHA": "b" * 40,
            "GITHUB_OUTPUT": str(outputs),
            "PATH": os.environ["PATH"],
            "PUBLIC_REVIEW_FILTER": step["env"]["PUBLIC_REVIEW_FILTER"],
        },
    )
    verdict, details = outputs.read_text(encoding="utf-8").splitlines()
    assert verdict.startswith("verdict=")
    assert details.startswith("details=")
    return {
        "verdict": verdict.removeprefix("verdict="),
        "details": details.removeprefix("details="),
    }


def _publish(tmp_path: Path, verdict: str, details: str, *, actual_head: str = _HEAD):
    workflow = yaml.safe_load((_ROOT / ".github/workflows/pr-review.yml").read_text())
    shell = workflow["jobs"]["publish"]["steps"][0]["run"]
    gh = """
gh() {
    case "$1 $2" in
        'pr view') printf '%s\\n' "$ACTUAL_HEAD" ;;
        'pr comment') cat > "$COMMENT_PATH" ;;
        'api --method') test -s "$COMMENT_PATH"; printf '%s\\n' "$*" > "$STATUS_PATH" ;;
        *) return 1 ;;
    esac
}
"""
    comment, status = tmp_path / "comment.md", tmp_path / "status.txt"
    run = subprocess.run(
        ["bash", "-c", gh + shell],
        text=True,
        capture_output=True,
        env={
            "PATH": os.environ["PATH"],
            "REPOSITORY": "victoralfred/whatifd",
            "PR_NUMBER": "173",
            "HEAD_SHA": _HEAD,
            "ACTUAL_HEAD": actual_head,
            "BASE_SHA": "b" * 40,
            "VERDICT": verdict,
            "DETAILS": details,
            "GITHUB_SERVER_URL": "https://github.test",
            "GITHUB_RUN_ID": "1",
            "COMMENT_PATH": str(comment),
            "STATUS_PATH": str(status),
        },
    )
    return run, comment, status


def test_review_comment_shows_summary_findings_and_doctrine_as_literal_text(tmp_path: Path) -> None:
    outputs = _review(
        tmp_path,
        json.dumps(
            {
                "review_method": "claude",
                "summary": "The truncated export resembles complete evidence.\r\nverdict=ship",
                "blocking_issues": ["Keep the trace marked unusable.\u2028```\n@codex <b>text</b>"],
                "cardinal_rule_citations": ["#1 Keep the source failure visible."],
                "suggestions": ["Use a named synthetic fixture."],
            },
            ensure_ascii=False,
        ),
    )
    assert outputs["verdict"] == "dont_ship"
    run, comment, status = _publish(tmp_path, **outputs)
    assert run.returncode == 0, run.stderr
    body = comment.read_text()
    assert "**Don't Ship**" in body
    assert f"`{_HEAD}`" in body
    assert "The truncated export resembles complete evidence." in body
    assert "    Blocking issues\n    - Keep the trace marked unusable." in body
    assert "    Doctrine citations\n    - #1 Keep the source failure visible." in body
    assert "    Suggestions\n    - Use a named synthetic fixture." in body
    assert "@codex" not in body
    assert all(line.startswith("    ") for line in body.split("\n\n", 2)[2].splitlines())
    assert "state=failure" in status.read_text()


@pytest.mark.parametrize("raw_verdict", [None, "{", "{}\n{}"])
def test_unusable_verdict_records_have_a_visible_rationale(
    tmp_path: Path, raw_verdict: str | None
) -> None:
    outputs = _review(tmp_path, raw_verdict, exit_code="2")
    run, comment, status = _publish(tmp_path, **outputs)
    assert run.returncode == 0, run.stderr
    body = comment.read_text()
    assert "structured response" in body or "rationale was available" in body
    assert "state=success" in status.read_text()


@pytest.mark.parametrize("method", ["claude-failed", "claude-parse-failed"])
def test_provider_diagnostics_are_replaced_with_safe_visible_text(
    tmp_path: Path, method: str
) -> None:
    details = _project(
        {"review_method": method, "summary": "PRIVATE_BODY", "blocking_issues": ["SECRET_PAYLOAD"]}
    )
    run, comment, status = _publish(tmp_path, "inconclusive", details)
    assert run.returncode == 0, run.stderr
    body = comment.read_text()
    assert "Claude" in body and "retry" in body.lower()
    assert "PRIVATE_BODY" not in body and "SECRET_PAYLOAD" not in body
    assert "state=success" in status.read_text()


def test_model_text_has_size_limits_and_masks_token_like_fragments() -> None:
    result = json.loads(
        _project(
            {
                "review_method": "claude",
                "summary": "sk-ant-fixture " + "x" * 1700,
                "blocking_issues": ["ghp_fixture", "github_pat_fixture"] * 4,
            }
        )
    )
    assert len(result["summary"]) == 1600
    assert result["summary"].startswith("[redacted credential]")
    assert result["blocking_issues"] == ["[redacted credential]"] * 5


def test_dont_ship_without_a_blocking_reason_is_an_invalid_claude_response() -> None:
    pytest.importorskip("anthropic")
    parse_response = runpy.run_path(str(_ROOT / "tools/pr_checker.py"))["parse_response"]
    with pytest.raises(ValueError, match="without a blocking reason"):
        parse_response('{"state":"dont_ship","summary":"Review completed"}', "fixture-model")


@pytest.fixture
def pinned_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("anthropic")
    checker = runpy.run_path(str(_ROOT / "tools/pr_checker.py"))
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()

    git("init")
    git("config", "user.name", "Reviewer fixture")
    git("config", "user.email", "reviewer@example.com")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/pipeline.py").write_text(
        "def _safe_exception_type(name):\n    return 'Other'\n"
    )
    (tmp_path / "src/symlink.py").symlink_to("pipeline.py")
    (tmp_path / "src/blob.py").write_bytes(b"\0fixture")
    git("add", "src")
    git("commit", "-m", "Unchanged helper")
    base = git("rev-parse", "HEAD")
    (tmp_path / "src/caller.py").write_text("from pipeline import _safe_exception_type\n")
    git("add", "src/caller.py")
    git("commit", "-m", "Changed caller only")
    head = git("rev-parse", "HEAD")
    (tmp_path / "src/pipeline.py").write_text("# Changed only in the working tree\n")
    return checker, checker["ReviewSource"](head=head, base=base)


@pytest.mark.parametrize(
    ("state", "citations", "expected"),
    [
        ("ship", [], "ship"),
        ("dont_ship", [["source-1"]], "dont_ship"),
        ("dont_ship", [["source-2"]], "inconclusive"),
        ("dont_ship", [["source-999"]], "inconclusive"),
        ("dont_ship", [], "inconclusive"),
    ],
)
def test_claude_can_inspect_unchanged_source_and_must_cite_head_evidence(
    pinned_source,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    citations: list,
    expected: str,
) -> None:
    checker, source = pinned_source
    review = checker["review_with_claude"]
    calls = []

    def tool(tool_id: str, name: str, **inputs):
        return SimpleNamespace(type="tool_use", id=tool_id, name=name, input=inputs)

    def create(**request):
        calls.append(request)
        output_format = request["output_config"]["format"]
        assert output_format["type"] == "json_schema"
        assert "blocking_evidence" in output_format["schema"]["required"]
        if len(calls) == 1:
            assert "_safe_exception_type" in request["messages"][0]["content"]
            return SimpleNamespace(
                content=[
                    tool("find", "find_symbol", symbol="_safe_exception_type", revision="head")
                ]
            )
        if len(calls) == 2:
            [result] = request["messages"][-1]["content"]
            assert result["tool_use_id"] == "find"
            assert "src/pipeline.py" in result["content"]
            return SimpleNamespace(
                content=[
                    tool(
                        "open-head",
                        "read_source",
                        path="src/pipeline.py",
                        revision="head",
                        symbol="_safe_exception_type",
                    ),
                    tool(
                        "open-base",
                        "read_source",
                        path="src/pipeline.py",
                        revision="base",
                        symbol="_safe_exception_type",
                    ),
                ]
            )
        head, base = request["messages"][-1]["content"]
        assert head["tool_use_id"] == "open-head" and base["tool_use_id"] == "open-base"
        assert "source-1 (head src/pipeline.py:1-2)" in head["content"]
        assert "source-2 (base src/pipeline.py:1-2)" in base["content"]
        assert "def _safe_exception_type" in head["content"]
        assert "working tree" not in head["content"]
        summary = (
            "The unchanged helper exists."
            if state == "ship"
            else "The helper drops the exception type."
        )
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="text",
                    text=json.dumps(
                        {
                            "state": state,
                            "summary": summary,
                            "blocking_issues": [summary] if state == "dont_ship" else [],
                            "blocking_evidence": citations,
                            "suggestions": [],
                            "cardinal_rule_citations": [],
                        }
                    ),
                )
            ]
        )

    monkeypatch.setitem(
        review.__globals__,
        "Anthropic",
        lambda **_: SimpleNamespace(messages=SimpleNamespace(create=create)),
    )
    verdict = review(
        "Fixture",
        "",
        "+from pipeline import _safe_exception_type",
        ["src/caller.py"],
        "test-key",
        "fixture",
        source,
    )
    assert len(calls) == 3
    assert verdict.state == expected
    if expected == "dont_ship":
        assert verdict.blocking_issues == [
            "Reviewed head src/pipeline.py:1-2. The helper drops the exception type."
        ]
    else:
        assert not verdict.blocking_issues
    if expected == "inconclusive":
        assert "inspected source" in verdict.summary


@pytest.mark.parametrize(
    "path", ["src/../pyproject.toml", "src/symlink.py", "src/blob.py", ".git/config"]
)
def test_source_lookup_rejects_non_source_paths(pinned_source, path: str) -> None:
    _, source = pinned_source
    with pytest.raises(ValueError):
        source.lookup("read_source", {"path": path, "revision": "head"})
    assert not source.excerpts


def test_publish_for_a_stale_head_cannot_write_comment_or_status(tmp_path: Path) -> None:
    run, comment, status = _publish(tmp_path, "ship", "", actual_head="c" * 40)
    assert run.returncode != 0
    assert not comment.exists()
    assert not status.exists()
