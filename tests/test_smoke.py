import pytest

from benchtab import ENV_PREFIX, NAME, __version__
from benchtab.cli import main


def test_version(capsys):
    with pytest.raises(SystemExit) as done:
        main(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out.strip() == f"{NAME} {__version__}"


def test_names_are_consistent():
    assert ENV_PREFIX == NAME.upper() + "_"
