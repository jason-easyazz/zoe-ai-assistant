"""Hermetic tests for run.sh's container/image lifecycle (lifecycle.sh). No real docker: a fake `docker` on PATH logs
its argv. Proves teardown removes only what THIS run created, under per-run unique names, never a fixed shared name."""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

HERE = Path(__file__).resolve().parent
FIXED_OLD_NAME = "p0-2-root-paths-lab"


def _sh(tmp_path: Path, body: str) -> list[list[str]]:
    """Source lifecycle.sh with a fake docker; return the docker argv list (one entry per call)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    log.write_text("")
    fake = bindir / "docker"
    fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    subprocess.run(["sh", "-c", f'. "{HERE}/lifecycle.sh"\nset -e\n{body}'], check=True, env=env, cwd=tmp_path)
    return [line.split() for line in log.read_text().splitlines()]


def test_names_are_unique_per_run(tmp_path):
    out = subprocess.run(
        ["sh", "-c", f'. "{HERE}/lifecycle.sh"; lab_init_names; echo "$NAME $IMAGE"; lab_init_names; echo "$NAME $IMAGE"'],
        check=True, capture_output=True, text=True, cwd=tmp_path).stdout.split("\n")
    first, second = (line.split() for line in out[:2])
    assert first != second and first[0] != second[0] and first[1] != second[1]
    for name, image in (first, second):
        assert name.startswith(FIXED_OLD_NAME + "-") and name != FIXED_OLD_NAME
        assert re.fullmatch(FIXED_OLD_NAME + r":run-[0-9]+-[0-9]+-[0-9a-f]{8}", image)


def test_teardown_removes_only_what_this_run_made(tmp_path):
    calls = _sh(tmp_path, 'lab_init_names; MADE_IMAGE=1; MADE_CID=abc123; lab_teardown "" ""; echo "$IMAGE" > img')
    image = (tmp_path / "img").read_text().strip()
    assert calls == [["rm", "-f", "abc123"], ["rmi", image]]
    assert all(FIXED_OLD_NAME not in c or c == ["rmi", image] for c in calls)
    assert "-f" not in calls[1]


def test_teardown_touches_nothing_when_nothing_was_created(tmp_path):
    # e.g. the build failed before the image existed, or `docker create` never returned an id.
    assert _sh(tmp_path, 'lab_init_names; lab_teardown "" ""') == []
    assert _sh(tmp_path, 'lab_init_names; MADE_IMAGE=0; MADE_CID=""; lab_teardown "--keep-image" ""') == []


def test_keep_image_removes_the_container_but_not_the_image(tmp_path):
    calls = _sh(tmp_path, 'lab_init_names; MADE_IMAGE=1; MADE_CID=abc123; lab_teardown --keep-image ""')
    assert calls == [["rm", "-f", "abc123"]]


def test_run_sh_has_no_fixed_name_and_uses_what_it_created():
    run = (HERE / "run.sh").read_text()
    assert not re.search(r'^(NAME|IMAGE)=p0-2-root-paths-lab', run, re.M), "no fixed container/image name"
    assert not re.search(r'docker\s+rm(i)?\s+-f\s+"\$(NAME|IMAGE)"', run), "no force-remove by name"
    assert "rmi -f" not in run and "rmi -f" not in (HERE / "lifecycle.sh").read_text()
    assert '. "$here/lifecycle.sh"' in run and "lab_init_names" in run and "MADE_CID=" in run and "MADE_IMAGE=1" in run
    assert os.access(HERE / "run.sh", os.X_OK)
