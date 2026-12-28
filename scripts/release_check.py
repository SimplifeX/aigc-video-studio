#!/usr/bin/env python3
"""Pre-release guardrail checks for aigc-video-studio.

Verifies:
1. plugin.json validity and required fields
2. All skills under skills/*/SKILL.md have valid YAML frontmatter matching directory name
3. Zero personal local paths (e.g. /Users/<name>/) leaked anywhere in tracked files
4. All regression tests in skills/short-drama-autopipeline/tests/ pass
"""
import json
import os
import re
import subprocess as sp
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS_DIR = os.path.join(ROOT, "skills")


def check_plugin_json() -> str:
    p = os.path.join(ROOT, "plugin.json")
    assert os.path.isfile(p), f"Missing {p}"
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    for k in ("name", "version", "description"):
        assert data.get(k), f"plugin.json missing required field: {k}"
    print(f"[OK] plugin.json: {data['name']} v{data['version']}")
    return data["version"]


def check_skills():
    assert os.path.isdir(SKILLS_DIR), f"Missing {SKILLS_DIR}"
    skills = sorted(
        d for d in os.listdir(SKILLS_DIR)
        if os.path.isdir(os.path.join(SKILLS_DIR, d)) and not d.startswith(".")
    )
    assert len(skills) >= 3, f"Expected >= 3 skills, found {skills}"
    for s in skills:
        sm = os.path.join(SKILLS_DIR, s, "SKILL.md")
        assert os.path.isfile(sm), f"Missing {sm}"
        txt = open(sm, "r", encoding="utf-8").read()
        assert txt.startswith("---\n"), f"{sm}: missing YAML frontmatter"
        parts = txt.split("---\n", 2)
        assert len(parts) == 3, f"{sm}: malformed YAML frontmatter"
        fm = parts[1]
        m_name = re.search(r"^name:\s*([^\s]+)", fm, re.M)
        assert m_name and m_name.group(1).strip() == s, f"{sm}: name mismatch ({m_name.group(1) if m_name else None} != {s})"
        assert re.search(r"^description:\s*\S+", fm, re.M), f"{sm}: missing description"
        print(f"[OK] skill frontmatter: {s} ({len(txt.splitlines())} lines)")


def check_no_personal_paths():
    bad = []
    pat = re.compile(r"/Users/[A-Za-z0-9_.-]+/|/opt/miniconda3/")
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in (".git", "__pycache__")]
        for fn in fns:
            if fn.endswith((".pyc", ".png", ".jpg", ".mp4", ".zip")) or fn == "release_check.py":
                continue
            fp = os.path.join(dp, fn)
            try:
                content = open(fp, "r", encoding="utf-8").read()
            except UnicodeDecodeError:
                continue
            for idx, line in enumerate(content.splitlines(), 1):
                if pat.search(line):
                    bad.append(f"{os.path.relpath(fp, ROOT)}:{idx}: {line.strip()[:120]}")
    assert not bad, "Personal paths found:\n" + "\n".join(bad)
    print("[OK] zero personal /Users/ or /opt/miniconda3/ paths")


def check_unit_tests():
    ran = 0
    for s in sorted(os.listdir(SKILLS_DIR)):
        test_dir = os.path.join(SKILLS_DIR, s, "tests")
        if os.path.isdir(test_dir) and any(
            fn.startswith("test_") and fn.endswith(".py") for fn in os.listdir(test_dir)
        ):
            print(f"[TEST] discovering tests in skills/{s}/tests")
            sp.check_call([sys.executable, "-m", "unittest", "discover", "-s", test_dir, "-v"])
            ran += 1
    assert ran > 0, "No test directories found under skills/*/tests"
    print(f"[OK] unit tests passed ({ran} skill suite(s))")


def main():
    check_plugin_json()
    check_skills()
    check_no_personal_paths()
    check_unit_tests()
    print("\nALL RELEASE CHECKS PASSED.")


if __name__ == "__main__":
    main()
