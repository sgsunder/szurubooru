from unittest.mock import patch

import pytest

from szurubooru import api, db, errors, model
from szurubooru.func import posts, tags


@pytest.fixture(autouse=True)
def inject_config(config_injector):
    config_injector(
        {
            "data_url": "http://example.com/",
            "data_dir": "/nonexistent",
            "secret": "secret",
            "tag_category_name_regex": r"^\S+$",
            "tag_name_regex": r"^\S+$",
            "privileges": {
                "posts:edit:proposed_tags": model.User.RANK_REGULAR,
                "posts:view": model.User.RANK_REGULAR,
            },
        }
    )


@pytest.fixture
def call(user_factory, context_factory):
    user = user_factory(rank=model.User.RANK_REGULAR)

    def inner(func, post, tag_names, options="proposedTags,version"):
        return func(
            context_factory(
                params={"tags": tag_names, "fields": options}, user=user
            ),
            {"post_id": post.post_id},
        )

    return inner


@pytest.fixture
def post(post_factory):
    post = post_factory()
    db.session.add(post)
    db.session.flush()
    return post


def test_setting_proposed_tags(call, post, tag_factory, tag_category_factory):
    category = tag_category_factory(name="artist")
    tag = tag_factory(names=["primary", "alias"], category=category)
    db.session.add(tag)
    db.session.flush()
    version = post.version

    result = call(
        api.post_api.set_post_proposed_tags,
        post,
        ["ALIAS", "unknown", "primary", "Unknown"],
    )

    assert result == {
        "version": version,
        "proposedTags": [
            {
                "names": ["primary", "alias"],
                "category": "artist",
                "usages": 0,
            },
            {"names": ["unknown"], "category": None, "usages": 0},
        ],
    }
    assert post.tags == []
    assert post.last_edit_time is None
    assert tags.try_get_tag_by_name("unknown") is None


def test_setting_empty_list_clears_proposed_tags(call, post):
    call(api.post_api.set_post_proposed_tags, post, ["a"])
    call(api.post_api.set_post_proposed_tags, post, [])
    assert post.proposed_tags == []
    assert db.session.query(model.PostProposedTag).count() == 0


def test_adding_proposed_tags(call, post):
    call(api.post_api.add_post_proposed_tags, post, ["a", "b"])
    call(api.post_api.add_post_proposed_tags, post, ["B", "c"])
    assert post.proposed_tags == ["a", "b", "c"]


def test_removing_proposed_tags(call, post, tag_factory):
    db.session.add(tag_factory(names=["primary", "alias"]))
    db.session.flush()
    version = post.version
    call(api.post_api.set_post_proposed_tags, post, ["alias", "b", "c"])

    result = call(
        api.post_api.remove_post_proposed_tags,
        post,
        ["Primary", "C", "not-proposed"],
    )

    assert post.proposed_tags == ["b"]
    assert result["version"] == version


def test_trying_to_remove_without_privileges(
    post, user_factory, context_factory
):
    with pytest.raises(errors.AuthError):
        api.post_api.remove_post_proposed_tags(
            context_factory(
                params={"tags": ["a"]},
                user=user_factory(rank=model.User.RANK_ANONYMOUS),
            ),
            {"post_id": post.post_id},
        )


def test_updating_post_keeps_version_check_and_drops_proposals(
    call, post, tag_factory, user_factory, context_factory, config_injector
):
    db.session.add(tag_factory(names=["a"]))
    db.session.flush()
    call(api.post_api.set_post_proposed_tags, post, ["a", "b"])
    config_injector(
        {"privileges": {"posts:edit:tags": model.User.RANK_REGULAR}}
    )
    version = post.version

    with patch("szurubooru.func.snapshots.modify"), patch(
        "szurubooru.func.posts.serialize_post"
    ):
        api.post_api.update_post(
            context_factory(
                params={"tags": ["a"], "version": version},
                user=user_factory(rank=model.User.RANK_REGULAR),
            ),
            {"post_id": post.post_id},
        )

    db.session.expire(post)
    assert post.proposed_tags == ["b"]
    assert post.version == version + 1


def test_deleting_post_deletes_proposals(call, post):
    call(api.post_api.set_post_proposed_tags, post, ["a"])
    posts.delete(post)
    db.session.flush()
    assert db.session.query(model.PostProposedTag).count() == 0


def test_applied_tags_are_not_proposed(call, post, tag_factory):
    post.tags = [tag_factory(names=["primary", "alias"])]
    db.session.flush()
    call(api.post_api.set_post_proposed_tags, post, ["ALIAS", "b"])
    assert post.proposed_tags == ["b"]
    call(api.post_api.add_post_proposed_tags, post, ["primary", "c"])
    assert post.proposed_tags == ["b", "c"]


def test_tagging_post_drops_matching_proposals(call, post, tag_factory):
    db.session.add(tag_factory(names=["primary", "alias"]))
    db.session.flush()
    call(api.post_api.set_post_proposed_tags, post, ["alias", "b"])

    posts.update_post_tags(post, ["PRIMARY"])
    db.session.flush()
    db.session.expire(post)
    assert post.proposed_tags == ["b"]

    # dropped proposals don't come back when the tag is removed
    posts.update_post_tags(post, [])
    db.session.flush()
    assert post.proposed_tags == ["b"]


@pytest.mark.parametrize("name", ["has space", ".", "x" * 200])
def test_trying_to_propose_invalid_tag_name(call, post, name):
    with pytest.raises(tags.InvalidTagNameError):
        call(api.post_api.set_post_proposed_tags, post, [name])


def test_trying_to_propose_without_privileges(
    post, user_factory, context_factory
):
    with pytest.raises(errors.AuthError):
        api.post_api.set_post_proposed_tags(
            context_factory(
                params={"tags": ["a"]},
                user=user_factory(rank=model.User.RANK_ANONYMOUS),
            ),
            {"post_id": post.post_id},
        )


def test_trying_to_propose_for_missing_post(call, post_factory):
    with pytest.raises(posts.PostNotFoundError):
        call(api.post_api.set_post_proposed_tags, post_factory(id=999), ["a"])
