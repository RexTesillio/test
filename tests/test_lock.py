import pytest

from mktdata.lock import AlreadyRunning, single_instance


def test_second_lock_raises(tmp_path):
    p = tmp_path / "sub" / "run.lock"
    with single_instance(p):
        with pytest.raises(AlreadyRunning):
            with single_instance(p):
                pass
    with single_instance(p):
        pass


def test_lock_released_on_exception(tmp_path):
    p = tmp_path / "run.lock"
    with pytest.raises(ValueError):
        with single_instance(p):
            raise ValueError("boom")
    with single_instance(p):
        pass
