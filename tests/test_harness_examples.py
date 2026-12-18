import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_harness_examples() -> None:
    template = (ROOT / "templates/kernel.example.toml").read_text(encoding="utf-8")
    harnesses = tomllib.loads(template)["harnesses"]
    for name in ("pi", "claude_code", "codex", "agy"):
        assert harnesses[name]["enabled"] is False
        assert harnesses[name]["resume_cmd"].count("{sid}") == 1

    pi = ["pi", "--print", "--mode", "json"]
    assert harnesses["pi"]["cmd"] == [*pi, "--", "{prompt}"]
    assert harnesses["pi"]["resume_cmd"] == [*pi, "--session", "{sid}", "--", "{prompt}"]

    assert harnesses["codex"]["cmd"] == ["codex", "exec", "--json", "--", "{prompt}"]
    assert harnesses["codex"]["resume_cmd"] == ["codex", "exec", "resume", "--json", "--", "{sid}", "{prompt}"]

    agy = ["agy", "--disable-slash-commands", "--output-format", "stream-json"]
    assert harnesses["agy"]["cmd"] == [*agy, "--print", "{prompt}"]
    assert harnesses["agy"]["resume_cmd"] == [*agy, "--conversation", "{sid}", "--print", "{prompt}"]
