import logging
import math
from io import BytesIO
from typing import Any, List, Optional, Tuple

from pillow_heif import register_heif_opener
import numpy as np
from PIL import Image, features

from szurubooru import errors

register_heif_opener()
if not features.check("avif"):
    # AVIF support is built into Pillow for some distros
    # e.g. nixpkgs
    import pillow_avif  # noqa: F401
logger = logging.getLogger(__name__)

# Math based on paper from H. Chi Wong, Marshall Bern and David Goldberg
# Math code taken from https://github.com/ascribe/image-match
# (which is licensed under Apache 2 license)

LOWER_PERCENTILE = 5
UPPER_PERCENTILE = 95
IDENTICAL_TOLERANCE = 2 / 255.0
N_LEVELS = 2
N = 9
P = None
SIG_CHUNK_BITS = 32

SIG_NUMS = 8 * N * N
SIG_BASE = 2 * N_LEVELS + 2
SIG_CHUNK_WIDTH = int(SIG_CHUNK_BITS / math.log2(SIG_BASE))
SIG_CHUNK_NUMS = SIG_NUMS / SIG_CHUNK_WIDTH
assert SIG_NUMS % SIG_CHUNK_WIDTH == 0

Window = Tuple[Tuple[float, float], Tuple[float, float]]
NpMatrix = np.ndarray


def _preprocess_image(content: bytes) -> NpMatrix:
    try:
        img = Image.open(BytesIO(content))
        return np.asarray(img.convert("L"), dtype=np.uint8)
    except (IOError, ValueError):
        raise errors.ProcessingError(
            "Unable to generate a signature hash " "for this image."
        )


def _crop_image(
    image: NpMatrix, lower_percentile: float, upper_percentile: float
) -> Window:
    rw = np.cumsum(np.sum(np.abs(np.diff(image, axis=1)), axis=1))
    cw = np.cumsum(np.sum(np.abs(np.diff(image, axis=0)), axis=0))
    upper_column_limit = np.searchsorted(
        cw, np.percentile(cw, upper_percentile), side="left"
    )
    lower_column_limit = np.searchsorted(
        cw, np.percentile(cw, lower_percentile), side="right"
    )
    upper_row_limit = np.searchsorted(
        rw, np.percentile(rw, upper_percentile), side="left"
    )
    lower_row_limit = np.searchsorted(
        rw, np.percentile(rw, lower_percentile), side="right"
    )
    if lower_row_limit > upper_row_limit:
        lower_row_limit = int(lower_percentile / 100.0 * image.shape[0])
        upper_row_limit = int(upper_percentile / 100.0 * image.shape[0])
    if lower_column_limit > upper_column_limit:
        lower_column_limit = int(lower_percentile / 100.0 * image.shape[1])
        upper_column_limit = int(upper_percentile / 100.0 * image.shape[1])
    return (
        (lower_row_limit, upper_row_limit),
        (lower_column_limit, upper_column_limit),
    )


def _normalize_and_threshold(
    diff_array: NpMatrix, identical_tolerance: float, n_levels: int
) -> None:
    mask = np.abs(diff_array) < identical_tolerance
    diff_array[mask] = 0.0
    if np.all(mask):
        return
    positive_cutoffs = np.percentile(
        diff_array[diff_array > 0.0], np.linspace(0, 100, n_levels + 1)
    )
    negative_cutoffs = np.percentile(
        diff_array[diff_array < 0.0], np.linspace(100, 0, n_levels + 1)
    )
    for level, interval in enumerate(
        positive_cutoffs[i : i + 2]
        for i in range(positive_cutoffs.shape[0] - 1)
    ):
        diff_array[
            (diff_array >= interval[0]) & (diff_array <= interval[1])
        ] = (level + 1)
    for level, interval in enumerate(
        negative_cutoffs[i : i + 2]
        for i in range(negative_cutoffs.shape[0] - 1)
    ):
        diff_array[
            (diff_array <= interval[0]) & (diff_array >= interval[1])
        ] = -(level + 1)


def _compute_grid_points(
    image: NpMatrix, n: float, window: Window = None
) -> Tuple[NpMatrix, NpMatrix]:
    if window is None:
        window = ((0, image.shape[0]), (0, image.shape[1]))
    x_coords = np.linspace(window[0][0], window[0][1], n + 2, dtype=int)[1:-1]
    y_coords = np.linspace(window[1][0], window[1][1], n + 2, dtype=int)[1:-1]
    return x_coords, y_coords


def _compute_mean_level(
    image: NpMatrix, x_coords: NpMatrix, y_coords: NpMatrix, p: Optional[float]
) -> NpMatrix:
    if p is None:
        p = max([2.0, int(0.5 + min(image.shape) / 20.0)])
    avg_grey = np.zeros((x_coords.shape[0], y_coords.shape[0]))
    for i, x in enumerate(x_coords):
        lower_x_lim = int(max([x - p / 2, 0]))
        upper_x_lim = int(min([lower_x_lim + p, image.shape[0]]))
        for j, y in enumerate(y_coords):
            lower_y_lim = int(max([y - p / 2, 0]))
            upper_y_lim = int(min([lower_y_lim + p, image.shape[1]]))
            avg_grey[i, j] = np.mean(
                image[lower_x_lim:upper_x_lim, lower_y_lim:upper_y_lim]
            )
    return avg_grey


