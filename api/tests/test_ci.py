"""CI: third-party actions pinned by commit SHA (a tag can be moved to other code), Dependabot
watching those pins, and a UI job that installs without scripts, builds, runs the UI tests
and audits what ships. Also no raw-HTML sinks in the UI, which renders API data."""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))


def steps():
    for wf in WORKFLOWS:
        for job_name, job in yaml.safe_load(wf.read_text())["jobs"].items():
            for step in job.get("steps", []):
                yield wf.name, job_name, step


def test_every_action_is_pinned_by_commit_sha():
    uses = [(wf, s["uses"]) for wf, _, s in steps() if "uses" in s]
    assert uses, "no actions found: the workflow parse is broken"
    unpinned = [(wf, u) for wf, u in uses if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u)]
    assert unpinned == []


def test_dependabot_watches_the_action_pins():
    config = yaml.safe_load((REPO / ".github" / "dependabot.yml").read_text())
    ecosystems = {(u["package-ecosystem"], u["directory"]) for u in config["updates"]}
    assert ("github-actions", "/") in ecosystems
    assert {("pip", "/api"), ("pip", "/poller"), ("npm", "/ui")} <= ecosystems


def test_a_ui_job_builds_tests_and_audits():
    runs = {}
    for wf, job, step in steps():
        runs.setdefault((wf, job), []).append(step.get("run", ""))
    ui_jobs = []
    for job, commands in runs.items():
        text = "\n".join(commands)
        if "cd ui" in text:
            ui_jobs.append(job)
            assert "npm ci --ignore-scripts" in text, job
            assert "npm run build" in text, job
            assert "npm test" in text, job
            assert "npm audit --omit=dev" in text, job
    assert ui_jobs, "no CI job builds the UI"


RAW_HTML_SINKS = re.compile(r"dangerouslySetInnerHTML|\.innerHTML\b|\.outerHTML\b|"
                            r"insertAdjacentHTML|document\.write\b|\beval\(|new Function\(")


def test_ui_has_no_raw_html_sinks():
    hits = [f"{p.relative_to(REPO)}:{n}: {line.strip()}"
            for p in sorted((REPO / "ui" / "src").rglob("*.js*"))
            for n, line in enumerate(p.read_text().splitlines(), 1)
            if RAW_HTML_SINKS.search(line)]
    assert hits == []
