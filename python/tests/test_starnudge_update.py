"""StarNudge software updates from the phone page: looking for one, installing
it, confirming it after the restart, and undoing it when it does not come up.

These use real git, on throwaway repositories in a temporary folder: a
"published" repository standing in for GitHub and a "device" clone of it. The
restart, the one-time system steps, the web server and the clock are
stand-ins. What a real Pi does (systemd restarting the service, the package
install, the phone page answering on port 80) is not exercised here.
"""

import json
import os
import subprocess

import pytest

from PiFinder import starnudge_update as update


def git(folder, *args):
    done = subprocess.run(
        ["git", "-C", str(folder), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(
            os.environ,
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.invalid",
        ),
    )
    assert done.returncode == 0, done.stdout.decode()
    return done.stdout.decode().strip()


class Bench:
    """A published repository and a device that follows it."""

    def __init__(self, tmp_path, monkeypatch):
        self.published = tmp_path / "published"
        self.device = tmp_path / "device"
        self.marker_file = str(tmp_path / "update.json")
        self.log_file = str(tmp_path / "update.log")
        self.published.mkdir()
        git(self.published, "init", "-q", "-b", update.BRANCH)
        self.publish({"version.txt": "2.6.4\n", "python/app.py": "x = 1\n"}, "first")
        git(tmp_path, "clone", "-q", str(self.published), str(self.device))
        # The device believes it follows the StarNudge repository, and git is
        # told to fetch from the stand-in instead
        url = "https://github.com/JTR616/StarNudge.git"
        git(self.device, "config", f"url.{self.published}.insteadOf", url)
        git(self.device, "config", "remote.origin.url", url)
        monkeypatch.setattr(update.starnudge_wifi, "saved_mode", lambda: "Client")
        self.restarts = []
        self.steps_run = []
        self.steps_work = True

    def publish(self, files, subject):
        for name, content in files.items():
            path = self.published / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        git(self.published, "add", "-A")
        git(self.published, "commit", "-q", "-m", subject)
        return git(self.published, "rev-parse", "HEAD")

    def head(self):
        return git(self.device, "rev-parse", "HEAD")

    def marker(self):
        return update.marker(self.marker_file)

    def steps(self, repo, log_file):
        self.steps_run.append(repo)
        return self.steps_work

    def updater(self):
        return update.Updater(
            str(self.device), self.marker_file, self.log_file, self.steps
        )

    def install(self):
        return self.updater().run(lambda: self.restarts.append("software"))

    def confirmer(self, answers=lambda: True):
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds

        return update.Confirmer(
            str(self.device),
            self.marker_file,
            self.log_file,
            answers=answers,
            clock=lambda: self.now,
            sleep=sleep,
        )

    def check(self):
        return update.check(str(self.device), self.marker_file)


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


# --------------------------------------------------------------------------- #
# Looking
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_installed_reports_commit_date_branch_and_base(bench):
    here = update.installed(str(bench.device))
    assert here["commit"] == bench.head()[:8]
    assert len(here["date"]) == 10 and here["date"][4] == "-"
    assert here["branch"] == update.BRANCH
    assert here["base"] == "2.6.4"


@pytest.mark.unit
def test_up_to_date_device_is_offered_nothing(bench):
    found = bench.check()
    assert found["available"] is False
    assert found["behind"] == 0
    assert found["blocked"] == ""


@pytest.mark.unit
def test_newer_version_is_offered_with_what_changed(bench):
    bench.publish({"python/app.py": "x = 2\n"}, "StarNudge: brighter arrows")
    new = bench.publish({"python/app.py": "x = 3\n"}, "Fix the clock")
    found = bench.check()
    assert found["available"] is True
    assert found["behind"] == 2
    assert found["target"] == new
    assert found["latest"]["commit"] == new[:8]
    # Newest first, with the "StarNudge: " prefix dropped
    assert found["changes"] == ["Fix the clock", "brighter arrows"]
    # Looking changes nothing on the device
    assert bench.head() != new


@pytest.mark.unit
def test_check_says_so_when_github_cannot_be_reached(bench, monkeypatch):
    git(bench.device, "config", f"url.{bench.published}-gone.insteadOf", "https://")
    git(bench.device, "config", "--unset", f"url.{bench.published}.insteadOf")
    with pytest.raises(update.UpdateError) as failure:
        bench.check()
    assert "Could not reach GitHub" in str(failure.value)
    monkeypatch.setattr(update.starnudge_wifi, "saved_mode", lambda: "AP")
    with pytest.raises(update.UpdateError) as failure:
        bench.check()
    assert "own Wi-Fi network" in str(failure.value)
    assert "Client" in str(failure.value)


@pytest.mark.unit
def test_device_on_another_branch_is_refused(bench):
    git(bench.device, "checkout", "-q", "-b", "review/something")
    with pytest.raises(update.UpdateError) as failure:
        bench.check()
    assert "test version" in str(failure.value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/brickbots/PiFinder.git",
        "https://github.com/someone-else/StarNudge",
        "https://example.com/JTR616/StarNudge.git",
    ],
)
def test_device_following_another_repository_is_refused(bench, url):
    git(bench.device, "config", "remote.origin.url", url)
    with pytest.raises(update.UpdateError) as failure:
        bench.check()
    assert "StarNudge repository" in str(failure.value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/JTR616/StarNudge.git",
        "https://github.com/jtr616/starnudge",
        "https://github.com/JTR616/StarNudge/",
        "git@github.com:JTR616/StarNudge.git",
    ],
)
def test_spellings_of_the_starnudge_repository_are_accepted(bench, url):
    git(bench.device, "config", "remote.origin.url", url)
    assert update._remote_key(str(bench.device)) == update.REPO_KEY


