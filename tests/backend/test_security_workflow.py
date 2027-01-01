import os
import subprocess
import textwrap
import unittest
from pathlib import Path

WORKFLOW = Path(".github/workflows/security.yml")
BASH = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git/bin/bash.exe"
STUBS = r"""
PATH=''
python() { echo python; printf 'setup <%s>\n' "$@"; return "$SETUP"; }
pip-audit() {
    echo audit; printf 'arg <%s>\n' "$@"
    if [[ $1 == --strict && $4 == . ]]; then
        return "$PROJECT"
    fi
    return "$OCI"
}
"""


class SecurityWorkflowTest(unittest.TestCase):
    def test_python_audits(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        step = "      - name: Audit Python dependencies\n        run: |\n"
        self.assertEqual(workflow.count(step), 1)
        script = textwrap.dedent(workflow.split(step)[1].split("\n      - ", 1)[0])
        if os.name == "nt" and not BASH.is_file():
            self.skipTest("Git Bash required on Windows")
        bash = str(BASH) if os.name == "nt" else "/bin/bash"
        cases = [(0, 0, 0), (0, 1, 0), (0, 0, 1), (0, 1, 1), (0, 2, 0), (7, 0, 0)]
        for setup, project, oci in cases:
            with self.subTest(setup=setup, project=project, oci=oci):
                result = subprocess.run(
                    [bash, "--noprofile", "--norc", "-e", "-c", STUBS + script],
                    env={
                        **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}),
                        "SETUP": str(setup),
                        "PROJECT": str(project),
                        "OCI": str(oci),
                    },
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(
                    result.returncode, setup or int(bool(project or oci)), result.stderr
                )
                expected = [
                    "python",
                    *(
                        f"setup <{arg}>"
                        for arg in ["-m", "pip", "install", "--upgrade", "pip", "pip-audit"]
                    ),
                ]
                if not setup:
                    common = ["--strict", "--progress-spinner", "off"]
                    lock = [
                        "--disable-pip",
                        "--require-hashes",
                        "-r",
                        "deploy/oci-cli-requirements.txt",
                    ]
                    expected.extend(
                        [
                            "Auditing project dependencies",
                            "audit",
                            *(f"arg <{arg}>" for arg in [*common, "."]),
                            "Auditing OCI CLI dependencies",
                            "audit",
                            *(f"arg <{arg}>" for arg in [*common, *lock]),
                            f"Audit exit codes: project={project} oci={oci}",
                        ]
                    )
                self.assertEqual(result.stdout.splitlines(), expected)
