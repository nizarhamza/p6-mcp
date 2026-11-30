"""P6 skills (p6mcp.skills): MCP prompts of the server and skill folders in the clients' skills folders
(a fake user profile: the real client folders are never touched)."""

import asyncio
import hashlib
import inspect
import json
import os

import pytest

from p6mcp import clients, core_skills, shop, skills
from p6mcp.clients.__main__ import main as cli
from p6mcp.clients.base import Launch

LN = Launch(r"C:\Program Files\P6 MCP\p6mcp-server.exe", [])
SHARED = ("User", ".claude", "skills")  # Claude Code, Cursor and VS Code read ~/.claude/skills
AGENTS = ("User", ".agents", "skills")  # Codex, Zed, Gemini CLI and Devin read ~/.agents/skills


def item(name: str, tool: str) -> dict:
    return {"name": name, "title": name.replace("-", " ").capitalize(), "description": f"{name} of a project. Use "
            "when asked.", "args": [{"name": "project", "description": "Project ID", "default": None}],
            "template": f"Run {tool}(project=\"{{project}}\").", "files": [], "enabled": True}


# skills of the config once the core set is installed (no bundled copy offered then)
MINE = [item("weekly-check", "p6_project_summary"), item("import-check", "p6_import_xer"),
        item("float-check", "p6_float_analysis"), item("delay-check", "p6_schedule_whatif")]
