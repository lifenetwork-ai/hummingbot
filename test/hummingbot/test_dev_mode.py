import subprocess

from hummingbot import check_dev_mode


def test_dev_mode_is_quiet_on_detached_head(tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "--quiet", "--initial-branch=development"], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "--quiet", "--allow-empty", "--no-gpg-sign", "-m", "fixture"], check=True)
    assert check_dev_mode() is True

    subprocess.run(["git", "checkout", "--quiet", "--detach"], check=True)
    capfd.readouterr()
    assert check_dev_mode() is False
    assert capfd.readouterr().err == ""
