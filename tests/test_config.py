"""Config loading: the Strata model name rides in the environment (STRATA_MODEL).

The Strata server carries one model and swaps it now and then, so the swap has to be a
line in the untracked .env - not a commit to a tracked file. STRATA_MODEL therefore wins
over settings.toml for both Strata consumers ([llm] and the observer) and stays silent
when unset or blank. Stdlib unittest, no extra deps.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mlaya import config

TOML_WITH_LLM = '[llm]\nmodel = "from-the-file"\n'


class StrataModelEnvTest(unittest.TestCase):
    def _load(self, toml: str, env: dict[str, str]) -> config.Settings:
        """Load settings from a temp TOML with a hermetic environment.

        `load_env` is stubbed so the real .env cannot leak in, and STRATA_MODEL is
        dropped from the ambient environment first: this test decides what is set.
        """
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(toml)
            path = Path(f.name)
        self.addCleanup(path.unlink)
        with mock.patch.object(config, "load_env", return_value=False), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STRATA_MODEL", None)
            os.environ.update(env)
            return config.load_settings(path)

    def test_the_env_model_feeds_both_strata_consumers(self) -> None:
        settings = self._load(TOML_WITH_LLM, {"STRATA_MODEL": "from-the-env"})
        self.assertEqual(settings.llm.model, "from-the-env")
        self.assertEqual(settings.observer.model, "from-the-env")

    def test_without_the_env_the_file_model_stands(self) -> None:
        settings = self._load(TOML_WITH_LLM, {})
        self.assertEqual(settings.llm.model, "from-the-file")

    def test_a_blank_env_model_is_no_opinion(self) -> None:
        settings = self._load(TOML_WITH_LLM, {"STRATA_MODEL": "   "})
        self.assertEqual(settings.llm.model, "from-the-file")

    def test_the_judge_is_not_strata_and_stays_out(self) -> None:
        settings = self._load(TOML_WITH_LLM, {"STRATA_MODEL": "from-the-env"})
        self.assertEqual(settings.judge.model, "nvidia/nemotron-3.5-super-vl:free")


if __name__ == "__main__":
    unittest.main()