NAMES = [i["name"] for i in MINE]
FOLDERS = [skills.PREFIX + n for n in NAMES]


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var, sub in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local"), ("USERPROFILE", "User")):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.delenv("CLINE_MCP_SETTINGS_PATH", raising=False)
    monkeypatch.setenv("P6MCP_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(clients, "launch", lambda: LN)
    monkeypatch.setattr("p6mcp.clients.base.launch", lambda: LN)
    monkeypatch.setattr("p6mcp.clients._running_names", lambda: set())
    from p6mcp import config
    config.save({"tool_profile": "full", "allow_writes": True, "core_skills_installed": True, "custom_skills": MINE})
    return tmp_path


def frontmatter(text: str) -> dict:
    head = text.split("---\n")[1]
    return {k: json.loads(v) if v.startswith('"') else v
            for k, v in (line.split(": ", 1) for line in head.strip().splitlines())}


def params(server):
    return lambda tool: inspect.signature(server.REGISTERED[tool]).parameters


def test_no_skill_is_built_in():
    assert skills.BUILTIN == () and skills.BY_NAME == {}
    assert skills.check_skill(item("weekly-update-review", "p6_lookahead"), strict=True) == []  # no name reserved


def test_bundled_core_skills(server):
    """The copy of the core set shipped for offline first starts: the catalog's bytes (core.json sha256), the
    shop's rules of this version, and the house rules in SKILL.md and every reference file."""
    head = core_skills.bundle()
    assert head["catalog"] == shop.REPO and [r["name"] for r in head["skills"]] == core_skills.names()
    assert core_skills.names(), "no bundled core skill"
    for row in head["skills"]:
        with open(os.path.join(core_skills.BUNDLE_DIR, row["name"] + ".json"), "rb") as fh:
            raw = fh.read()
        assert hashlib.sha256(raw).hexdigest() == row["sha256"], row["name"]  # .gitattributes: never converted
        it = core_skills.bundled(row["name"])
        assert it["version"] == row["version"] and it["sha256"] == row["sha256"] and shop.check_shared(it) == []
    for s in core_skills.bundled_skills():
        assert skills.house_problems(s, params(server)) == [], s.name
        assert s.tools() and s.description.isascii() and skills._one_line(s.description), s.name
        assert "{" not in skills.render(s, {a.name: "SAMPLE" for a in s.args}).replace('{"op"', ""), s.name


def test_house_rules_read_the_reference_files_too(server):
    bad = skills.from_config(dict(item("refs", "p6_lookahead"), files=[
        {"path": "reference/a.md", "text": "Use p6_lookahead(project=\"X\", wekks=2) -- or p6_nope."},
        {"path": "b.md", "text": "caf\u00e9 p6_sql_select(sql=\"SELECT COALESCE(a, 1) FROM T WHERE x=1\", limt=5), "
                                 "then p6_sql_select(query=\"(\")"}]))
    assert skills.house_problems(bad, params(server)) == [
        "reference/a.md: a double hyphen", "reference/a.md: unknown tools p6_nope",
        "reference/a.md: p6_lookahead() has no parameter wekks", "b.md: not ASCII",
        "b.md: p6_sql_select() has no parameter limt", "b.md: p6_sql_select() has no parameter query"]
    assert skills.house_problems(bad) == ["reference/a.md: a double hyphen", "reference/a.md: unknown tools p6_nope",
                                          "b.md: not ASCII"]  # without the signatures: no parameter check
    assert skills.tool_calls('p6_a(x="(", y=f(1)) and p6_b(open') == [("p6_a", 'x="(", y=f(1)')]


def test_offered_follows_the_tool_settings():
    """Before the core set is installed (no config file, or core_skills_installed false) the bundled copy is
    offered; afterwards only the skills of the config."""
    bundled = core_skills.bundled_skills()
    for profile, writes in (("basic", False), ("full", False), ("full", True)):
        want = [s.name for s in bundled if skills.available(s, profile, writes)]
        assert [s.name for s in skills.offered(profile, writes)] == want
    first = bundled[0].name
    pending = {"skills_disabled": [first], "custom_skills": [dict(item("mine", "p6_lookahead"))]}
    assert [s.name for s in skills.offered("full", True, pending)] == [s.name for s in bundled[1:]] + ["mine"]
    held = {"custom_skills": [dict(item(first, "p6_lookahead"))]}  # a skill of the config with a core name
    assert [s.name for s in skills.all_skills(held)].count(first) == 1 and skills.all_skills(held)[-1].custom
    done = dict(pending, core_skills_installed=True)
    assert [s.name for s in skills.offered("full", True, done)] == ["mine"]
    assert skills.offered("basic", True, {"core_skills_installed": True}) == []


def test_server_offers_them_as_mcp_prompts(server):
    names = [s.name for s in skills.offered("full", True)]  # the server fixture: full profile, writes allowed
    assert sorted(server.PROMPTS) == sorted(names)  # its config predates the core set install: the bundle
    if not hasattr(server.mcp, "list_prompts"):
        pytest.skip("this SDK has no prompt registry")
    listed = {p.name: p for p in asyncio.run(server.mcp.list_prompts())}
    assert sorted(listed) == sorted(names)
    s = next(s for s in core_skills.bundled_skills() if any(a.default is None for a in s.args))
    assert [(a.name, a.required) for a in listed[s.name].arguments] == [(a.name, a.default is None) for a in s.args]
    values = {a.name: "DEMO-VALUE" for a in s.args if a.default is None}
    res = asyncio.run(server.mcp.get_prompt(s.name, values))
    assert res.messages[0].role == "user" and res.messages[0].content.text == skills.prompt_text(s, values)


def test_skill_md_format():
    s = skills.from_config({"name": "weekly-check", "title": "Weekly check", "description": "Checks. Use when asked.",
                            "args": [{"name": "project", "description": "Project ID", "default": None},
                                     {"name": "weeks", "description": "Look-ahead length in weeks", "default": "3"}],
                            "template": "Review project {project} over {weeks} weeks.", "enabled": True})
    md = skills.skill_md(s)
    head = frontmatter(md)
    assert head == {"name": "p6-weekly-check", "description": s.description}  # portable fields only
    assert skills.folder_name(s) == head["name"] and skills.NAME_RE.match(s.name)
    assert md.isascii() and skills.MARKER in md and "# Weekly check" in md
    assert "- weeks: Look-ahead length in weeks (default 3)" in md and "project <project>" in md
    assert md.rstrip().endswith(skills.RULES.splitlines()[-1]) and skills.skill_files(s) == {"SKILL.md": md}
    assert skills.written_files(md) == ["SKILL.md"] and skills.written_files("no marker") == []

    mine = skills.from_config({"name": "with-refs", "title": "Refs", "description": 'Says "hi" \\ back',
                               "args": [], "template": "Read the checklist.", "enabled": True,
                               "files": [{"path": "reference/checklist.md", "text": "- item p6_lookahead"},
                                         {"path": "notes.txt", "text": "n"}]})
    md = skills.skill_md(mine)
    assert frontmatter(md)["description"] == 'Says "hi" \\ back'  # escaped as a JSON / YAML string
    assert "- reference/checklist.md\n- notes.txt" in md and mine.tools() == ["p6_lookahead"]
    assert skills.written_files(md) == ["SKILL.md", "reference/checklist.md", "notes.txt"]
    assert set(skills.skill_files(mine)) == {"SKILL.md", "reference/checklist.md", "notes.txt"}
    prompt = skills.prompt_text(mine, {})
    assert prompt.index("Reference file reference/checklist.md:\n\n- item p6_lookahead") < prompt.index(skills.RULES)


@pytest.mark.parametrize("cid,folder,legacy", [
    ("claude_code", SHARED, ("User", ".claude", "commands")),
    ("cursor", SHARED, ("User", ".cursor", "commands")),
    ("vscode", SHARED, ("Roaming", "Code", "User", "prompts")),
    ("cline", ("User", ".cline", "skills"), ("User", "Documents", "Cline", "Workflows")),
])
def test_install_update_and_remove_skills(home, cid, folder, legacy):
    ad = clients.get(cid)
    d = home.joinpath(*folder)
    assert ad.skills_dir() == str(d) and ad.skills_state() == clients.SKILLS_NONE
    mine = d / "p6-float-check"  # a skill of the user's with one of our names
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("---\nname: p6-float-check\n---\nmy own", encoding="utf-8")
    other = d / "notes"
    other.mkdir()
    old = home.joinpath(*legacy)  # command files of P6 MCP 1.7
    old.mkdir(parents=True)
    (old / "p6-delay-check.md").write_text(skills.COMMAND_MARKER + "\nold", encoding="utf-8")
    (old / "p6-mine.md").write_text("my command", encoding="utf-8")
    assert ad.legacy_commands() == ["p6-delay-check.md"]

    res = ad.install_skills("full", True)
    assert res["skipped"] == [mine.name] and len(res["written"]) == len(NAMES) - 1 and res["folder"] == str(d)
    assert res["legacy_removed"] == ["p6-delay-check.md"] and os.listdir(old) == ["p6-mine.md"]
    assert (mine / "SKILL.md").read_text(encoding="utf-8").endswith("my own") and other.exists()
    md = d / "p6-weekly-check" / "SKILL.md"
    assert md.read_text(encoding="utf-8") == skills.skill_md(skills.from_config(MINE[0]))
    (mine / "SKILL.md").unlink()
    mine.rmdir()
    res = ad.install_skills("full", True)
    assert res["written"] == [mine.name] and ad.skills_state("full", True) == clients.SKILLS_INSTALLED
    assert ad.install_skills("full", True)["changed"] is False

    imp = d / "p6-import-check" / "SKILL.md"
    imp.write_text(imp.read_text(encoding="utf-8") + "edited", encoding="utf-8")
    assert ad.skills_state("full", True) == clients.SKILLS_OUTDATED
    res = ad.install_skills("full", False)  # writes off: the import skill is no longer offered
    assert res["removed"] == ["p6-import-check"] and not imp.parent.exists()
    assert ad.skills_state("full", False) == clients.SKILLS_INSTALLED
    assert ad.skills_state("full", True) == clients.SKILLS_OUTDATED

    (d / "p6-delay-check" / "my-notes.md").write_text("kept", encoding="utf-8")  # a file of the user's
    res = ad.remove_skills()
    assert len(res["removed"]) == len(NAMES) - 1
    assert sorted(os.listdir(d)) == ["notes", "p6-delay-check"]
    assert os.listdir(d / "p6-delay-check") == ["my-notes.md"]


def test_reference_files_follow_the_skill(home):
    from p6mcp import config, settings_logic
    item = {"name": "refs", "title": "Refs", "description": "Reads two files. Use when testing.", "args": [],
            "template": "Read them.", "files": [{"path": "ref/a.md", "text": "A"}, {"path": "b.txt", "text": "B"}]}
    data = settings_logic.put_skill(config.read_file()[0], item)
    config.save(data)
    ad = clients.get("claude_code")
    ad.install_skills("full", True)
    folder = home / "User" / ".claude" / "skills" / "p6-refs"
    assert (folder / "ref" / "a.md").read_text(encoding="utf-8") == "A" and (folder / "b.txt").exists()
    config.save(settings_logic.put_skill(data, dict(item, files=[{"path": "b.txt", "text": "B2"}]), "refs"))
    assert ad.skills_state() == clients.SKILLS_OUTDATED
    ad.install_skills("full", True)
    assert not (folder / "ref").exists() and (folder / "b.txt").read_text(encoding="utf-8") == "B2"
    assert ad.skills_state() == clients.SKILLS_INSTALLED


@pytest.mark.parametrize("cid", ["claude_desktop", "lmstudio", "continue"])
def test_clients_without_skills_folder(home, cid):
    ad = clients.get(cid)
    assert ad.skills_state() == clients.SKILLS_UNSUPPORTED and ad.legacy_commands() == []
    with pytest.raises(ValueError):
        ad.install_skills("full", True)
    assert ad.prompts_native is (cid == "claude_desktop")


def test_scan_reports_skill_state(home):
    (home / "User" / ".cursor").mkdir()
    st = {s.client: s for s in clients.scan()}
    assert st["cursor"].skills == clients.SKILLS_NONE and st["claude_desktop"].skills == clients.SKILLS_UNSUPPORTED
    clients.get("cursor").install_skills("full", True)
    st = {s.client: s for s in clients.scan()}
    assert st["cursor"].skills == clients.SKILLS_INSTALLED == st["claude_code"].skills  # one shared folder


def test_agents_skills_folder_is_shared(home):
    """Codex, Zed, Gemini CLI and Devin read ~/.agents/skills: one install serves the four of them."""
    for d in (("User", ".codex"), ("Roaming", "Zed"), ("User", ".gemini"), ("Roaming", "devin")):
        home.joinpath(*d).mkdir(parents=True)
    ids = ("codex", "zed", "gemini", "devin")
    folder = str(home.joinpath(*AGENTS))
    assert {clients.get(i).skills_dir() for i in ids} == {folder}
    assert all(clients.get(i).legacy_commands_dir() is None for i in ids)
    res = clients.get("codex").install_skills("full", True)
    assert sorted(res["written"]) == sorted(FOLDERS) and res["folder"] == folder
    st = {s.client: s.skills for s in clients.scan()}
    assert {st[i] for i in ids} == {clients.SKILLS_INSTALLED} and not home.joinpath(*SHARED).exists()
    assert sorted(os.listdir(folder)) == sorted(FOLDERS)
    assert cli(["skills", "remove", "--detected"]) == 0 and os.listdir(folder) == []


def test_convert_legacy_commands(home):
    old = home / "User" / ".claude" / "commands"
    old.mkdir(parents=True)
    (old / "p6-weekly-check.md").write_text(skills.COMMAND_MARKER, encoding="utf-8")
    cline_old = home / "User" / "Documents" / "Cline" / "Workflows"
    cline_old.mkdir(parents=True)
    (cline_old / "p6-delay-check.md").write_text(skills.COMMAND_MARKER, encoding="utf-8")
    done = {d["client"]: d for d in clients.convert_legacy_commands()}
    assert set(done) == {"claude_code", "cline"} and sorted(done["claude_code"]["written"]) == sorted(FOLDERS)
    assert sorted(os.listdir(home / "User" / ".cline" / "skills")) == sorted(FOLDERS)
    assert os.listdir(old) == [] and os.listdir(cline_old) == []
    assert clients.convert_legacy_commands() == []  # once converted, nothing to do


def test_claude_code_registration_keeps_the_rest(home):
    path = home / "User" / ".claude.json"
    before = {"numStartups": 12, "mcpServers": {"other": {"command": "npx", "args": ["x"]}},
              "projects": {"D:/w": {"mcpServers": {}}}}
    path.write_text(json.dumps(before, indent=2), encoding="utf-8")
    ad = clients.get("claude_code")
    assert ad.installed() and ad.status().state == clients.NOT_REGISTERED
    ad.register()
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["mcpServers"]["p6mcp"] == {"type": "stdio", "command": LN.command, "args": []}
    assert after["mcpServers"]["other"] == before["mcpServers"]["other"] and after["projects"] == before["projects"]
    assert ad.status().state == clients.REGISTERED
    http = clients.HttpTarget("http://127.0.0.1:39217/mcp", "tok")
    assert ad.expected(http=http) == {"type": "http", "url": "http://127.0.0.1:39217/mcp",
                                      "headers": {"Authorization": "Bearer tok"}}
    ad.unregister()
    assert "p6mcp" not in json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_cli_skills(home, capsys):
    (home / "User" / ".cursor").mkdir()
    assert cli(["skills", "install", "--detected"]) == 0
    assert f"cursor: {len(NAMES)} written" in capsys.readouterr().out
    assert cli(["skills", "install", "claude_desktop"]) == 1
    assert cli(["commands", "remove", "cursor"]) == 0  # the name of P6 MCP 1.4 to 1.7 still works
    assert f"cursor: {len(NAMES)} removed" in capsys.readouterr().out


def test_a_write_tool_only_mentioned_does_not_hide_a_read_only_skill():
    # a shop skill declares its calls in reference/spec.json: a write tool its text only mentions as an optional
    # follow-up ("edit it in P6, or with p6_update_activities after the user's yes") must not hide it
    def spec_of(*tools):
        return (("reference/spec.json", json.dumps({"steps": [{"id": t, "tool": t} for t in tools]})),)

    mention = skills.Skill("mention", "M", "d", (), "Run the steps. To change it, use p6_update_activities.",
                           files=spec_of("p6_float_analysis"))
    call = skills.Skill("call", "C", "d", (), "Then res = p6_update_activities(project=\"{project}\").",
                        files=spec_of("p6_float_analysis"))
    step = skills.Skill("step", "S", "d", (), "Follow reference/spec.json; p6_import_xer applies it.",
                        files=spec_of("p6_import_xer"))
    by_hand = skills.Skill("by-hand", "H", "d", (), "Run p6_float_analysis, then p6_update_activities.")
    assert mention.required_tools() == ["p6_float_analysis"] and mention.tools() == ["p6_float_analysis",
                                                                                         "p6_update_activities"]
    assert call.required_tools() == ["p6_float_analysis", "p6_update_activities"]
    assert step.required_tools() == ["p6_import_xer"]
    assert by_hand.required_tools() == ["p6_float_analysis", "p6_update_activities"]  # no spec: every tool named
    assert skills.missing_tools(mention, "full", False) == []
    assert skills.missing_tools(call, "full", False) == ["p6_update_activities"]
    assert skills.missing_tools(step, "full", False) == ["p6_import_xer"]
    assert skills.missing_tools(by_hand, "full", False) == ["p6_update_activities"]
    # the bundled core set: only the skill that really writes waits for the writes switch
    hidden = {s.name for s in core_skills.bundled_skills() if skills.missing_tools(s, "full", False)}
    assert hidden == {"update-import-safely"}


def test_a_skill_naming_a_tool_removed_in_4_0_gets_the_migration_note():
    skill = skills.Skill("old", "Old", "d", (), "Run p6_update_activity, then p6_nope.")
    assert skills.house_problems(skill) == [
        "SKILL.md: p6_update_activity was removed in 4.0: use p6_update_activities with items=[...] (one entry for a "
        "single edit)", "SKILL.md: unknown tools p6_nope"]
    item = {"name": "old", "title": "Old", "description": "Old. Use when asked.", "args": [],
            "template": "Run p6_delete_relationship."}
    assert any("p6_delete_relationship was removed in 4.0: use p6_delete_relationships with pairs=[...]" in e
               for e in skills.check_skill(item, strict=True))
