from datetime import datetime

from szurubooru import db, model, search


def test_cached_results_can_load_more_in_a_later_request(
    post_factory, user_factory
):
    post = post_factory()
    post.user = user_factory(name="uploader")
    post.creation_time = datetime(2000, 1, 1)
    post.source = "http://example.com"
    db.session.add(post)
    db.session.commit()
    db.session.expunge_all()
    executor = search.Executor(search.configs.PostSearchConfig())

    executor.execute("", 0, 10)
    db.session.expunge_all()  # what ending a request does
    _count, (cached,) = executor.execute("", 0, 10)

    # relationships and deferred columns that the first request didn't touch
    assert cached.user.name == "uploader"
    assert cached.proposed_tags == []
    assert cached.relations == []
    assert cached.note_count == 0
