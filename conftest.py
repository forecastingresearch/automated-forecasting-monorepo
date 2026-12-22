"""Every test runs without the installation's API keys: no test can spend, and
none passes only because a key happens to be on the machine. A test about keys
sets its own."""
import os
import tempfile

import pytest


@pytest.fixture(autouse=True)
def _no_installation_keys(monkeypatch):
    monkeypatch.setenv("FORECASTER_ENV_FILE", os.devnull)
    for name in [n for n in os.environ if n.endswith("_API_KEY")]:
        monkeypatch.delenv(name)


@pytest.fixture(scope="session", autouse=True)
def _temp_files_removed(tmp_path_factory):
    """Whatever the tests leave in the temp directory goes when the run ends,
    setUpClass's folders included."""
    tmp_path_factory.getbasetemp()  # pytest's own folder stays where it was
    with tempfile.TemporaryDirectory(prefix="fri-test-", ignore_cleanup_errors=True) as folder, \
            pytest.MonkeyPatch.context() as patch:
        patch.setenv("TMPDIR", folder)
        patch.setattr(tempfile, "tempdir", folder)
        yield
