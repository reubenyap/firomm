"""Exercise the tag job's actual Bash with local stand-ins for GitHub and sha256sum."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Draft job requires Unix Bash")
class DraftReleaseTests(unittest.TestCase):
    def test_only_a_new_tag_gets_a_draft(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/desktop.yml"
        job = workflow.read_text(encoding="utf8").split("\n  draft:\n")[1]
        self.assertIn("concurrency: draft-${{ github.ref }}", job)
        script = dedent(job.split("run: |\n", 1)[1])
        stub = """
            sha256sum() { return 0; }
            gh() {
                case "$*" in
                    "api repos/test/app/commits/v1.2.3 --jq .sha") echo abc ;;
                    "api --paginate repos/test/app/releases?per_page=100 --jq .[].tag_name")
                        if [[ "$TAGS" == error ]]; then return 1; fi
                        printf '%s\\n' "$TAGS" ;;
                    "release create v1.2.3 --repo test/app --verify-tag --draft "*) echo created ;;
                    *) exit 2 ;;
                esac
            }
        """
        # A draft and a publication both produce the same exact tag_name.
        for tags, create in (
            ("", True),
            ("v1.2.30", True),
            ("v2\nv1.2.3\nv1", False),
            ("error", False),
        ):
            with self.subTest(tags=tags), TemporaryDirectory() as folder:
                result = subprocess.run(
                    ["bash", "-e", "-c", stub + script],
                    check=False,
                    cwd=folder,
                    env={
                        "GITHUB_REF_NAME": "v1.2.3",
                        "GITHUB_REPOSITORY": "test/app",
                        "GITHUB_SHA": "abc",
                        "TAGS": tags,
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, int(tags == "error"), result.stderr)
                self.assertEqual(result.stdout.splitlines().count("created"), int(create))
