from __future__ import annotations

from quant_workbench.cli import main


def test_corrupt_database_returns_readable_failure(tmp_path, capsys):
    path = tmp_path / "bad.db"
    path.write_text("this is not a sqlite database", encoding="utf-8")

    code = main(["data-check", "--db", str(path)])

    output = capsys.readouterr().out
    assert code == 1
    assert "数据库无法读取" in output
    assert "Traceback" not in output
