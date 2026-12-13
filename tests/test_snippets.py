import pytest

from wayswitch import snippets
from wayswitch.config import Config


def test_case_marker_escape_and_order(tmp_path):
    assert not Config().general.snippets_enabled
    path = tmp_path / "snippets.toml"
    path.write_text("[[snippet]]\ntrigger='Thx'\ntext='abc|d\\|e'\n", encoding="utf8")
    table = snippets.load(path)
    assert table["thx"].expand("THX") == ("ABCD|E ", 3)
    assert table["thx"].expand("Thx") == ("Abcd|e ", 3)
    assert table["thx"].expand("thx") == ("abcd|e ", 3)


@pytest.mark.parametrize("bad", ["a|b|", "\\x", "a\nb", "z"*513])
def test_invalid_table_is_rejected(bad, tmp_path):
    p = tmp_path / "snippets.toml"
    p.write_text("[[snippet]]\ntrigger='a'\ntext='" + bad + "'", encoding="utf8")
    with pytest.raises(ValueError):
        snippets.load(p)
