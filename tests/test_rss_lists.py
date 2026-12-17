import textwrap

import pytest

from gleanerd.config import ConfigError, load_config, rss_sources, source_processing
from gleanerd.sources.telegram_folders import apply_folder_sources

_CRITERIA = """
[criteria]
keep = "A software release."
drop = "An advertisement."

[telegram.folders.news]
title = "News"
"""


def _load(tmp_path, config: str, **files: str):
    for name, text in files.items():
        (tmp_path / name).write_text(textwrap.dedent(text), encoding="utf-8")
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(config), encoding="utf-8")
    return load_config(path)


def test_list_urls_become_rss_sources_with_the_list_settings(tmp_path):
    config = _load(
        tmp_path,
        _CRITERIA
        + """
        [rss.lists.it]
        folder = "news"
        file = "feeds-it.txt"
        processing = "external"
        keep_uncertain = true
        highlight = ["keep"]
        ignore = ["drop"]
        """,
        **{
            "feeds-it.txt": """
            # IT news
            https://a.example/feed.xml

            https://b.example/rss
            """
        },
    )

    feeds = rss_sources(config)

    assert sorted(feeds.values()) == [
        "https://a.example/feed.xml",
        "https://b.example/rss",
    ]
    for source_id in feeds:
        assert source_processing(config, source_id) == "external"
        assert source_id in config.keep_uncertain_sources
        assert config.source_criteria[source_id] == {
            "keep": "highlight",
            "drop": "ignore",
        }


def test_unbound_list_applies_no_criteria_and_is_local(tmp_path):
    config = _load(
        tmp_path,
        _CRITERIA + '[rss.lists.it]\nfolder = "news"\nfile = "feeds.txt"\n',
        **{"feeds.txt": "https://a.example/feed.xml\n"},
    )

    (source_id,) = rss_sources(config)

    assert source_processing(config, source_id) == "local"
    assert source_id not in config.source_criteria
    assert source_id not in config.keep_uncertain_sources


def test_url_in_two_lists_is_one_source_with_the_strictest_settings(tmp_path):
    config = _load(
        tmp_path,
        _CRITERIA
        + """
        [rss.lists.a]
        folder = "news"
        file = "a.txt"
        processing = "external"
        ignore = ["keep"]

        [rss.lists.b]
        folder = "news"
        file = "b.txt"
        processing = "local"
        highlight = ["keep"]
        """,
        **{
            "a.txt": "https://x.example/feed\n",
            "b.txt": "https://x.example/feed\nhttps://y.example/feed\n",
        },
    )

    feeds = rss_sources(config)
    shared = next(key for key, url in feeds.items() if url == "https://x.example/feed")

    assert len(feeds) == 2
    assert source_processing(config, shared) == "local"
    assert config.source_criteria[shared] == {"keep": "highlight"}


def test_disabled_list_adds_no_sources(tmp_path):
    config = _load(
        tmp_path,
        '[rss.lists.it]\nfolder = "news"\nfile = "feeds.txt"\nenabled = false\n',
        **{"feeds.txt": "https://a.example/feed.xml\n"},
    )

    assert rss_sources(config) == {}


def test_list_sources_survive_telegram_folder_merge(tmp_path):
    config = _load(
        tmp_path,
        _CRITERIA
        + """
        [rss.lists.it]
        folder = "news"
        file = "feeds.txt"
        keep_uncertain = true
        highlight = ["keep"]

        [telegram.folders.tech]
        title = "IT"
        """,
        **{"feeds.txt": "https://a.example/feed.xml\n"},
    )

    merged = apply_folder_sources(config, tmp_path)
    (source_id,) = rss_sources(merged)

    assert source_id in merged.keep_uncertain_sources
    assert merged.source_criteria[source_id] == {"keep": "highlight"}


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ('file = "missing.txt"', "missing.txt"),
        ("", "file"),
        ('file = "feeds.txt"\nhighlight = ["nope"]', "unknown criterion 'nope'"),
        ('file = "feeds.txt"\ndisable = ["keep"]', "can only highlight or ignore"),
        ('file = "feeds.txt"\nprocessing = "all"', "processing"),
        ('file = "bad.txt"', "bad.txt"),
    ],
)
def test_invalid_list_names_the_list_and_the_problem(tmp_path, section, message):
    with pytest.raises(ConfigError, match=message) as error:
        _load(
            tmp_path,
            _CRITERIA + f"[rss.lists.it]\nfolder = 'news'\n{section}\n",
            **{
                "feeds.txt": "https://a.example/feed.xml\n",
                "bad.txt": "ftp://secret.example/feed?token=SECRET\n",
            },
        )

    assert "it" in str(error.value)
    assert "SECRET" not in str(error.value)


def test_list_key_must_be_a_plain_name(tmp_path):
    with pytest.raises(ConfigError, match="letters, digits"):
        _load(
            tmp_path,
            '[rss.lists."a b"]\nfile = "feeds.txt"\n',
            **{"feeds.txt": ""},
        )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://exampleusername.livejournal.com/data/atom",
            "rss-exampleusername-livejournal-com",
        ),
        (
            "https://otherusername.livejournal.com/data/rss",
            "rss-otherusername-livejournal-com",
        ),
        ("https://techcrunch.com/feed/", "rss-techcrunch-com-feed"),
        ("https://feeds.bbci.co.uk/news/rss.xml", "rss-feeds-bbci-co-uk-news"),
        ("https://www.theverge.com/rss/index.xml", "rss-www-theverge-com"),
        ("https://www.wired.com/feed/rss", "rss-www-wired-com-feed"),
        ("https://xkcd.com/rss.xml", "rss-xkcd-com"),
        (
            "http://Example.com:8080/Blog/feed.php?cat=3",
            "rss-example-com-blog-feed-cat-3",
        ),
    ],
)
def test_source_names_are_read_from_the_feed_address(url, expected):
    from gleanerd.config import rss_source_id

    assert rss_source_id(url) == expected


def test_feeds_with_the_same_name_get_a_number_and_never_replace_a_source(tmp_path):
    config = _load(
        tmp_path,
        """
        [telegram.folders.news]
        title = "News"

        [sources.rss-xkcd-com]
        kind = "rss"
        url = "https://other.example/feed"
        folder = "news"

        [rss.lists.it]
        folder = "news"
        file = "feeds.txt"
        """,
        **{"feeds.txt": "https://xkcd.com/rss.xml\nhttps://xkcd.com/atom.xml\n"},
    )

    assert rss_sources(config) == {
        "rss-xkcd-com": "https://other.example/feed",
        "rss-xkcd-com-2": "https://xkcd.com/rss.xml",
        "rss-xkcd-com-3": "https://xkcd.com/atom.xml",
    }


def test_list_sources_use_the_topics_of_the_lists_folder(tmp_path):
    from gleanerd.config import source_folder

    config = _load(
        tmp_path,
        """
        [telegram.folders.news]
        title = "News"
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
        [rss.lists.it]
        folder = "news"
        file = "feeds.txt"
        """,
        **{"feeds.txt": "https://a.example/feed.xml\n"},
    )
    (source_id,) = rss_sources(config)
    assert source_folder(config, source_id) == "news"
