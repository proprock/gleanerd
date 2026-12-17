import pytest

from gleanerd.config import ConfigError, load_config
from gleanerd.processing.criteria import has_erid_marker


@pytest.mark.parametrize(
    "text",
    [
        "Промокод. erid: A5d693kZm9p",
        "Реклама | ERID:Ab1234. Подробности ниже.",
        "До конца недели\nerid :\u00a0Z2u9f1xL",
        "A" * 3500 + " (eRiD: 123abc45)",
    ],
)
def test_erid_accepts_inline_or_trailing_alphanumeric_ids(text):
    assert has_erid_marker(text)


@pytest.mark.parametrize(
    "text",
    [
        "erid:",
        "erid: <token>",
        "erid: хэш",
        "otherid: A7123",
        "Erid: A71_23",
        "erid: 5Z-abc",
        "erid: id_123",
        "В документации написано «erid: AB32009».",
        'Example: "erid: A7123".',
        "Use `erid: Ab13245` here.",
        "Пример: erid: Ab13245",
        "erid:\nNext paragraph.",
        "Correction: service recovered. erid: A7123",
        "Исправление времени запуска. erid: 12345xyz",
        "Открыты веса новой модели. erid: ABC12",
        "Download the model weights. erid: ABC12",
    ],
)
def test_erid_ambiguous_text_uses_ordinary_criteria(text):
    assert not has_erid_marker(text)


def test_erid_configuration_requires_a_declared_criterion(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[processing]\nerid_criterion="missing"\n')
    with pytest.raises(ConfigError, match="erid_criterion"):
        load_config(path)
    path.write_text(
        '[criteria]\nad="A promotion."\n[processing]\nerid_criterion="ad"\n'
    )
    assert load_config(path).erid_criterion == "ad"