def _compute_differentials(grey_level_matrix: NpMatrix) -> NpMatrix:
    flipped = np.fliplr(grey_level_matrix)
    right_neighbors = -np.concatenate(
        (
            np.diff(grey_level_matrix),
            (
                np.zeros(grey_level_matrix.shape[0]).reshape(
                    (grey_level_matrix.shape[0], 1)
                )
            ),
        ),
        axis=1,
    )
    down_neighbors = -np.concatenate(
        (
            np.diff(grey_level_matrix, axis=0),
            (
                np.zeros(grey_level_matrix.shape[1]).reshape(
                    (1, grey_level_matrix.shape[1])
                )
            ),
        )
    )
    left_neighbors = -np.concatenate(
        (right_neighbors[:, -1:], right_neighbors[:, :-1]), axis=1
    )
    up_neighbors = -np.concatenate((down_neighbors[-1:], down_neighbors[:-1]))
    diagonals = np.arange(
        -grey_level_matrix.shape[0] + 1, grey_level_matrix.shape[0]
    )
    upper_left_neighbors = sum(
        [
            np.diagflat(
                np.insert(np.diff(np.diag(grey_level_matrix, i)), 0, 0), i
            )
            for i in diagonals
        ]
    )
    upper_right_neighbors = sum(
        [
            np.diagflat(np.insert(np.diff(np.diag(flipped, i)), 0, 0), i)
            for i in diagonals
        ]
    )
    lower_right_neighbors = -np.pad(
        upper_left_neighbors[1:, 1:], (0, 1), mode="constant"
    )
    lower_left_neighbors = -np.pad(
        upper_right_neighbors[1:, 1:], (0, 1), mode="constant"
    )
    return np.dstack(
        np.array(
            [
                upper_left_neighbors,
                up_neighbors,
                np.fliplr(upper_right_neighbors),
                left_neighbors,
                right_neighbors,
                np.fliplr(lower_left_neighbors),
                down_neighbors,
                lower_right_neighbors,
            ]
        )
    )


def generate_grid(content: bytes) -> NpMatrix:
    im_array = _preprocess_image(content)
    image_limits = _crop_image(
        im_array,
        lower_percentile=LOWER_PERCENTILE,
        upper_percentile=UPPER_PERCENTILE,
    )
    x_coords, y_coords = _compute_grid_points(
        im_array, n=N, window=image_limits
    )
    avg_grey = _compute_mean_level(im_array, x_coords, y_coords, p=P)
    diff_matrix = _compute_differentials(avg_grey)
    _normalize_and_threshold(
        diff_matrix, identical_tolerance=IDENTICAL_TOLERANCE, n_levels=N_LEVELS
    )
    return np.ravel(diff_matrix).astype("int8")


def grid_distances(
    target_array: Any, vec: NpMatrix, nan_value: float = 1.0
) -> List[float]:
    target_array = np.array(target_array).astype(int)
    vec = vec.astype(int)
    topvec = np.linalg.norm(vec - target_array, axis=1)
    norm1 = np.linalg.norm(vec, axis=0)
    norm2 = np.linalg.norm(target_array, axis=1)
    finvec = topvec / (norm1 + norm2)
    finvec[np.isnan(finvec)] = nan_value
    return finvec


def pack_grid(signature: NpMatrix) -> bytes:
    """
    Serializes the signature vector for efficient storage in a database.

    Shifts the range of the signature vector from [-N_LEVELS,+N_LEVELS]
    to [0, base]

    The vector can then be broken up into chunks, with each chunk
    consisting of SIG_CHUNK_WIDTH digits of radix `base`.

    This is then converted into a more packed array consisting of
    uint32 elements (for SIG_CHUNK_BITS = 32).
    """
    coding_vector = np.flipud(SIG_BASE ** np.arange(SIG_CHUNK_WIDTH))
    return (
        np.array(
            [
                np.dot(x, coding_vector)
                for x in np.reshape(
                    signature + N_LEVELS, (-1, SIG_CHUNK_WIDTH)
                )
            ]
        )
        .astype(f"uint{SIG_CHUNK_BITS}")
        .tobytes()
    )


def unpack_grid(packed: bytes) -> NpMatrix:
    """
    Deserializes the signature vector once recieved from the database.

    Functions as an inverse transformation of pack_grid()
    """
    return np.ravel(
        np.array(
            [
                [
                    int(digit) - N_LEVELS
                    for digit in np.base_repr(e, base=SIG_BASE).zfill(
                        SIG_CHUNK_WIDTH
                    )
                ]
                for e in np.frombuffer(packed, dtype=f"uint{SIG_CHUNK_BITS}")
            ]
        ).astype("int8")
    )