@pytest.mark.unit
def test_files_changed_by_hand_block_the_update(bench):
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    (bench.device / "python/app.py").write_text("x = 'mine'\n")
    found = bench.check()
    assert found["available"] is False
    assert "changed by hand" in found["blocked"]
    with pytest.raises(update.UpdateError):
        bench.install()
    assert (bench.device / "python/app.py").read_text() == "x = 'mine'\n"
    assert bench.restarts == []


@pytest.mark.unit
def test_untracked_files_do_not_block_the_update(bench):
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    (bench.device / "wifi_status.txt").write_text("Client")
    assert bench.check()["available"] is True


@pytest.mark.unit
def test_rebuilt_history_blocks_the_update(bench):
    git(bench.published, "commit", "-q", "--amend", "-m", "first, rewritten")
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    found = bench.check()
    assert found["available"] is False
    assert "rebuilt" in found["blocked"]


# --------------------------------------------------------------------------- #
# Installing
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_install_moves_to_the_new_version_and_asks_for_a_restart(bench):
    old = bench.head()
    new = bench.publish({"python/app.py": "x = 2\n"}, "newer")
    assert bench.install() == new
    assert bench.head() == new
    assert (bench.device / "python/app.py").read_text() == "x = 2\n"
    assert bench.restarts == ["software"]
    assert bench.marker() == {"state": "pending", "from": old, "to": new, "starts": 0}
    # Nothing that needs the system steps changed, so they were left alone
    assert bench.steps_run == []


@pytest.mark.unit
def test_install_when_up_to_date_changes_nothing(bench):
    with pytest.raises(update.UpdateError) as failure:
        bench.install()
    assert "up to date" in str(failure.value)
    assert bench.restarts == []
    assert bench.marker() == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "python/requirements.txt",
        "pifinder_post_update.sh",
        "migration_source/starnudge_9.sh",
        ".gitmodules",
    ],
)
def test_system_steps_run_only_when_the_update_changed_them(bench, path):
    bench.publish({path: "changed\n"}, "needs the steps")
    bench.install()
    assert bench.steps_run == [str(bench.device)]
    assert bench.restarts == ["software"]


@pytest.mark.unit
def test_failed_system_steps_put_the_old_version_back(bench):
    old = bench.head()
    bench.publish({"python/requirements.txt": "nothing==0\n"}, "needs the steps")
    bench.steps_work = False
    with pytest.raises(update.UpdateError) as failure:
        bench.install()
    assert "undone" in str(failure.value)
    assert bench.head() == old
    assert not (bench.device / "python/requirements.txt").exists()
    assert bench.restarts == []
    assert bench.marker()["state"] == "failed"


