from types import SimpleNamespace

from gleanerd.diagnostics import channel_label, describe, without_query


def test_describe_keeps_the_cause_and_notes():
    try:
        try:
            raise OSError("connection refused")
        except OSError as cause:
            error = RuntimeError("export failed")
            error.add_note("model fixture, publications 7")
            raise error from cause
    except RuntimeError as error:
        text = describe(error)

    assert text == (
        "RuntimeError: export failed [model fixture, publications 7] "
        "<- OSError: connection refused"
    )


def test_a_logged_url_loses_its_query_and_credentials():
    url = "https://user:secret@feeds.example.org:8443/rss.xml?token=key#top"

    assert without_query(url) == "https://feeds.example.org:8443/rss.xml"


def test_a_channel_label_names_its_topics():
    config = SimpleNamespace(
        destinations={"it.ai": -100123, "it.misc": -100123, "politics.front": -100456},
        topics={"it.ai": {"title": "IT.AI"}, "it.misc": {}},
    )

    assert channel_label(config, -100123) == "-100123 (it.ai 'IT.AI', it.misc)"
    assert channel_label(config, -100789) == "-100789"
