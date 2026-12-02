"""Which `eval-cores` ekn's evaluator asks for (nixidae/nixidae#1755).

sg1's render takes 42 s on one core and 25 s on eight, with the same output.
"""

from __future__ import annotations

from ekn.nix import EVAL_CORES, eval_settings


def test_a_nix_with_the_default_gets_ekns_cores() -> None:
    assert eval_settings(None, ambient="1", override=None) == {"eval-cores": EVAL_CORES}


def test_a_nix_without_parallel_evaluation_gets_no_setting() -> None:
    """A per-state setting the Nix does not name raises `UsageError`."""
    assert eval_settings(None, ambient=None, override="8") == {}


def test_the_callers_setting_wins() -> None:
    assert eval_settings({"eval-cores": "2"}, ambient="1", override="8") == {"eval-cores": "2"}


def test_the_override_wins_over_the_default() -> None:
    assert eval_settings(None, ambient="1", override="1") == {"eval-cores": "1"}


def test_a_value_the_host_set_is_kept() -> None:
    assert eval_settings(None, ambient="4", override=None) == {}


def test_the_profiler_runs_on_one_core() -> None:
    profiler = {"eval-profiler": "flamegraph"}
    assert eval_settings(profiler, ambient="1", override=None) == {**profiler, "eval-cores": "1"}


def test_other_settings_pass_through() -> None:
    assert eval_settings({"pure-eval": "false"}, ambient="1", override=None) == {
        "pure-eval": "false",
        "eval-cores": EVAL_CORES,
    }