@pytest.mark.unit
@pytest.mark.parametrize(
    "name, content",
    [
        ("python/app.py", "def broken(:\n"),
        ("default_config.json", '{"restart_on_crash": true,}\n'),
    ],
)
def test_malformed_new_version_is_never_started(bench, name, content):
    old = bench.head()
    bench.publish({name: content}, "broken")
    with pytest.raises(update.UpdateError) as failure:
        bench.install()
    assert "has a fault" in str(failure.value)
    assert bench.head() == old
    assert bench.restarts == []
    assert bench.marker()["state"] == "failed"
    assert name in open(bench.log_file).read()


@pytest.mark.unit
def test_logging_config_with_comments_is_not_called_a_fault(bench):
    bench.publish(
        {"python/logconf_default.json": '{\n  // a comment\n  "version": 1\n}\n'},
        "logging",
    )
    bench.install()
    assert bench.restarts == ["software"]


@pytest.mark.unit
def test_deleted_files_are_not_checked(bench):
    git(bench.published, "rm", "-q", "python/app.py")
    new = bench.publish({"python/other.py": "y = 1\n"}, "moved")
    assert bench.install() == new


@pytest.mark.unit
def test_only_one_update_runs_at_a_time(bench):
    updater = bench.updater()
    updater._progress["running"] = True
    assert updater.begin(lambda: None) is False


@pytest.mark.unit
def test_background_update_reports_its_error_to_the_page(bench):
    updater = bench.updater()
    updater._run_quietly(lambda: None)
    progress = updater.progress()
    assert progress["running"] is False
    assert "up to date" in progress["error"]


# --------------------------------------------------------------------------- #
# After the restart
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_no_marker_means_nothing_to_do(bench):
    assert bench.confirmer().at_startup() == "none"
    assert update.start(bench.confirmer()) == "none"


@pytest.mark.unit
def test_update_is_confirmed_when_the_page_answers(bench):
    old = bench.head()
    new = bench.publish({"python/app.py": "x = 2\n"}, "newer")
    bench.install()
    confirmer = bench.confirmer(answers=lambda: bench.now >= 30)
    assert confirmer.at_startup() == "watch"
    assert bench.marker()["starts"] == 1
    assert confirmer.watch() == "ok"
    state = bench.marker()
    assert (state["state"], state["from"], state["to"]) == ("ok", old, new)
    assert bench.head() == new
    # The next start has nothing to do
    assert bench.confirmer().at_startup() == "none"


@pytest.mark.unit
def test_update_is_undone_when_the_page_never_answers(bench):
    old = bench.head()
    new = bench.publish({"python/app.py": "x = 2\n"}, "newer")
    bench.install()
    confirmer = bench.confirmer(answers=lambda: False)
    assert confirmer.at_startup() == "watch"
    assert confirmer.watch() == "undone"
    assert bench.now >= update.CONFIRM_SECONDS
    assert bench.head() == old
    assert (bench.device / "python/app.py").read_text() == "x = 1\n"
    state = bench.marker()
    assert (state["state"], state["from"], state["to"]) == ("rolled-back", old, new)


@pytest.mark.unit
def test_update_is_undone_on_the_start_after_its_last(bench):
    """A new version that keeps stopping before the page answers: each start
    is counted, and the one after ``MAX_STARTS`` puts the old version back
    before anything else runs."""
    old = bench.head()
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    bench.install()
    for start in range(1, update.MAX_STARTS + 1):
        assert bench.confirmer().at_startup() == "watch"
        assert bench.marker()["starts"] == start
    assert bench.confirmer().at_startup() == "undone"
    assert bench.head() == old
    assert bench.marker()["state"] == "rolled-back"
    # The old version then starts normally
    assert bench.confirmer().at_startup() == "none"