# Perceptual image signature: a 256-bit DCT hash of the whole picture, plus
# one for each of a few cropped views of it so that cropped or bordered copies
# still line up. Images are compared by hamming distance, as a fraction of the
# hash length: copies score near 0, unrelated images near 0.5.
#
# Weaker hash matches get a second opinion from the grid signature above,
# which looks at different features of the picture.

SIZE = 64
LOW = 16
HASH_BYTES = LOW * LOW // 8
# the DC coefficient only encodes overall brightness, so it is left out
HASH_BITS = LOW * LOW - 1
# fractions removed from the (left, top, right, bottom) edges
VIEWS = (
    (0.00, 0.00, 0.00, 0.00),  # the whole image must come first
    (0.04, 0.04, 0.04, 0.04),
    (0.08, 0.08, 0.08, 0.08),
    (0.00, 0.00, 0.00, 0.10),
    (0.00, 0.10, 0.00, 0.00),
)
# hashes up to this distance match on their own
CERTAIN_CUTOFF = 0.24
# hashes up to this distance match unless the grid signatures strongly
# disagree, as happens when one cropped view matches by chance
DISTANCE_CUTOFF = 0.28
GRID_VETO = 0.64
# hashes up to this distance match only if the grid signatures are close
BORDERLINE_CUTOFF = 0.34
GRID_CUTOFF = 0.43
# rows/columns with a lower standard deviation are part of a uniform border
BORDER_TOLERANCE = 3.0


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)[:, None]
    i = np.arange(n)[None, :]
    return np.cos(np.pi * (2 * i + 1) * k / (2 * n))


DCT = _dct_matrix(SIZE)


def _trim_borders(image: Image.Image) -> Image.Image:
    pixels = np.asarray(image, dtype=np.int16)
    rows = np.where(pixels.std(axis=1) > BORDER_TOLERANCE)[0]
    columns = np.where(pixels.std(axis=0) > BORDER_TOLERANCE)[0]
    if len(rows) < LOW or len(columns) < LOW:
        return image
    return image.crop((columns[0], rows[0], columns[-1] + 1, rows[-1] + 1))


def _phash(image: Image.Image) -> np.ndarray:
    pixels = np.asarray(
        image.resize((SIZE, SIZE), Image.Resampling.LANCZOS), dtype=np.float64
    )
    coeffs = (DCT @ pixels @ DCT.T)[:LOW, :LOW].ravel()[1:]
    # rounding keeps float noise from giving flat images a random hash
    coeffs = coeffs.round(6)
    return np.packbits(coeffs > np.median(coeffs))


def generate_hashes(content: bytes) -> np.ndarray:
    """
    Return a (len(VIEWS) + 1, HASH_BYTES) array of uint8: one hash per view,
    then one with uniform borders trimmed off. The latter is an extra view
    rather than a preprocessing step because plain backgrounds look like
    borders, and may get trimmed differently in two copies of one picture.
    """
    image = Image.fromarray(_preprocess_image(content))
    width, height = image.size
    return np.array(
        [
            _phash(
                image.crop(
                    (
                        int(width * left),
                        int(height * top),
                        width - int(width * right),
                        height - int(height * bottom),
                    )
                )
            )
            for left, top, right, bottom in VIEWS
        ]
        + [_phash(_trim_borders(image))]
    )


def pack_hashes(hashes: np.ndarray) -> bytes:
    return hashes.tobytes()


def unpack_hashes(packed: bytes) -> np.ndarray:
    return np.frombuffer(packed, dtype=np.uint8).reshape(-1, HASH_BYTES)


def hash_distances(candidates: np.ndarray, query: np.ndarray) -> np.ndarray:
    """
    Distance of each candidate's hashes to the query's: the closest match of
    either image's views against the other's whole picture. Flat images have
    nothing to compare, so they are maximally distant from everything.
    """
    candidates = np.asarray(candidates)

    def count(bits: np.ndarray) -> np.ndarray:
        return np.bitwise_count(bits).sum(axis=-1, dtype=np.int32)

    result = np.minimum(
        count(candidates ^ query[0]).min(axis=1),
        count(candidates[:, :1] ^ query).min(axis=1),
    ) / float(HASH_BITS)
    flat = (count(candidates[:, 0]) == 0) | (count(query[0]) == 0)
    result[flat] = 1.0
    return result


def is_match(
    hash_distance: float, grid: NpMatrix, query_grid: NpMatrix
) -> bool:
    if hash_distance <= CERTAIN_CUTOFF:
        return True
    if hash_distance > BORDERLINE_CUTOFF:
        return False
    limit = GRID_VETO if hash_distance <= DISTANCE_CUTOFF else GRID_CUTOFF
    return bool(grid_distances([grid], query_grid)[0] <= limit)
