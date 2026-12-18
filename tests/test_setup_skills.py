"""The bundled skills: valid frontmatter, and nothing in them that the CLI does not accept."""
import pathlib
import re
import unittest

from bouncer import cli, paths

SKILLS = paths.skills_source_dir()
NAMES = ["bouncer", "bouncer-ops", "bouncer-setup"]
ROOT = pathlib.Path(__file__).resolve().parent.parent
FLAG_SOURCES = ["bouncer/commands.py", "bouncer/run.py", "bouncer/setup/init.py", "bouncer/setup/service.py",
                "bouncer/setup/integrate.py", "bouncer/setup/doctor.py", "bouncer/hook.py", "bouncer/node/cli.py"]
# flags of other programs that the skills legitimately mention
FOREIGN = {"--scope", "--user", "--version", "--locked",
           "--lease", "--actor", "--q"}                      # `bouncer log` builds these from a field list


def frontmatter(text):
    assert text.startswith("---\n"), "SKILL.md must start with ---"
    head, _, body = text[4:].partition("\n---\n")
    fields = {}
    for line in head.splitlines():
        k, _, v = line.partition(":")
        fields[k.strip()] = v.strip()
    return fields, body


class TestSkills(unittest.TestCase):
    def test_the_expected_skills_ship(self):
        have = sorted(p.name for p in SKILLS.iterdir() if (p / "SKILL.md").is_file())
        self.assertEqual(have, NAMES)

    def test_frontmatter(self):
        for n in NAMES:
            with self.subTest(skill=n):
                fm, body = frontmatter((SKILLS / n / "SKILL.md").read_text(encoding="utf-8"))
                self.assertEqual(set(fm), {"name", "description"})
                self.assertEqual(fm["name"], n)
                d = fm["description"]
                self.assertTrue(80 < len(d) <= 1024, len(d))
                self.assertIn("Use ", d)
                self.assertIn("Not for", d)                # each says when NOT to use it
                self.assertGreater(len(body.strip().splitlines()), 20)

    def test_every_command_they_mention_exists(self):
        for n in NAMES:
            text = (SKILLS / n / "SKILL.md").read_text(encoding="utf-8")
            for m in re.finditer(r"`bouncer(?:-hook)? ([a-z][a-z-]*)", text):
                sub = m.group(1)
                if m.group(0).startswith("`bouncer-hook"):
                    continue
                self.assertIn(sub, cli.SUBCOMMANDS, f"{n}: `bouncer {sub}`")

    def test_every_flag_they_mention_exists_somewhere_in_the_cli(self):
        known = set(FOREIGN)
        for f in FLAG_SOURCES:
            p = ROOT / f
            if p.exists():
                known |= set(re.findall(r'["\'](--[a-z][a-z0-9-]*)["\']', p.read_text(encoding="utf-8")))
        known |= {"--help"}
        for n in NAMES:
            text = (SKILLS / n / "SKILL.md").read_text(encoding="utf-8")
            for flag in set(re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]+)", text)):
                self.assertIn(flag, known, f"{n}: {flag}")

    def test_the_skills_tell_agents_the_human_only_rules(self):
        t = (SKILLS / "bouncer" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Never lift a hold", t)
        self.assertIn("BOUNCER_OK=1", t)
        self.assertIn("bouncer wait", t)
        self.assertIn("bouncer batch", t)
        self.assertIn("--name", t)


if __name__ == "__main__":
    unittest.main()
