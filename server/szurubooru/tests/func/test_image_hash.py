from io import BytesIO


import numpy as np
import pytest
from numpy import array_equal
from PIL import Image, ImageOps

from szurubooru.func import image_hash


def _to_png(image):
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    "original,similar",
    [
        ("jpeg.jpg", "jpeg-similar.jpg"),
        ("heif.heif", "heif-similar.heif"),
        ("avif.avif", "avif-similar.avif"),
    ],
)
def test_signature_similar_images(
    original, similar, read_asset, config_injector
):
    sig1 = image_hash.generate_hashes(read_asset(original))
    sig2 = image_hash.generate_hashes(read_asset(similar))

    repacked = image_hash.unpack_hashes(image_hash.pack_hashes(sig1))
    assert array_equal(sig1, repacked)

    assert image_hash.hash_distances([sig1], sig1)[0] == 0
    assert image_hash.hash_distances([sig1], sig2)[0] < 0.1


def test_signature_different_images(read_asset, config_injector):
    sig1 = image_hash.generate_hashes(read_asset("jpeg.jpg"))
    sig2 = image_hash.generate_hashes(read_asset("png.png"))
    assert image_hash.hash_distances([sig1], sig2)[0] > image_hash.DISTANCE_CUTOFF


@pytest.mark.parametrize(
    "box",
    [(30, 30, 370, 270), (0, 0, 400, 270), (0, 30, 400, 300)],
)
def test_signature_cropped_image(box):
    noise = np.random.default_rng(0).integers(0, 256, (6, 8), dtype=np.uint8)
    original = Image.fromarray(noise).resize((400, 300), Image.BICUBIC)
    sig1 = image_hash.generate_hashes(_to_png(original))
    sig2 = image_hash.generate_hashes(_to_png(original.crop(box)))
    for a, b in ((sig1, sig2), (sig2, sig1)):
        assert image_hash.hash_distances([a], b)[0] < image_hash.DISTANCE_CUTOFF


def test_signature_letterboxed_image():
    noise = np.random.default_rng(0).integers(0, 256, (6, 8), dtype=np.uint8)
    original = Image.fromarray(noise).resize((400, 300), Image.BICUBIC)
    boxed = ImageOps.expand(original, (0, 80), 0)
    sig1 = image_hash.generate_hashes(_to_png(original))
    sig2 = image_hash.generate_hashes(_to_png(boxed))
    for a, b in ((sig1, sig2), (sig2, sig1)):
        assert image_hash.hash_distances([a], b)[0] < 0.1


def test_grid_signature(read_asset, config_injector):
    grid1 = image_hash.generate_grid(read_asset("jpeg.jpg"))
    grid2 = image_hash.generate_grid(read_asset("jpeg-similar.jpg"))

    repacked = image_hash.unpack_grid(image_hash.pack_grid(grid1))
    assert array_equal(grid1, repacked)

    dist = image_hash.grid_distances([grid1], grid2)[0]
    assert abs(dist - 0.19713075553164386) < 1e-8


@pytest.mark.parametrize(
    "hash_distance,same_grid,expected",
    [
        (0.2, False, True),
        (0.26, True, True),
        (0.26, False, False),
        (0.3, True, True),
        (0.3, False, False),
        (0.4, True, False),
    ],
)
def test_is_match(hash_distance, same_grid, expected):
    grid = np.tile([1, -1], 324)
    other = grid if same_grid else -grid
    assert image_hash.is_match(hash_distance, grid, other) == expected


def test_signature_flat_images_never_match():
    sig1 = image_hash.generate_hashes(
        _to_png(Image.new("L", (100, 100), 0))
    )
    sig2 = image_hash.generate_hashes(
        _to_png(Image.new("L", (100, 100), 255))
    )
    assert image_hash.hash_distances([sig1], sig2)[0] == 1
