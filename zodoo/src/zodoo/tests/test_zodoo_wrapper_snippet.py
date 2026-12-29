"""The snippet that writes the `odoo` wrapper has to build without heredocs.

The builder of podman 4.9 does not know heredocs in a Dockerfile. printf does
the same job in every builder - as long as the wrapper comes out unchanged,
with a literal "$@" in it.
"""

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
SNIPPET = REPO_ROOT / "common_snippets" / "zodoo"


def test_the_snippet_has_no_heredoc():
    assert not re.search(r"<<-?\s*['\"]?\w", SNIPPET.read_text())


def test_the_wrapper_is_written_unchanged(tmp_path):
    [run] = [
        line[len("RUN ") :]
        for line in SNIPPET.read_text().splitlines()
        if line.startswith("RUN ") and '> "$ZODOO_ENV_DIR/bin/odoo"' in line
    ]
    (tmp_path / "bin").mkdir()
    subprocess.run(
        ["/bin/sh", "-c", run],
        check=True,
        env={**os.environ, "ZODOO_ENV_DIR": str(tmp_path)},
    )
    wrapper = tmp_path / "bin" / "odoo"
    assert wrapper.read_text() == (
        "#!/bin/bash\n"
        'exec "/opt/zodoo_pipx/venvs/zodoo/bin/python3" -m zodoo "$@"\n'
    )
    assert os.access(wrapper, os.X_OK)