@pytest.mark.unit
def test_start_reports_undone_so_the_caller_exits(bench):
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    bench.install()
    state = bench.marker()
    state["starts"] = update.MAX_STARTS
    with open(bench.marker_file, "w") as out:
        json.dump(state, out)
    assert update.start(bench.confirmer()) == "undone"


@pytest.mark.unit
def test_undone_update_is_not_offered_again_but_a_newer_one_is(bench):
    bench.publish({"python/app.py": "x = 2\n"}, "bad")
    bench.install()
    bench.confirmer(answers=lambda: False).watch()
    found = bench.check()
    assert found["available"] is False
    assert "not offered again" in found["blocked"]
    with pytest.raises(update.UpdateError):
        bench.install()

    fixed = bench.publish({"python/app.py": "x = 3\n"}, "fixed")
    assert bench.check()["available"] is True
    assert bench.install() == fixed
    assert bench.confirmer().watch() == "ok"


@pytest.mark.unit
def test_update_interrupted_before_install_is_forgotten(bench):
    old = bench.head()
    new = bench.publish({"python/app.py": "x = 2\n"}, "newer")
    with open(bench.marker_file, "w") as out:
        json.dump({"state": "applying", "from": old, "to": new}, out)
    assert bench.confirmer().at_startup() == "none"
    assert bench.marker()["state"] == "failed"
    assert bench.head() == old


@pytest.mark.unit
def test_update_interrupted_after_install_is_watched(bench):
    """Power lost between the files changing and the restart: the new version
    is in place, so it gets confirmed or undone like any other."""
    old = bench.head()
    new = bench.publish({"python/app.py": "x = 2\n"}, "newer")
    git(bench.device, "fetch", "-q", "origin")
    git(bench.device, "merge", "-q", "--ff-only", new)
    with open(bench.marker_file, "w") as out:
        json.dump({"state": "applying", "from": old, "to": new}, out)
    confirmer = bench.confirmer(answers=lambda: False)
    assert confirmer.at_startup() == "watch"
    assert confirmer.watch() == "undone"
    assert bench.head() == old


@pytest.mark.unit
def test_software_changed_some_other_way_is_left_alone(bench):
    """Updated over SSH while an update was pending: not ours to undo."""
    bench.publish({"python/app.py": "x = 2\n"}, "newer")
    bench.install()
    newest = bench.publish({"python/app.py": "x = 3\n"}, "newest")
    git(bench.device, "pull", "-q")
    assert bench.confirmer().at_startup() == "none"
    assert bench.head() == newest


@pytest.mark.unit
def test_start_never_raises(bench, monkeypatch):
    with open(bench.marker_file, "w") as out:
        out.write("{not json")
    assert update.start(bench.confirmer()) == "none"

    class Broken(update.Confirmer):
        def at_startup(self):
            raise RuntimeError("boom")

    broken = Broken(str(bench.device), bench.marker_file, bench.log_file)
    assert update.start(broken) == "error"


@pytest.mark.unit
def test_web_answers_is_false_when_nothing_listens():
    assert update.web_answers(ports=(1,), timeout=0.5) is False


# --------------------------------------------------------------------------- #
# What the page is told
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "state, words",
    [
        ({}, ""),
        ({"state": "ok", "to": "a" * 40}, ""),
        ({"state": "failed", "to": "a" * 40}, ""),
        ({"state": "pending", "to": "a" * 40}, "Finishing the update"),
        ({"state": "rolled-back", "to": "a" * 40}, "was undone"),
        ({"state": "stuck", "to": "a" * 40}, "could not be"),
    ],
)
def test_page_wording_for_the_last_update(state, words):
    last = update._last(state)
    assert last["state"] == state.get("state", "")
    assert (words in last["text"]) if words else last["text"] == ""
    assert "—" not in last["text"]


@pytest.mark.unit
def test_status_does_not_use_the_network(bench, monkeypatch):
    monkeypatch.setattr(update, "check", lambda *a, **k: pytest.fail("used network"))
    report = update.status(str(bench.device), bench.marker_file)
    assert report["installed"]["commit"] == bench.head()[:8]
    assert report["progress"]["running"] is False
    assert report["last"]["state"] == ""
