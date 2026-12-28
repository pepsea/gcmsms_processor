import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import desktop

def test_only_one_can_run(tmp_path):
    first = desktop.lock_or_none(tmp_path / "a.lock")
    assert first and desktop.lock_or_none(tmp_path / "a.lock") is None
    first.close()
    assert desktop.lock_or_none(tmp_path / "a.lock")
