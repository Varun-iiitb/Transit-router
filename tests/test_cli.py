"""Tests for the CLI ``load`` command."""

import pytest

from transit_router.cli import main

from sample_feed import make_sample_feed_zip


def test_load_command_prints_summary(tmp_path, capsys):
    zip_path = make_sample_feed_zip(tmp_path)
    exit_code = main(["load", str(zip_path)])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "Stops:" in out
    assert "Stop-time events:" in out
    # Counts from the sample feed.
    assert "3" in out  # stops / trips
    assert "9" in out  # stop-time events


def test_load_command_errors_on_bad_path(tmp_path, capsys):
    exit_code = main(["load", str(tmp_path / "nope.zip")])
    err = capsys.readouterr().err

    assert exit_code == 1
    assert "error:" in err


def test_no_command_exits_nonzero(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code != 0
